# ZI_RLM 0.11.0

Hardening and reliability release. A full audit of the codebase (runtime package,
OpenWebUI filter, web UI, build tooling) surfaced 57 confirmed defects, each
independently verified against the code; all are fixed in this release. No new
features — existing behavior is preserved except where it was incorrect. The
OpenWebUI filter↔sidecar contract was cross-checked end-to-end and found
consistent (no endpoint/payload/SSE mismatches).

Backward compatible with 0.10.x indexes and configuration.

## Security

- **Path-traversal via symlinks in `add-path` (`indexing/service.py`).** A symlink
  placed inside an allowed root that pointed outside `allowed_source_roots` was
  indexed and made retrievable. Each discovered file's resolved real path is now
  re-validated against the allowlist; symlink escapes are skipped.
- **bubblewrap sandbox leaked host environment (`services/rlm_repl_sandbox.py`).**
  The bwrap backend inherited the parent environment, exposing `ZI_RLM_*` API
  keys to model-authored code. `--clearenv` is now passed (Docker was already
  clean); only `HOME`/`PYTHONDONTWRITEBYTECODE` are re-set.
- **bubblewrap had no CPU/PID limits.** Untrusted code could spin all CPUs or
  fork-bomb until the wall-clock timeout. `RLIMIT_CPU` and `RLIMIT_NPROC` are now
  applied (plus the existing `RLIMIT_AS`), and the configured `cpus`/`pids` are
  threaded through.
- **In-sandbox import allowlist is documented as defense-in-depth, not a
  boundary.** It is bypassable via `__globals__` of allowlisted stdlib functions;
  the real isolation is the OS sandbox (Docker/bubblewrap), which is always
  active. Misleading "security" wording removed.

## Reliability & correctness

- **Embedding/indexing no longer time out spuriously (`ollama_client.py`).**
  Non-streaming requests used the short *connect* timeout for the whole call;
  any `embed()`/non-streaming `chat()` longer than ~10s failed. They now use the
  full request timeout. Bare `TimeoutError` is mapped to a clean client error.
- **bubblewrap sandbox works from a virtualenv (`rlm_repl_sandbox.py`).** It
  launched the venv-relative `python3`, which is not bind-mounted into the
  namespace (`execvp … No such file or directory`), so `/srlm` failed under the
  documented run mode. The base interpreter is now resolved and bind-mounted, and
  the availability probe uses the same interpreter and mounts.
- **Action-loop RLM no longer aborts mid-run on large corpora (`services/rlm.py`).**
  Per-batch map-progress events were counted against `max_steps`, so default
  `retrieval_top_k`/batch sizes exhausted the cap and the whole analysis failed
  with no answer. Map progress is bounded by `max_tool_calls` only.
- **Deep-RAG batch budget honored (`services/prompting.py`).** Batch packing used
  `deep_batch_chars` but rendering used a fixed 3500-char cap; the two are now the
  same, so `deep_batch_chars` actually controls batch size.
- **Hybrid retrieval degrades gracefully.** A single stale/mismatched-dimension
  index is skipped instead of failing the query across all selected indexes (a
  single-index mismatch still surfaces a clear error).
- **SQLite atomicity on commit failure (`indexing/registry.py`).** A failed
  depth-0 commit/rollback now force-discards the transaction and drops the shared
  connection, instead of leaking an open transaction into the next operation.
- **FAISS torn-write detection (`indexing/vector_store.py`).** On load, the index
  is rejected (and rebuilt) when `ntotal` disagrees with the chunk-id map length.
- **SSE job streams detect client disconnect.** The analyze / RLM / RLM-REPL event
  generators are now async and stop when the client disconnects, instead of
  polling until the job's terminal status (or the 3600s TTL) and pinning a
  threadpool worker.
- **Async jobs honor a complete result on a late cancel.** A cancel/timeout
  arriving in the small window after completion no longer discards the finished
  answer.
- **OpenAI-compatible generation is cancellable** and uses a streaming path that
  honors the configured connect / stream-idle timeouts.
- **Health check inspects every index** rather than reporting `ok` on the first
  index with FAISS files (which masked corruption in later indexes).
- **LibreOffice extraction is concurrency-safe.** Each `.doc/.odt/.rtf`
  conversion uses an isolated `-env:UserInstallation` profile, so concurrent
  indexing jobs no longer collide/hang on the shared profile.
- **OCR fixes.** `auto` engine falls back to Tesseract on any EasyOCR failure
  (not only `ExtractionError`); a numeric `ocr_gpu_device` actually reaches
  EasyOCR (`cuda:N`); out-of-range PDF page indexes are skipped; `pdf_render_scale`
  is bounded to avoid OOM.
