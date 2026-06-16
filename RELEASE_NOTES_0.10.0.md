# ZI_RLM 0.10.0

Feature release that adds a **true Recursive Language Model (RLM)** mode alongside the
existing hybrid RAG and Deep RAG pipelines. This is the inference paradigm from
*Recursive Language Models* (Zhang et al., MIT CSAIL, arXiv:2512.24601): instead of
stuffing a large corpus into the model context window, the corpus is placed in a
`PROMPT` variable inside a sandboxed Python REPL, and the model writes code to inspect,
slice, and **recursively sub-query itself** over the data. Only the results of that code
re-enter the context, which sidesteps context-window limits and context rot.

> The previously shipped `/rlm/analyze` ("restricted-runtime RLM") is unchanged. It is a
> map-reduce pass over RAG retrieval. The new `/rlm/repl` is the recursive,
> code-executing RLM. Both coexist.

## New: Recursive Language Model (`/rlm/repl`)

- **Prompt-as-environment.** The corpus is loaded into a `PROMPT` variable. The root
  model receives only metadata (length) plus a head/tail preview and writes one
  `python` code block per iteration.
- **Recursive self-calls.** Inside the sandbox the model calls `llm_query(text, question)`
  / `rlm(text, question)` to spawn depth-limited sub-queries over slices of the corpus.
  Because the sandbox has no network, sub-queries are fulfilled by the host via a
  two-pass probe→resolve protocol and seeded back into the sandbox cache.
- **Context sources.** `source=rag` (top-k chunks), `source=document` (one document's
  full text), or `source=index`/`all` (whole index, char-capped). The model can navigate
  the entire corpus, enabling whole-corpus aggregation that top-k RAG cannot do.
- **Sandboxed code execution.** Untrusted, model-authored Python runs in an isolated
  sandbox with **no network**, a read-only root filesystem, a non-root user, and
  CPU/memory/PID limits. Two pluggable backends:
  - **Docker** (default when the daemon is reachable): one ephemeral
    `--network none --read-only` container per iteration.
  - **bubblewrap (`bwrap`)**: rootless fallback (`--unshare-all --unshare-net`,
    read-only binds, RLIMIT_AS) for hosts without Docker access.

  Backend is chosen by `rlm_repl_sandbox_backend` (`auto` | `docker` | `bwrap`). A
  second defense layer restricts in-sandbox imports to a safe standard-library allowlist.
- **Reasoning transcript.** The result carries a full `reasoning` string: the main
  model's code, captured `stdout`, and each sub-agent's question/answer per iteration.

### New REST endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/rlm/repl` | Synchronous recursive RLM analysis. |
| POST | `/rlm/repl/jobs` | Async recursive RLM job (poll or SSE-stream). |
| GET | `/rlm/repl/jobs/{id}` | Job snapshot. |
| GET | `/rlm/repl/jobs/{id}/events` | SSE event stream. |
| POST | `/rlm/repl/jobs/{id}/cancel` | Cooperative cancel. |

### New configuration keys (`rlm_repl_*`)

`rlm_repl_enabled`, `rlm_repl_generation_provider` / `_base_url` / `_api_key` / `_model`,
`rlm_repl_source`, `rlm_repl_top_k`, `rlm_repl_prompt_max_chars`, `rlm_repl_preview_chars`,
`rlm_repl_max_iterations`, `rlm_repl_max_recursion_depth`, `rlm_repl_sub_call_budget`,
`rlm_repl_root_max_tokens`, `rlm_repl_sub_max_tokens`, `rlm_repl_timeout_sec`,
`rlm_repl_iteration_timeout_sec`, `rlm_repl_sandbox_backend`, `rlm_repl_sandbox_image`,
`rlm_repl_bwrap_path`, `rlm_repl_sandbox_mem_mb`, `rlm_repl_sandbox_cpus`,
`rlm_repl_sandbox_pids`, `rlm_repl_docker_path`, `rlm_repl_trace_visible`.

Every key has a matching `ZI_RLM_RLM_REPL_*` environment variable. The recursive-RLM
generation provider falls back to the shared `deep_generation_*` settings when unset.

## OpenWebUI integration

The single-file Function filter (`openwebui_functions/zi_rlm_filter.py`, exported as
`zi_rlm_filter.openwebui.json`) now drives the recursive RLM directly from chat:

- **`/srlm <question>`** runs the recursive RLM explicitly.
- **Auto-trigger** on phrases such as *исследуй*, *проанализируй*, *рекурсивно*,
  *сколько раз встречается*, *найди все упоминания* (configurable via
  `rlm_repl_trigger_phrases`). The recursive RLM takes precedence over `/rlm` and `/deep`.
- **Context source** is `index` when the chat has attachments (per-chat
  `owui_chat_<id>` index), otherwise `rag`.
- **Live progress** is streamed via SSE (like `/deep`): corpus load, per-iteration code
  execution, sub-calls, finalization.
- **Reasoning rendering.** The assistant message is composed as
  `<think>…full reasoning transcript…</think>` followed by the final answer outside the
  reasoning block, so OpenWebUI shows the sub-agent and main-model steps as reasoning and
  the answer as the response.

New filter valves: `rlm_repl_enabled`, `rlm_repl_auto_enabled`,
`rlm_repl_generation_model`, `rlm_repl_max_iterations`, `rlm_repl_max_recursion_depth`,
`rlm_repl_timeout_sec`, `rlm_repl_trigger_phrases` (admin) and `rlm_repl_enabled`,
`rlm_repl_auto_enabled` (per-user).

## Verification

```text
ruff check openwebui_zi_rlm/ openwebui_functions/ tools/ tests/   → All checks passed
mypy openwebui_zi_rlm openwebui_functions                         → no issues found
pytest tests/test_openwebui_zi_rlm.py --no-header                 → 176 passed
```

End-to-end verified against an OpenAI-compatible local model: the recursive RLM
performed whole-corpus aggregation (counting a phrase across an entire document) that
top-k RAG cannot, with code executing in both the Docker and bubblewrap sandboxes and
recursive sub-calls visible in the reasoning trace.

## Upgrade

Backward compatible with 0.9.x indexes and configuration. The recursive RLM is additive:

- Restart the sidecar and re-import the OpenWebUI Function filter.
- For the Docker sandbox backend, ensure the sidecar user can reach the Docker daemon
  (member of the `docker` group) and that the `python:3.12-slim` image is available
  (`docker pull python:3.12-slim`). On hosts without Docker access, set
  `rlm_repl_sandbox_backend=auto` (the default) to fall back to rootless bubblewrap, or
  `bwrap` explicitly.
- Point recursive-RLM generation at your model via `rlm_repl_generation_*` or rely on the
  shared `deep_generation_*` settings.
