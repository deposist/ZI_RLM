# ZI_RLM 0.9.0

First public release of ZI_RLM: an external RLM sidecar for OpenWebUI that runs
as a separate FastAPI service and integrates through one OpenWebUI Function
filter. It includes hybrid RAG retrieval, restricted-runtime RLM, Deep RAG,
Compliance Check, and chat attachment indexing without patching OpenWebUI
sources.

## Highlights

- **Setup wizard and tabbed admin UI.** First-run configuration now starts from
  complete defaults, explains the required choices, detects an existing
  `config.json`, requires explicit reset confirmation, backs up the current
  config on `Finish`, and writes the new config as primary. Full settings are
  grouped into clear tabs for connection, embeddings, indexing, RAG, generation,
  RLM, compliance, attachments, OCR, and query synonyms.
- **Ollama or OpenAI-compatible providers.** Embeddings and generation can use
  either Ollama or OpenAI-compatible `/v1` endpoints. The UI can probe model
  lists from unsaved provider/base URL/API key fields, so a user can paste
  `http://127.0.0.1:8081/v1`, click `Обновить модели`, select a model, and then
  save. Ollama is optional when both providers point to OpenAI-compatible
  endpoints.
- **Hybrid retrieval out of the box.** Dense FAISS (`IndexFlatIP` with automatic
  HNSW switch above 50k chunks) is fused with SQLite FTS5 BM25 via Reciprocal
  Rank Fusion. MMR top-K selection, query synonyms, optional cross-encoder
  rerank, and optional LLM query expansion are included.
- **Deep multi-pass RAG.** `/analyze` retrieves a broad candidate set, filters
  and deduplicates chunks, splits context into batches, asks the selected
  generation provider to extract facts per batch, and can synthesize the final
  answer. Async jobs and SSE progress are supported.
- **Restricted-runtime RLM.** `/rlm/analyze` and async RLM jobs provide
  step-based analysis with trace output, controlled budgets, cancellation, and
  safe fallback behavior.
- **Compliance Check.** `/check` and `/compliance/analyze` verify attached
  documents against an NMD index with section-level retrieval, matrix output,
  citations, per-file details, and wall-clock deadlines.
- **Chat attachment indexing.** Files attached to an OpenWebUI chat can be
  indexed into a per-chat sidecar index (`owui_chat_<chat_id>`) so follow-up
  questions can use the same files without enabling native OpenWebUI Knowledge.
- **Single-file OpenWebUI Function.** `openwebui_functions/zi_rlm_filter.py` is
  importable directly, and `zi_rlm_filter.openwebui.json` is kept in sync for
  JSON import.
- **Russian/English admin UI and OpenAPI metadata.** The static web UI supports
  persisted language selection, and every route has tags/summaries for clear API
  documentation.

## What's In The Bundle

`openwebui_zi_rlm_bundle.zip` is built by `tools/build_bundle.py` and contains:

- `openwebui_zi_rlm/` — FastAPI sidecar package, indexing pipeline, services,
  OpenAI-compatible/Ollama clients, and static admin UI assets.
- `openwebui_functions/zi_rlm_filter.py` and
  `openwebui_functions/zi_rlm_filter.openwebui.json` — OpenWebUI Function
  filter.
- `openwebui_zi_rlm_requirements.txt` — runtime dependency floor.
- `README.md` and `OPENWEBUI_ZI_RLM.md` — install, configuration, and
  operations documentation.

Runtime storage, uploads, FAISS indexes, SQLite databases, caches, tests, and
local virtualenvs are excluded.

## Install

```bash
unzip openwebui_zi_rlm_bundle.zip -d /opt/zi_rlm
cd /opt/zi_rlm
python3 -m venv .venv
source .venv/bin/activate
pip install -r openwebui_zi_rlm_requirements.txt
python3 -m openwebui_zi_rlm
```

Open the admin UI at `http://127.0.0.1:8766/ui`, run `Мастер настройки`, then
import `openwebui_functions/zi_rlm_filter.py` into OpenWebUI Admin Panel →
Functions.

## Compatibility

- Python 3.10+ (CI uses Python 3.12).
- OpenWebUI with Function API.
- Ollama or OpenAI-compatible `/v1` endpoints for embeddings and generation.
- FAISS-CPU. GPU OCR through EasyOCR + CUDA is optional; Tesseract CPU OCR is
  supported.

## Verification

```text
pytest -q                                      -> 166 passed
ruff check .                                  -> All checks passed
mypy openwebui_zi_rlm openwebui_functions     -> Success: no issues found
python3 tools/build_bundle.py --output dist/openwebui_zi_rlm_bundle.zip
```

## Notes

- Generation model fallback is intentionally not silent. Select a model in the
  admin UI/wizard or pass `generation_model`; otherwise `/analyze`, RLM, and
  compliance endpoints return a clear HTTP 409 with available models.
- `/generation/models/probe` and `/embedding/models/probe` are used by the UI to
  discover models from unsaved provider settings.
- If `config.json` already exists, the wizard backs it up to `backups/` before
  writing the new primary config.
- `/health` is public and avoids sensitive details. `/health/full` is
  auth-required and includes diagnostics such as embedding dimension warnings.
