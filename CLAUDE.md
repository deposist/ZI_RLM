# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

ZI_RLM is a standalone FastAPI **RLM sidecar for OpenWebUI**: hybrid RAG retrieval, a sandboxed recursive code REPL ("Recursive Language Model"), multi-pass Deep RAG, document-vs-NMD Compliance Check, and per-chat attachment indexing — wired into OpenWebUI through one Function filter, without patching OpenWebUI. Generation/embeddings run against **Ollama or any OpenAI-compatible endpoint** (no Anthropic/OpenAI-proper dependency in the runtime). Most user-facing detail lives in `README.md` and `OPENWEBUI_ZI_RLM.md`; this file covers what isn't obvious from a single file.

## Commands

A `.venv` is checked out with all dev tools. Run everything from the repo root.

```bash
source .venv/bin/activate            # ruff, mypy, pytest all live here

python3 -m openwebui_zi_rlm          # run sidecar → 127.0.0.1:8766, UI at /ui

# The CI gate, in order (.github/workflows/ci.yml):
ruff check openwebui_zi_rlm/ openwebui_functions/ tools/ tests/
mypy openwebui_zi_rlm openwebui_functions
pytest tests/test_openwebui_zi_rlm.py            # whole suite (~176 cases, single file)
pytest tests/test_openwebui_zi_rlm.py -x --no-header   # stop at first failure (CI form)

pytest tests/test_openwebui_zi_rlm.py::test_name      # one test
pytest tests/test_openwebui_zi_rlm.py -k retrieve     # by name pattern

python3 tools/build_bundle.py --output dist/openwebui_zi_rlm_bundle.zip   # release zip
python3 tools/build_filter.py        # regenerate the filter's JSON twin (see below)
```

`ruff`/`mypy` are **not** in `openwebui_zi_rlm_requirements.txt` — CI installs them separately (`pip install ruff mypy httpx`). They are already present in `.venv`.

## Two things that will bite you

**1. The OpenWebUI filter is a single self-contained file with a committed JSON twin that must stay in sync.**
`openwebui_functions/zi_rlm_filter.py` is the canonical source. `zi_rlm_filter.openwebui.json` is a generated export of it. A test (`test_openwebui_filter_json_export_matches_single_file`) fails CI if they drift. **After any edit to `zi_rlm_filter.py`, run `python3 tools/build_filter.py`** to regenerate the JSON (it copies the file content + the `Filter.Valves()` defaults). The filter must never `from openwebui_zi_rlm import ...` — it's imported standalone inside OpenWebUI, and that too is test-enforced.

**2. `openwebui_zi_rlm/server.py` is a façade, not where logic lives.**
Logic was decomposed into `routes/`, `services/`, `runtime.py`, `schemas.py`, `services/health.py`. `server.py` re-exports that surface and defines thin shims (`run_multi_pass_analysis`, `run_compliance_analysis`, `run_rlm_analysis`, `run_rlm_repl_analysis`) plus `get_config`/`get_service`/`OllamaClient`/`extract_text`. **Tests monkeypatch these attributes on `server` (imported as `rag_server`)**, and the shims copy the patched references into the service modules at call time (`_sync_analysis_service_dependencies`, etc.). If you move code out of a service, keep its name re-exported from `server.py` or you will silently break the monkeypatch-based tests. Same reason `runtime.set_get_config_provider` exists: it lets `require_api_key` see a monkeypatched `get_config`.

## Architecture

Entry: `python -m openwebui_zi_rlm` → `server.main()` → uvicorn → `server.app`, which is built **at import time** by `app.create_app()`.

