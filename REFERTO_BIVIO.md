# Referto bivio 08/12 — logit_bias + rotte native llama.cpp

Branch: `feat/bivio-0812` (da `origin/rilascio`). **Non** mergiato su `rilascio`.

## Diff

1. `server.py` — `"logit_bias"` in `_PARAMETRI_LLAMA` (inoltro OpenAI map id→bias invariato).
2. `server.py` — `POST /completion`, `/tokenize`, `/detokenize`: stessa auth di `/v1/*`, body senza `model` verso `/upstream/<model>/…` via `lmstudio_client.nativo_post` (stesso path di `/v1/kv/*`). Keep-alive whitespace ogni `NON_STREAM_HEARTBEAT_INTERVAL_S` (default 10 s).
3. `lmstudio_client.py` — `nativo_post` + `timeout` opzionale su `_kv_post` (completion usa `LMSTUDIO_CHAT_TIMEOUT_S`).

## Test

File: `tests/test_parametri_llama.py`, `tests/test_completion_nativo.py` (+ regressione `tests/test_kv_endpoint.py`).

| Verifica | Esito |
|---|---|
| RED prima del fix (logit_bias assente, rotte 404) | 3 fail |
| GREEN dopo | 16 passed |
| Mutazione: togli `logit_bias` da whitelist | fail atteso |
| Mutazione: path `/completion-ROTTA` | fail atteso |
| Mutazione: `model` non tolto dal body | fail atteso |
| Ripristino + rilancio | 16 passed |

Comando: `.venv/bin/python -m pytest -q tests/test_parametri_llama.py tests/test_completion_nativo.py tests/test_kv_endpoint.py`

## Commit

`df83c8238d8fee9d99a0ac735a7cb5dd35fa284c`
