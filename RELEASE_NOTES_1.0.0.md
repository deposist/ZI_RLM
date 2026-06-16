# ZI_RLM 1.0.0

First **stable** release. `1.0.0` consolidates the line of work shipped across the
`0.9.x`–`0.11.x` prereleases into a version we consider production-ready and whose
HTTP contract, configuration surface, and OpenWebUI filter↔sidecar protocol are now
stable:

- **0.9.0** — initial sidecar: hybrid FAISS + BM25 retrieval, Deep multi-pass RAG,
  document-vs-NMD Compliance Check, per-chat attachment indexing, OCR, single-file
  OpenWebUI Function filter.
- **0.10.0** — true Recursive Language Model (`/rlm/repl`, chat command `/srlm`):
  corpus in a `PROMPT` variable inside a sandboxed Python REPL, model writes code and
  recursively sub-queries itself; Docker or rootless bubblewrap isolation.
- **0.11.0** — hardening/reliability: a full audit surfaced **57 confirmed defects**,
  all fixed (security, reliability, OpenWebUI integration). Backward compatible.

`1.0.0` is backward compatible with `0.10.x`/`0.11.x` indexes and configuration. No
config migration is required.

## What changed since 0.11.0

### Recursive RLM (`/srlm`) answer quality
- The RLM model's context now includes the **same domain synonyms/aliases that RAG and
  Deep use** (`query_synonyms` + built-in bundles) as explicit search hints, and the
  system prompt instructs the model to look for explicit **prohibitions/restrictions**
  and to verify that a matched fragment concerns the **same action** before answering a
  permission/policy ("можно ли X?") question. This targets a class of error where a
  small model matched a keyword in an unrelated context.

### Documentation
- New **`docs/RAG_vs_RLM.md`** — a plain-language explainer of how RAG and RLM differ,
  why RLM depends so heavily on model quality, and when to prefer each mode. Linked from
  the README.
- New **`docs/RUNNING.md`** — a complete, step-by-step launch guide (system
  prerequisites → embedding/generation endpoints → starting the sidecar via
  `run_zi_rlm.sh` or `python -m` → wiring the OpenWebUI filter → indexing → smoke test →
  troubleshooting).
- Documentation reorganized: long-form guides now live under **`docs/`**.

### Tooling
- The release bundle (`tools/build_bundle.py`) now also ships `docs/RAG_vs_RLM.md` and
  `docs/RUNNING.md`, so README links resolve inside an unpacked bundle.

## Operational note — answer quality is bounded by the generation model

A practical finding worth stating plainly, because it is the single biggest lever on
answer correctness and **is not a code issue**:

- Hybrid retrieval (FAISS + BM25 + RRF + synonyms, embeddings via `bge-m3`) reliably
  surfaces the correct passage — including the relevant *prohibition* — at or near rank 1
  for policy/permission questions.
- The remaining failure mode is the **generation model** misreading that passage (e.g.
  inverting a negation, or conflating two contexts). This happens in `/deep` *and*
  `/srlm` when the configured generation model is weak, and `/srlm` is the more fragile
  path because a weak model also drives its code-writing and self-verification.
- **Recommendation:** point `deep_generation_model` / `rlm_repl_generation_model` /
  `compliance_generation_model` at a capable **instruction-following** model (an official
  `-Instruct`/`-it` checkpoint, not a roleplay/"uncensored" finetune). For
  permission/policy lookups, `/deep` or `/check` remain more reliable than `/srlm`.
  Embeddings (`bge-m3`) do not need changing — retrieval is not the bottleneck.

## Verification

```text
ruff check openwebui_zi_rlm/ openwebui_functions/ tools/ tests/   → All checks passed
mypy openwebui_zi_rlm openwebui_functions                         → no issues found
pytest tests/test_openwebui_zi_rlm.py --no-header                 → all passed
python3 tools/build_filter.py                                     → JSON twin in sync
```

## Upgrade

Drop-in over `0.10.x`/`0.11.x`. Restart the sidecar and re-import the OpenWebUI Function
filter (or its regenerated JSON twin). No config migration required. See
[`docs/RUNNING.md`](docs/RUNNING.md) for a full first-run walkthrough.