- **`soffice` discovery.** A configured-but-missing `soffice_path` no longer
  shadows a working binary on `PATH` (falls back to `soffice`/`libreoffice`).
- **Chunk overlap is contiguous.** `_tail_overlap` no longer returns a non-tail
  region when the last unit exceeds the overlap budget.
- **Cleaner status codes.** Internal RLM budget exhaustion → 507 (not 409);
  deadline `TimeoutError` → 504; mid-run sandbox loss → 503; the action-loop RLM
  route now re-raises service `HTTPException`s like the REPL route.
- **Recursive RLM (`/srlm`) answer quality.** The model's context now includes the
  same domain synonyms/aliases that RAG and Deep use (`query_synonyms` + built-in
  bundles) as explicit search hints, and the system prompt instructs it to look for
  prohibitions/restrictions and verify that a matched fragment concerns the same
  action before answering a permission/policy question. This addresses a class of
  error where a small model matched a keyword in an unrelated context and answered
  "yes" to an "is X allowed?" question. (Best results still need a capable
  `rlm_repl_generation_model`; for simple policy lookups, `/deep` or `/check`
  remain the synonym-aware, more reliable path.)
- **Misc:** LLM synonym extraction uses the correct `chat()` signature; per-index
  locks are bounded (weakref) instead of growing unboundedly; `request_cancel_jobs`
  with no selector is a safe no-op; a failed single upload rolls back its stored
  file + document row.

## OpenWebUI integration

- **`index:`/`индекс:` override is scoped to `/check`.** It was stripped from
  *every* query, silently corrupting ordinary questions that contained an
  `index:<token>` substring.
- **Admin config fetch is off the event loop.** The blocking `GET /config` in
  `inlet()` is now `asyncio.to_thread`, so a stale 5s cache no longer stalls the
  loop (and concurrent requests).
- **Chat-attachment failures aren't dropped.** Vectorization-stage failures (which
  carry `document_id`/`filename`, not `external_id`) are matched by filename, so
  such files are no longer misclassified as processed and stripped from the
  request.
- **Async-job `410` falls back to the synchronous endpoint** (deep / RLM / REPL)
  once before degrading to plain retrieval, per the documented contract; the SSE
  stream surfaces the gone-job detail instead of an opaque error.
- **Admin `context_template` is brace-safe.** A template containing any `{…}`
  other than `{knowledge}`/`{source_policy}` (e.g. JSON/regex examples) no longer
  raises and silently disables RAG injection.
- **JSON twin tooling fails loudly (`tools/build_filter.py`).** A non-literal valve
  default raises a clear error (instead of silently dropping the key and drifting
  the JSON twin); `Field` detection also accepts attribute-form calls, and a
  syntactically broken filter falls back instead of crashing.
- Web UI: the health line no longer renders a dangling `· ` separator from a
  field the public `/health` does not return.

## Configuration

- **`ConfigUpdate` exposes every persistable field.** The `auto_extract_synonyms*`
  settings were missing, so admin-UI/API edits to them were silently dropped. A
  drift-guard test now enforces parity.
- **Config precedence documented to match the code.** `ZI_RLM_*` env vars override
  `config.json` (which overrides `.env`); the docs previously stated the reverse.
- A malformed `ZI_RLM_QUERY_SYNONYMS` now raises a clear validation error instead
  of crashing startup with an opaque traceback.
- `rlm_repl_max_recursion_depth` is documented as effectively binary today
  (`0` = sub-queries off, `≥1` = one level); sub-models answer flatly and do not
  re-enter the sandbox.

## Verification

```text
ruff check openwebui_zi_rlm/ openwebui_functions/ tools/ tests/   → All checks passed
mypy openwebui_zi_rlm openwebui_functions                         → no issues found
pytest tests/test_openwebui_zi_rlm.py --no-header                 → 177 passed
python3 tools/build_filter.py                                     → JSON twin in sync
```

The recursive RLM (`/srlm`) was verified end-to-end under the bubblewrap backend
from an activated virtualenv (the configuration that previously failed): the
sandbox executed model code and returned a result.

## Upgrade

Drop-in over 0.10.x. Restart the sidecar and re-import the OpenWebUI Function
filter (or its regenerated JSON twin). No config migration required. Operators on
non-standard hosts benefit automatically from the `soffice`/sandbox-interpreter
discovery fixes. A convenience launcher, `run_zi_rlm.sh`, is included for an
interactive, idempotent local startup.
