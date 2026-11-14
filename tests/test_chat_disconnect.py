"""Real loopback TCP: a slow SSE upstream must observe EOF within one second."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import socket
import time

import httpx
import pytest
import uvicorn
from fastapi import Request

import config
import lmstudio_client
import server


@pytest.fixture(autouse=True)
def solo_http_finto(monkeypatch):
    # Override the in-memory-only fixture: this module exclusively uses 127.0.0.1.
    monkeypatch.setattr(config, "API_KEY", "test-disconnect")
    monkeypatch.setattr(config, "REQUESTS_LOG_PATH", None)


@asynccontextmanager
async def slow_upstream(*, pause, responses, prefill=False):
    state = {"tokens": 0, "closed": asyncio.Event(), "paths": [], "started": asyncio.Event()}
    tasks = set()

    async def connection(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            state["paths"].append(header.split(b" ")[1].decode())
            size = next(int(line.split(b":")[1]) for line in header.split(b"\r\n")
                        if line.lower().startswith(b"content-length:"))
            await reader.readexactly(size)
            if responses.pop(0) == 503:
                writer.write(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 19\r\nConnection: close\r\n\r\n{"error":"loading"}')
                await writer.drain()
                return
            state["started"].set()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            await writer.drain()

            async def generate():
                if prefill:
                    await asyncio.sleep(10)
                for i in range(200):
                    if pause and i == 3:
                        await asyncio.sleep(10)
                    chunk = {"choices": [{"delta": {"content": str(i)}, "finish_reason": None}]}
                    writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    await writer.drain()
                    state["tokens"] += 1
                    await asyncio.sleep(0.03)
                writer.write(b"data: [DONE]\n\n")
                await writer.drain()

            generation = asyncio.create_task(generate())
            try:
                # Windows may report TCP reset rather than EOF on early close.
                with suppress(ConnectionError):
                    await reader.read()
                state["closed_at"] = time.monotonic()
                state["closed"].set()
            finally:
                generation.cancel()
                with suppress(asyncio.CancelledError, ConnectionError):
                    await generation
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            tasks.discard(task)

    listener = await asyncio.start_server(connection, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}", state
    finally:
        listener.close()
        await listener.wait_closed()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*list(tasks), return_exceptions=True)


@asynccontextmanager
async def gateway():
    # Use production routing, authentication and middleware. Only the lifespan
    # (GPU probes, watchdogs, workers) is disabled on this test-owned server.
    app = server.app
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    runner = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", timeout_graceful_shutdown=0.2))
    task = asyncio.create_task(runner.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(3):
            while not runner.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        runner.should_exit = True
        await asyncio.wait_for(task, 3)
        sock.close()


@pytest.mark.parametrize("pure", [False, True], ids=["lmstudio", "llama-swap-openai"])
@pytest.mark.parametrize("pause", [False, True], ids=["tokens", "upstream-silent"])
@pytest.mark.parametrize("loading_retry", [False, True], ids=["first-attempt", "loading-retry"])
def test_client_disconnect_closes_upstream(monkeypatch, caplog, pure, pause, loading_retry):
    async def run():
        monkeypatch.setattr(config, "LMSTUDIO_PROXY_PURE", pure)
        monkeypatch.setattr(config, "LMSTUDIO_CHAT_RETRY_MAX", 1)
        monkeypatch.setattr(config, "LMSTUDIO_RETRY_MAX", 1)
        monkeypatch.setattr(config, "NON_STREAM_HEARTBEAT_INTERVAL_S", 0.05)
        monkeypatch.setattr(lmstudio_client, "_chat_slot_sem", None)
        async def ready(model):
            return True
        monkeypatch.setattr(lmstudio_client, "ensure_model_context", ready)
        responses = [503, 200] if loading_retry else [200]
        async with slow_upstream(pause=pause, responses=responses) as (url, state):
            async with httpx.AsyncClient(base_url=url, trust_env=False) as upstream:
                monkeypatch.setattr(lmstudio_client, "get_client", lambda: upstream)
                async with gateway() as proxy, httpx.AsyncClient(base_url=proxy, trust_env=False, headers={"Authorization": "Bearer test-disconnect"}) as client:
                    async with client.stream("POST", "/v1/chat/completions", json={
                        "model": "lmstudio:test", "messages": [], "stream": True,
                        "chat_template_kwargs": {"enable_thinking": False},
                    }) as response:
                        assert response.status_code == 200
                        read = 0
                        async for line in response.aiter_lines():
                            if line.startswith("data: {"):
                                read += 1
                                if read == 3:
                                    break
                    disconnected = time.monotonic()
                    try:
                        await asyncio.wait_for(state["closed"].wait(), 1)
                    except TimeoutError:
                        pytest.fail(f"upstream still open >1s after client disconnect; tokens={state['tokens']}")
                    elapsed = state["closed_at"] - disconnected
                    print(f"pure={pure} pause={pause} retry={loading_retry}: EOF={elapsed:.4f}s tokens={state['tokens']}")
                    assert elapsed < 1
                    tokens = state["tokens"]
                    await asyncio.sleep(0.1)
                    assert state["tokens"] == tokens
                    expected = "/v1/chat/completions" if pure else "/api/v0/chat/completions"
                    assert all(p == expected for p in state["paths"])
                    assert lmstudio_client._chat_inflight == 0
                    assert "chat_client_disconnected_stream" in caplog.text
    asyncio.run(run())


@pytest.mark.parametrize("fallback", [False, True], ids=["normal", "no-tools-fallback"])
def test_aclose_while_wrapper_is_suspended_at_yield(monkeypatch, fallback):
    async def run():
        monkeypatch.setattr(config, "LMSTUDIO_CHAT_RETRY_MAX", 1)
        monkeypatch.setattr(lmstudio_client, "_chat_slot_sem", None)
        async with slow_upstream(pause=True, responses=[200]) as (url, state):
            async with httpx.AsyncClient(base_url=url, trust_env=False) as upstream:
                monkeypatch.setattr(lmstudio_client, "get_client", lambda: upstream)
                real_stream = lmstudio_client.chat_stream
                retained = []  # Do not let GC mask a missing aclose in any wrapper.

                def stream(body, **kwargs):
                    if fallback and body.get("tools"):
                        async def unsupported():
                            raise lmstudio_client.LMStudioError("does not support tools", status_code=400)
                            yield
                        source = unsupported()
                    else:
                        source = real_stream(body, **kwargs)
                    retained.append(source)
                    return source

                monkeypatch.setattr(lmstudio_client, "chat_stream", stream)
                source = server._lmstudio_chat_stream_call(
                    {"model": "test", "messages": [], "tools": ["test"]}, "test", [],
                )
                try:
                    assert (await anext(source))["choices"]
                    await source.aclose()
                    try:
                        await asyncio.wait_for(state["closed"].wait(), 1)
                    except TimeoutError:
                        pytest.fail("aclose did not propagate through the nested generators")
                    assert lmstudio_client._chat_inflight == 0
                finally:
                    await source.aclose()
                    for inner in retained:
                        await inner.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("fail_on", ["http.response.start", "http.response.body"])
def test_asgi_send_failure_closes_suspended_body(fail_on):
    async def run():
        closed = asyncio.Event()

        async def source():
            try:
                yield b"first"
                yield b"second"
            finally:
                closed.set()

        async def receive():
            await asyncio.Event().wait()
        req = Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)
        response = await server._lmstudio_response(req, source(), "text/event-stream")

        async def send(event):
            if event["type"] == fail_on:
                raise OSError("client socket closed")

        from starlette.requests import ClientDisconnect
        with pytest.raises(ClientDisconnect):
            await response({**req.scope, "asgi": {"spec_version": "2.4"}}, None, send)
        assert closed.is_set()
    asyncio.run(run())


def test_disconnect_before_first_token(monkeypatch, caplog):
    async def run():
        monkeypatch.setattr(config, "LMSTUDIO_PROXY_PURE", True)
        monkeypatch.setattr(config, "NON_STREAM_HEARTBEAT_INTERVAL_S", 10)
        monkeypatch.setattr(lmstudio_client, "_chat_slot_sem", None)
        async with slow_upstream(pause=False, responses=[200], prefill=True) as (url, state):
            async with httpx.AsyncClient(base_url=url, trust_env=False) as upstream:
                monkeypatch.setattr(lmstudio_client, "get_client", lambda: upstream)
                async with gateway() as proxy, httpx.AsyncClient(base_url=proxy, trust_env=False, headers={"Authorization": "Bearer test-disconnect"}) as client:
                    async def request():
                        async with client.stream("POST", "/v1/chat/completions", json={
                            "model": "lmstudio:test", "messages": [], "stream": True,
                        }) as response:
                            await response.aread()
                    task = asyncio.create_task(request())
                    await asyncio.wait_for(state["started"].wait(), 2)
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                    try:
                        await asyncio.wait_for(state["closed"].wait(), 1)
                    except TimeoutError:
                        pytest.fail("upstream still open after disconnect during prefill")
                    assert state["tokens"] == 0
                    assert "chat_client_disconnected_stream" in caplog.text
    asyncio.run(run())
