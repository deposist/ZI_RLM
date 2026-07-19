# ZI_RLM 1.0.1

This maintenance release fixes first-run races, limits heavy background work, and makes the admin UI safer. It is compatible with existing 1.0.0 indexes and configuration files. No migration or reindex is required.

## Runtime and configuration

The first request can no longer initialize multiple runtime states at the same time. Runtime setup uses double-checked locking. Config writes use a unique temporary file in the destination directory, followed by atomic replacement. Parallel requests to health, config, and index endpoints no longer compete over `config.json`.

Deleting an index now removes its ID from both `default_index_ids` and `compliance_index_ids`. The updated config is saved only when one of those lists changes.

## Bounded background work

Indexing and reindexing now run through a fixed worker pool with a bounded queue. Jobs stay `queued` until a worker starts them. If the queue is full, the API returns HTTP 429 and marks the rejected job as failed instead of leaving a dangling record or upload.

The new settings are:

- `indexing_max_workers` (default: `2`)
- `indexing_max_queue_size` (default: `32`)
- `ocr_max_workers` (default: `1`)
- `analysis_max_workers` (default: `2`)

The service closes its executor and SQLite registry when the application shuts down.

## Health endpoints

Health checks are now split by purpose:

- `/health/live` checks only that the process is running.
- `/health/ready` checks runtime state, configuration, and SQLite.
- `/health/full` checks SQLite, Ollama, FAISS, embedding metadata, and runtime metrics.
- `/health` keeps the existing public contract.

External probes are cached for 15 seconds. Liveness and readiness do not load FAISS indexes or wait for Ollama. Public health responses still hide filesystem paths and detailed internal errors.

## Web UI

API-provided identifiers, names, paths, and statuses are now inserted with DOM APIs and `textContent`. Status classes come from a fixed allowlist. Values returned by the API can no longer change the page structure.

The UI stores its API key in `sessionStorage`, so the key is cleared when the browser session ends. Automatic retry after HTTP 401 is limited to one attempt. Duplicate mutating requests are rejected while the first request is still running.

Settings tabs now use `tablist`, `tab`, and `tabpanel` roles with `aria-selected` and `aria-controls`. Left, Right, Home, and End move between tabs. The plus and close buttons have localized accessible labels. Desktop at 1440×1000 and mobile at 390×844 were checked without horizontal overflow.

## Dependencies and CI

Dependency files are split by use case:

- `requirements-core.txt`
- `requirements-pdf.txt`
- `requirements-office.txt`
- `requirements-ocr-cpu.txt`
- `requirements-ocr-gpu.txt`
- `requirements-dev.txt`

The core server no longer requires Torch, Torchvision, EasyOCR, or OpenCV. Extractors still return a direct installation error when an optional package is missing. The complete compatibility install remains available through `openwebui_zi_rlm_requirements.txt`.

CI now runs Pytest alongside Ruff, Mypy, and the bundle build. Starlette's test client uses `httpx2`, removing the deprecated fallback to `httpx`.

## Verification

```text
python -m compileall -q openwebui_zi_rlm openwebui_functions tools tests
node --check openwebui_zi_rlm/web/app.js
python -m ruff check openwebui_zi_rlm openwebui_functions tools tests
python -m mypy openwebui_zi_rlm openwebui_functions
python -m pytest -q
python tools/build_bundle.py --output dist/openwebui_zi_rlm_bundle.zip
```

Result: 7 tests passed; Ruff and Mypy completed without errors; the release bundle was built successfully.

## Upgrade

Replace the 1.0.0 files, install the dependency set you need, and restart the sidecar. Existing config files are completed with defaults for the new worker settings on startup. Existing indexes do not need to be rebuilt.
