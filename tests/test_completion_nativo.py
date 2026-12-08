"""Rotte native llama.cpp esposte dal gateway (/completion, /tokenize, /detokenize)."""

from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient

import config
import lmstudio_client
import server


CHIAVE = "chiave-nativo"


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "API_KEY", CHIAVE)
    return TestClient(server.app)


def test_completion_nativo_inoltra_con_auth_e_prompt_token_id(monkeypatch):
    viste = []

    def finto(request: httpx.Request) -> httpx.Response:
        viste.append((request.url.path, json.loads(request.read().decode())))
        return httpx.Response(
            200,
            json={"content": "x", "tokens_cached": 3, "completion_probabilities": []},
        )

    client = httpx.AsyncClient(base_url="http://swap", transport=httpx.MockTransport(finto))
    monkeypatch.setattr(lmstudio_client, "get_client", lambda: client)
    locale = _client(monkeypatch)

    prompt_ids = [1, 2, 3, 248059]
    risposta = locale.post(
        "/completion",
        headers={"Authorization": f"Bearer {CHIAVE}"},
        json={
            "model": "lmstudio:qwen3.6-35b-a3b",
            "prompt": prompt_ids,
            "n_predict": 8,
            "n_probs": 5,
            "cache_prompt": True,
            "logit_bias": [[248059, -100]],
            "id_slot": 0,
        },
    )

    assert risposta.status_code == 200
    assert risposta.json()["content"] == "x"
    assert viste == [
        (
            "/upstream/qwen3.6-35b-a3b/completion",
            {
                "prompt": prompt_ids,
                "n_predict": 8,
                "n_probs": 5,
                "cache_prompt": True,
                "logit_bias": [[248059, -100]],
                "id_slot": 0,
            },
        )
    ]


def test_completion_nativo_senza_chiave_rifiutato(monkeypatch):
    locale = _client(monkeypatch)
    assert locale.post("/completion", json={"model": "lmstudio:x", "prompt": [1]}).status_code == 401


def test_tokenize_e_detokenize_nativi_inoltrano(monkeypatch):
    viste = []

    def finto(request: httpx.Request) -> httpx.Response:
        viste.append((request.url.path, json.loads(request.read().decode())))
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, json={"tokens": [10, 20]})
        return httpx.Response(200, json={"content": "ab"})

    client = httpx.AsyncClient(base_url="http://swap", transport=httpx.MockTransport(finto))
    monkeypatch.setattr(lmstudio_client, "get_client", lambda: client)
    locale = _client(monkeypatch)
    headers = {"Authorization": f"Bearer {CHIAVE}"}

    tok = locale.post(
        "/tokenize",
        headers=headers,
        json={"model": "lmstudio:qwen3.6-35b-a3b", "content": "ab"},
    )
    det = locale.post(
        "/detokenize",
        headers=headers,
        json={"model": "lmstudio:qwen3.6-35b-a3b", "tokens": [10, 20]},
    )

    assert tok.status_code == 200 and tok.json() == {"tokens": [10, 20]}
    assert det.status_code == 200 and det.json() == {"content": "ab"}
    assert viste == [
        ("/upstream/qwen3.6-35b-a3b/tokenize", {"content": "ab"}),
        ("/upstream/qwen3.6-35b-a3b/detokenize", {"tokens": [10, 20]}),
    ]