- **`app.py` — application factory.** `create_app()` registers the app ref (`runtime.register_app`), optionally installs runtime state, mounts the static admin UI at `/ui/assets`, includes every router from `routes/`, and applies OpenAPI metadata (`openapi_meta.py`). It is the only place routers are wired.
- **`runtime.py` — shared state + DI.** Runtime state (active `SidecarConfig`, the `RagService`, model cache, and the **in-memory** job dicts + locks for analysis / rlm / rlm_repl) lives on `app.state`, accessed via `get_config()`, `get_service()`, etc. `require_api_key` is the FastAPI auth dependency (enforces `X-API-Key`/`Bearer`; localhost is exempt unless `require_api_key_localhost`). `refresh_service()` rebuilds the service and clears the FAISS cache when config changes live.
- **`indexing/` — the data plane.** `service.py` (`RagService`, ~2k lines) is the central orchestrator for indexing, hybrid retrieval, and prompt packing. `registry.py` is the SQLite layer (documents, jobs, **FTS5/BM25**). `vector_store.py` wraps **FAISS** (`Flat`→`HNSW` auto-switch, LRU cache of 32 indexes). `extraction.py` pulls text from many formats incl. OCR; `chunking.py` does structure-aware splitting.
- **`services/` — the compute plane.** `analysis.py` (multi-pass Deep RAG + Compliance), `prompting.py` (all prompt construction), `jobs.py` (async analyze-job orchestration + SSE), `health.py`. Plus the two RLM subsystems below.
- **`ollama_client.py`** — async/sync HTTP client for Ollama and OpenAI-compatible endpoints, with separated connect/request/stream-idle timeouts. `make_generation_client()` picks the backend from config.
- **`routes/`** — thin HTTP handlers; one router module per concern, all prefixless `APIRouter()`s combined in `app.py`.

### Two RLM subsystems, both under `/rlm/...` — do not conflate

| Paths | Modules | What it is |
| --- | --- | --- |
| `/rlm/repl`, `/rlm/repl/jobs` | `routes/rlm_repl.py`, `services/rlm_repl.py`, `services/rlm_repl_sandbox.py`, `services/rlm_repl_jobs.py` | The **true Recursive Language Model**: corpus loaded into a `PROMPT` var in a sandboxed Python REPL; model writes code and recursively sub-queries itself. Untrusted code runs network-isolated in **Docker or bubblewrap** (`rlm_repl_sandbox.py`). Chat command `/srlm`. |
| `/rlm/analyze`, `/rlm/jobs` | `routes/rlm.py`, `services/rlm.py`, `services/rlm_jobs.py` | An older structured **action-loop** RLM (`validate_rlm_action`). Distinct from the REPL above. |

Both, plus Deep RAG (`/analyze/jobs`), expose async jobs that are **in-memory only** — a sidecar restart drops them (clients get HTTP 410, and the OpenWebUI filter falls back to the synchronous endpoint).

### Integration & config

- OpenWebUI ⇄ sidecar is HTTP only (`X-API-Key`). The filter reads chat attachments from OpenWebUI storage and POSTs them to `/chat-attachments/index`; they land in a per-chat index `owui_chat_<chat_id>`, isolated from the main corpus.
- Config precedence (higher wins): `ZI_RLM_*` env → `openwebui_zi_rlm_storage/config.json` → `.env` → built-in defaults (matches `settings_customise_sources`: the env source precedes the JSON source, so env overrides `config.json`). Every config key has a `ZI_RLM_<UPPER_SNAKE>` env var. The admin UI persists edits to `config.json` — but a `ZI_RLM_*` env var set for the same key keeps shadowing those edits after a restart. Full schema: `openwebui_zi_rlm/config.py`.
- `openwebui_zi_rlm_storage/` (config, `registry.sqlite`, FAISS indexes, uploads) is git-ignored — **never commit it**. Relocate with `ZI_RLM_STORAGE_DIR`.

## Releasing

Tag-driven (`.github/workflows/release.yml`): pushing `vX.Y.Z` rebuilds the bundle and publishes a GitHub Release, using `RELEASE_NOTES_<version>.md` as the body when present. `0.x` tags are marked prerelease. The bundle is allowlist-based (`tools/build_bundle.py`): runtime package + filter + requirements + `README.md`/`OPENWEBUI_ZI_RLM.md` only — no caches, storage, or tests.
