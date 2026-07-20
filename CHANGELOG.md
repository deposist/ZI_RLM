# Changelog

All notable changes to ZI_RLM are documented here. This project adheres to
[Semantic Versioning](https://semver.org/) (`0.x` tags are prereleases).
Per-release detail lives in `RELEASE_NOTES_<version>.md`.

## [1.0.2] — 2026-07-20

Patch release for the Compliance settings panel. The JavaScript expected a user-index override checkbox that was missing from the page, so opening Settings could fail before the form finished loading. This release restores that control and keeps existing indexes and configuration compatible. See `RELEASE_NOTES_1.0.2.md` for details.

### Fixed
- Restored the `complianceAllowUserIndexInput` checkbox used to load and save `compliance_allow_user_index_override`.
- Prevented the Compliance settings panel from failing with a null `.checked` access.

### Verification
- Checked every element registered by the admin UI against the IDs present in `index.html`: all 154 elements resolve.

## [1.0.1] — 2026-07-19

Maintenance release covering startup safety, bounded background work, clearer health checks, and web UI safety. Existing indexes and configuration remain compatible. See `RELEASE_NOTES_1.0.1.md` for full details.

### Security
- API-provided identifiers and statuses are rendered with DOM APIs rather than HTML strings.
- The admin UI stores its API key in session storage and retries an HTTP 401 only once.

### Fixed
- First-run runtime and config initialization is serialized. Config writes use unique temporary files and atomic replacement.
- Deleting an index removes it from both default and compliance settings.
- Heavy indexing jobs run through a bounded worker queue. A full queue returns HTTP 429 instead of retaining orphaned work.
- `/health/live`, `/health/ready`, and `/health/full` separate process health from SQLite and external services. Deep probes are cached for 15 seconds.

### UI
- Settings tabs now expose tab/tabpanel semantics and support Left, Right, Home, and End keys.
- Desktop and mobile layouts were checked for horizontal overflow.

### Tooling
- CI now runs behavioral tests alongside Ruff, Mypy, and the bundle build.
- Dependencies are split into core, PDF, Office, CPU OCR, GPU OCR, and development sets.
- Starlette tests use `httpx2`, removing the deprecated `httpx` fallback.

## [1.0.0] — 2026-06-16

First **stable** release. Consolidates the `0.9.x`–`0.11.x` prereleases into a
production-ready version with a stable HTTP contract, configuration surface, and
OpenWebUI filter↔sidecar protocol. Backward compatible with `0.10.x`/`0.11.x`
indexes and configuration; no migration required. Full detail:
`RELEASE_NOTES_1.0.0.md`.

### Changed
- Recursive RLM (`/srlm`) answer quality: the model's context now includes the same
  domain synonyms RAG/Deep use (`query_synonyms` + built-in bundles) as search hints,
  and the system prompt instructs it to look for explicit prohibitions and verify
  topical relevance for permission/policy ("можно ли X?") questions before concluding.

### Docs
- Added `docs/RAG_vs_RLM.md` — plain-language RAG vs RLM explainer (linked from README).
- Added `docs/RUNNING.md` — complete step-by-step launch guide.
- Long-form guides reorganized under `docs/`.

### Tooling
- `tools/build_bundle.py` now also ships `docs/RAG_vs_RLM.md` and `docs/RUNNING.md`.

## [0.11.0] — 2026-06-16

Hardening and reliability release: a full code audit surfaced 57 confirmed
defects, all fixed. No new features; behavior preserved except where incorrect.
Backward compatible with 0.10.x. Full detail: `RELEASE_NOTES_0.11.0.md`.

### Security
- Fixed a path-traversal: symlinks inside an allowed root could index files
  outside `allowed_source_roots` (now re-validated by resolved real path).
- bubblewrap sandbox now clears the environment (`--clearenv`), no longer leaking
  host `ZI_RLM_*` secrets to model-authored code.
- bubblewrap sandbox now enforces CPU/PID limits (`RLIMIT_CPU`/`RLIMIT_NPROC`),
  closing a CPU-exhaustion / fork-bomb vector.
- Clarified that the in-sandbox import allowlist is defense-in-depth, not a
  security boundary (the OS sandbox is).

### Fixed
- Non-streaming Ollama requests no longer time out spuriously on the connect
  timeout; embeddings/indexing use the full request timeout.
- bubblewrap sandbox runs from a virtualenv (resolves and binds the base
  interpreter); `/srlm` no longer fails with `execvp … No such file or directory`.
- Action-loop RLM no longer aborts mid-run on large corpora (map progress is not
  counted against `max_steps`).
- Deep-RAG batch size honors `deep_batch_chars` (render cap matched to packing).
- Hybrid retrieval skips a single stale/mismatched index instead of failing the
  whole query; a single-index mismatch still surfaces a clear error.
- SQLite force-discards a transaction when a depth-0 commit/rollback fails.
- FAISS torn-write detection: index rejected/rebuilt when `ntotal` ≠ chunk-map.
- SSE job streams (analyze/RLM/REPL) detect client disconnect (async generators).
- Async jobs keep a completed result when a cancel/timeout arrives late.
- OpenAI-compatible generation is cancellable and honors connect/stream-idle
  timeouts; bare `TimeoutError` mapped to a clean client error.
- Health check inspects every index, not just the first with FAISS files.
- LibreOffice extraction is concurrency-safe (isolated `-env:UserInstallation`).
- OCR: `auto` falls back to Tesseract on any failure; numeric `ocr_gpu_device`
  reaches EasyOCR; out-of-range PDF pages skipped; `pdf_render_scale` bounded.
- `soffice_path` no longer shadows a working binary on `PATH`.
- Chunk overlap is a contiguous tail suffix.
- Status codes: RLM budget → 507, deadline → 504, mid-run sandbox loss → 503.
- OpenWebUI: `index:`/`индекс:` override scoped to `/check`; admin `GET /config`
  off the event loop; chat-attachment vectorization failures matched by filename;
  async-job `410` retries the synchronous endpoint; brace-safe `context_template`.
- `tools/build_filter.py` fails loudly on a non-literal valve default and tolerates
  a syntactically broken filter.
- Web UI health line no longer renders a dangling separator.
- RLM (`/srlm`) answer quality: the model's context now includes the same domain
  synonyms RAG/Deep use (`query_synonyms` + built-in bundles) as search hints, and
  the system prompt instructs it to look for explicit prohibitions and verify
  topical relevance for permission/policy ("можно ли X?") questions before
  concluding.

### Config
- `ConfigUpdate` now exposes `auto_extract_synonyms*` (were silently undroppable);
  drift-guard test added.
- Documented config precedence to match the code (`ZI_RLM_*` env > `config.json` >
  `.env`).
- Malformed `ZI_RLM_QUERY_SYNONYMS` raises a clear validation error instead of
  crashing startup.

### Tooling
- Added `run_zi_rlm.sh`, an interactive idempotent local launcher.

## [0.10.0] — 2026-06-15

Added a true Recursive Language Model mode (`/rlm/repl`, chat command `/srlm`):
the corpus lives in a `PROMPT` variable inside a sandboxed Python REPL and the
model writes code to inspect, slice and recursively sub-query itself. Sandboxed
execution via Docker or rootless bubblewrap. Detail: `RELEASE_NOTES_0.10.0.md`.

## [0.9.0] — 2026-06-15

Initial public sidecar: hybrid FAISS+BM25 retrieval, Deep multi-pass RAG,
document-vs-NMD Compliance Check, per-chat attachment indexing, OCR, and the
single-file OpenWebUI Function filter. Detail: `RELEASE_NOTES_0.9.0.md`.
