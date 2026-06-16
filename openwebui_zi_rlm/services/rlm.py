"""Restricted-runtime Recursive Language Model orchestration."""

from __future__ import annotations

import time
from typing import Any, Callable

try:
    from fastapi import HTTPException
except Exception:  # pragma: no cover - mirrors route import tolerance
    class HTTPException(RuntimeError):  # type: ignore[no-redef]
        def __init__(self, status_code: int, detail: str):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

from ..config import SidecarConfig
from ..indexing.service import RagService, chunk_locator, chunk_quote
from ..text_utils import clean_quote_text, compact_dialog_context, trim_text
from .analysis import make_ollama_client, progress_event, resolve_generation_model
from .prompting import clamp_int


RLM_TOOLS = {"search", "read_chunks", "map_answer", "reduce_answers", "final_answer"}


class RlmCancelled(RuntimeError):
    pass


class RlmActionError(ValueError):
    pass


class RlmBudgetExceeded(RuntimeError):
    """An internal RLM resource cap (max_steps / max_tool_calls) was exhausted.

    This is a server-side limit, distinct from a client validation error, so it
    maps to a 5xx rather than a 409.
    """

    pass


def validate_rlm_action(
    action: dict[str, Any],
    *,
    allowed_chunk_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Validate one model-selected action before any side effect is allowed."""
    if not isinstance(action, dict):
        raise RlmActionError("RLM action must be a JSON object")
    tool = str(action.get("tool") or action.get("action") or "").strip()
    if tool not in RLM_TOOLS:
        raise RlmActionError(f"RLM tool is not allowed: {tool or '<empty>'}")
    raw_args = action.get("args") or {}
    if not isinstance(raw_args, dict):
        raise RlmActionError("RLM action args must be a JSON object")
    args = dict(raw_args)
    if tool == "search":
        query = str(args.get("query") or "").strip()
        if not query:
            raise RlmActionError("search.query is required")
    elif tool == "read_chunks":
        raw_ids = args.get("chunk_ids") or []
        if not isinstance(raw_ids, list):
            raise RlmActionError("read_chunks.chunk_ids must be a list")
        chunk_ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        if not chunk_ids:
            raise RlmActionError("read_chunks.chunk_ids is required")
        # None means "unrestricted"; an explicit (possibly empty) set means only
        # those chunk_ids are readable — so an empty set blocks every chunk_id.
        if allowed_chunk_ids is not None:
            blocked = [chunk_id for chunk_id in chunk_ids if chunk_id not in allowed_chunk_ids]
            if blocked:
                raise RlmActionError("read_chunks can only read chunks returned by search")
        args["chunk_ids"] = chunk_ids
    elif tool in {"map_answer", "reduce_answers", "final_answer"}:
        if "query" in args and not str(args.get("query") or "").strip():
            raise RlmActionError(f"{tool}.query cannot be empty")
    return {"tool": tool, "args": args}


def _raise_if_cancelled(cancel_check: Callable[[], bool] | None, *, deadline: float) -> None:
    if cancel_check is not None and cancel_check():
        raise RlmCancelled("RLM analysis canceled")
    if time.monotonic() > deadline:
        raise TimeoutError("RLM analysis timed out")


def _source_from_doc(index: int, doc: dict[str, Any]) -> dict[str, Any]:
    text = str(doc.get("text") or "")
    locator = str(doc.get("locator") or chunk_locator(text, doc.get("chunk_no")))
    quote = str(doc.get("quote") or chunk_quote(text))
    return {
        "id": f"S{index}",
        "index_id": str(doc.get("index_id") or ""),
        "index_name": str(doc.get("index_name") or ""),
        "document_id": str(doc.get("document_id") or ""),
        "chunk_id": str(doc.get("chunk_id") or doc.get("id") or ""),
        "chunk_no": doc.get("chunk_no"),
        "source": str(doc.get("source") or doc.get("filename") or doc.get("source_path") or "unknown"),
        "source_path": str(doc.get("source_path") or doc.get("stored_path") or ""),
        "locator": locator,
        "quote": clean_quote_text(quote),
        "score": float(doc.get("score") or 0.0),
    }


def _source_details(sources: list[dict[str, Any]]) -> str:
    lines = ["<details>", "<summary>Источники</summary>", ""]
    for source in sources:
        lines.append(
            f"{source['id']}. **{source['source']}** "
            f"({source['locator']}, score={float(source.get('score') or 0.0):.3f})"
        )
        quote = trim_text(str(source.get("quote") or ""), 420)
        if quote:
            lines.append(f"   > {quote}")
        lines.append("")
    lines.append("</details>")
    return "\n".join(lines)


def _format_docs_for_prompt(docs: list[dict[str, Any]], sources: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for doc, source in zip(docs, sources):
        text = trim_text(str(doc.get("text") or ""), 3200)
        blocks.append(
            f"[{source['id']}] Источник: {source['source']}\n"
            f"Локатор: {source['locator']}\n"
            f"Score: {float(source.get('score') or 0.0):.3f}\n"
            f"Текст:\n{text}"
        )
    return "\n\n".join(blocks)


def _pack_docs(docs: list[dict[str, Any]], sources: list[dict[str, Any]], *, batch_chars: int) -> list[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    batches: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
    current_docs: list[dict[str, Any]] = []
    current_sources: list[dict[str, Any]] = []
    current_chars = 0
    for doc, source in zip(docs, sources):
        block_chars = len(str(doc.get("text") or "")) + 400
        if current_docs and current_chars + block_chars > batch_chars:
            batches.append((current_docs, current_sources))
            current_docs = []
            current_sources = []
            current_chars = 0
        current_docs.append(doc)
        current_sources.append(source)
        current_chars += block_chars
    if current_docs:
        batches.append((current_docs, current_sources))
    return batches


def _extractive_answer(query: str, sources: list[dict[str, Any]]) -> str:
    if not sources:
        return "В базе знаний не найдено релевантных фрагментов для RLM-анализа."
    bullets = []
    for source in sources[:8]:
        quote = trim_text(str(source.get("quote") or ""), 360)
        bullets.append(f"- [{source['id']}] {quote}")
    return (
        f"По запросу: {query}\n\n"
        "RLM выполнил restricted поиск по чанкам. Ключевые найденные фрагменты:\n"
        + "\n".join(bullets)
        + "\n\n"
        + _source_details(sources)
    )


def _chat(
    client: Any,
    model: str,
    prompt: str,
    *,
    max_tokens: int,
    cancel_check: Callable[[], bool] | None,
) -> str:
    return str(
        client.chat(
            model,
            [
                {
                    "role": "system",
                    "content": (
                        "Ты RLM runtime в ограниченном режиме. Используй только переданный "
                        "контекст, не запрашивай внешние файлы и не выдумывай источники."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            num_predict=max_tokens,
            cancel_check=cancel_check,
        )
    ).strip()


def _resolve_model(payload: Any, cfg: SidecarConfig, client: Any) -> str:
    candidates = [
        str(getattr(payload, "generation_model", "") or "").strip(),
        str(getattr(cfg, "rlm_generation_model", "") or "").strip(),
        str(getattr(cfg, "deep_generation_model", "") or "").strip(),
    ]
    candidates = [item for item in candidates if item]
    if not candidates:
        return ""
    if not hasattr(client, "list_models"):
        return candidates[0]
    return resolve_generation_model(candidates, client)


def run_rlm_analysis(
    payload: Any,
    *,
    cfg: SidecarConfig,
    service: RagService,
    progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    query = str(getattr(payload, "query", "") or "").strip()
    if not query:
        return {
            "answer": "",
            "context": "",
            "sources": [],
            "trace": [],
            "recursion_tree": {"query": "", "depth": 0, "children": []},
            "stats": {"steps": 0, "tool_calls": 0, "max_depth": int(getattr(cfg, "rlm_max_depth", 1) or 1)},
            "model": "",
        }
    if not bool(getattr(cfg, "rlm_enabled", True)):
        raise HTTPException(status_code=409, detail="RLM is disabled")

    started = time.monotonic()
    timeout_sec = clamp_int(getattr(cfg, "rlm_timeout_sec", 900), 900, 1, 7200)
    deadline = started + timeout_sec
    max_depth = clamp_int(getattr(payload, "max_depth", None), int(getattr(cfg, "rlm_max_depth", 1) or 1), 0, 8)
    max_steps = clamp_int(getattr(payload, "max_steps", None), int(getattr(cfg, "rlm_max_steps", 24) or 24), 1, 200)
    max_tool_calls = clamp_int(getattr(cfg, "rlm_max_tool_calls", 80), 80, 1, 500)
    top_k = clamp_int(getattr(payload, "top_k", None), int(getattr(cfg, "retrieval_top_k", 70) or 70), 1, 500)
    raw_score_threshold = getattr(payload, "score_threshold", None)
    score_threshold = (
        float(raw_score_threshold)
        if raw_score_threshold is not None
        else float(getattr(cfg, "score_threshold", 0.5) or 0.5)
    )
    trace_requested = getattr(payload, "trace", None)
    trace_visible = bool(getattr(cfg, "rlm_trace_visible", True))
    include_trace = bool(trace_visible if trace_requested is None else trace_requested)
    mode = str(getattr(payload, "mode", "answer") or "answer").strip().lower()
    if mode not in {"answer", "context"}:
        mode = "answer"

    trace: list[dict[str, Any]] = []
    internal_steps: list[dict[str, Any]] = []
    capped_steps = 0
    tool_calls = 0

    def add_step(tool: str, message: str, *, counts: bool = True, **extra: Any) -> None:
        nonlocal capped_steps
        # Only "reasoning" steps count against max_steps. Per-batch map progress
        # scales with corpus size, not reasoning depth, and is already bounded by
        # max_tool_calls — counting it here aborted large analyses mid-run (H-2).
        if counts:
            if capped_steps >= max_steps:
                raise RlmBudgetExceeded("RLM max_steps exceeded")
            capped_steps += 1
        event = {
            "step": len(internal_steps) + 1,
            "tool": tool,
            "message": message,
            "ts": round(time.time(), 3),
        }
        event.update(extra)
        internal_steps.append(event)
        if include_trace:
            trace.append(dict(event))
        progress_event(progress, tool, message, **extra)

    def count_tool_call() -> None:
        nonlocal tool_calls
        tool_calls += 1
        if tool_calls > max_tool_calls:
            raise RlmBudgetExceeded("RLM max_tool_calls exceeded")

    dialog_context = compact_dialog_context(getattr(payload, "messages", []) or [], max_messages=4)
    client = make_ollama_client(
        cfg,
        request_timeout=float(getattr(cfg, "rlm_timeout_sec", timeout_sec) or timeout_sec),
        connect_timeout=float(getattr(cfg, "connect_timeout_sec", 10.0) or 10.0),
        stream_idle_timeout=float(getattr(cfg, "stream_idle_timeout_sec", 120.0) or 120.0),
    )
    model = _resolve_model(payload, cfg, client)

    _raise_if_cancelled(cancel_check, deadline=deadline)
    search_action = validate_rlm_action(
        {
            "tool": "search",
            "args": {
                "query": query,
                "top_k": top_k,
                "score_threshold": score_threshold,
            },
        }
    )
    count_tool_call()
    add_step("search", "RLM search started", query=query, top_k=top_k, done=False)
    retrieval = service.retrieve(
        str(search_action["args"]["query"]),
        index_ids=getattr(payload, "index_ids", None) or None,
        extra_index_ids=getattr(payload, "extra_index_ids", None) or None,
        embedding_model=getattr(payload, "embedding_model", None) or None,
        top_k=top_k,
        score_threshold=score_threshold,
    )
    raw_docs = [dict(item) for item in retrieval.get("results") or [] if isinstance(item, dict)]
    add_step("search", "RLM search completed", results=len(raw_docs), done=True)

    allowed_chunk_ids = {str(doc.get("chunk_id") or "") for doc in raw_docs if str(doc.get("chunk_id") or "")}
    selected_chunk_ids = [str(doc.get("chunk_id") or "") for doc in raw_docs if str(doc.get("chunk_id") or "")]
    if selected_chunk_ids:
        validate_rlm_action(
            {"tool": "read_chunks", "args": {"chunk_ids": selected_chunk_ids}},
            allowed_chunk_ids=allowed_chunk_ids,
        )
    count_tool_call()
    _raise_if_cancelled(cancel_check, deadline=deadline)
    add_step("read_chunks", "RLM reads active chunks", chunks=len(selected_chunk_ids), done=False)
    chunk_rows = service.registry.chunks_by_ids(selected_chunk_ids)
    chunk_by_id = {str(row.get("id") or ""): dict(row) for row in chunk_rows}
    docs: list[dict[str, Any]] = []
    for doc in raw_docs:
        chunk_id = str(doc.get("chunk_id") or "")
        row = chunk_by_id.get(chunk_id)
        if row:
            merged = dict(doc)
            merged["text"] = row.get("text") or doc.get("text") or ""
            merged["source"] = doc.get("source") or row.get("filename") or row.get("source_path") or "unknown"
            merged["source_path"] = doc.get("source_path") or row.get("source_path") or row.get("stored_path") or ""
            docs.append(merged)
        elif doc.get("text"):
            docs.append(doc)
    sources = [_source_from_doc(index, doc) for index, doc in enumerate(docs, start=1)]
    add_step("read_chunks", "RLM chunks ready", chunks=len(docs), done=True)

    if not docs:
        stats = {
            "steps": len(internal_steps),
            "tool_calls": tool_calls,
            "retrieved": len(raw_docs),
            "chunks_read": 0,
            "map_answers": 0,
            "max_depth": max_depth,
            "max_steps": max_steps,
            "elapsed_sec": round(time.monotonic() - started, 3),
        }
        context = "RLM restricted-runtime context.\nРелевантные чанки не найдены."
        answer = "" if mode == "context" else _extractive_answer(query, [])
        return {
            "answer": answer,
            "context": context,
            "sources": [],
            "trace": trace,
            "recursion_tree": {"query": query, "depth": 0, "max_depth": max_depth, "steps": internal_steps, "children": []},
            "stats": stats,
            "model": model,
        }

    batch_chars = max(1500, min(64000, int(getattr(cfg, "context_batch_chars", 10000) or 10000)))
    batches = _pack_docs(docs, sources, batch_chars=batch_chars)
    notes: list[str] = []
    for batch_no, (batch_docs, batch_sources) in enumerate(batches, start=1):
        _raise_if_cancelled(cancel_check, deadline=deadline)
        validate_rlm_action({"tool": "map_answer", "args": {"query": query}})
        count_tool_call()
        add_step("map_answer", f"RLM map batch {batch_no}/{len(batches)}", counts=False, batch=batch_no, total_batches=len(batches), done=False)
        if model:
            prompt = (
                f"Вопрос: {query}\n\n"
                f"{'Контекст диалога:' + chr(10) + dialog_context + chr(10) + chr(10) if dialog_context else ''}"
                "Проанализируй только эти чанки. Верни факты, ограничения и выводы, "
                "подкрепляя каждый вывод ссылкой вида [S1].\n\n"
                f"{_format_docs_for_prompt(batch_docs, batch_sources)}"
            )
            note = _chat(
                client,
                model,
                prompt,
                max_tokens=clamp_int(getattr(cfg, "rlm_step_max_tokens", 1024), 1024, 128, 8192),
                cancel_check=cancel_check,
            )
        else:
            note = "\n".join(
                f"[{source['id']}] {trim_text(str(source.get('quote') or ''), 360)}"
                for source in batch_sources
            )
        notes.append(note)
        add_step("map_answer", f"RLM map batch {batch_no}/{len(batches)} ready", counts=False, batch=batch_no, total_batches=len(batches), done=True)

    _raise_if_cancelled(cancel_check, deadline=deadline)
    validate_rlm_action({"tool": "reduce_answers", "args": {"query": query}})
    count_tool_call()
    add_step("reduce_answers", "RLM reduce started", notes=len(notes), done=False)
    reduced = "\n\n".join(note for note in notes if note.strip())
    if model and len(notes) > 1:
        reduced = _chat(
            client,
            model,
            (
                f"Вопрос: {query}\n\n"
                "Объедини промежуточные ответы без внешних знаний. Сохрани ссылки [S#].\n\n"
                f"{reduced}"
            ),
            max_tokens=clamp_int(getattr(cfg, "rlm_step_max_tokens", 1024), 1024, 128, 8192),
            cancel_check=cancel_check,
        )
    add_step("reduce_answers", "RLM reduce completed", done=True)

    _raise_if_cancelled(cancel_check, deadline=deadline)
    validate_rlm_action({"tool": "final_answer", "args": {"query": query}})
    count_tool_call()
    add_step("final_answer", "RLM final synthesis started", done=False)
    sources_text = _source_details(sources)
    if model:
        answer = _chat(
            client,
            model,
            (
                f"Вопрос: {query}\n\n"
                "Сформируй итоговый ответ только по промежуточным выводам ниже. "
                "Каждый фактический тезис подкрепляй [S#]. В конце добавь HTML-спойлер источников.\n\n"
                f"Промежуточные выводы:\n{reduced}\n\n"
                f"Разрешённые источники:\n{sources_text}"
            ),
            max_tokens=clamp_int(getattr(cfg, "rlm_final_max_tokens", 2048), 2048, 256, 8192),
            cancel_check=cancel_check,
        )
        if "<details>" not in answer:
            answer = f"{answer.rstrip()}\n\n{sources_text}"
    else:
        answer = _extractive_answer(query, sources)
    add_step("final_answer", "RLM final synthesis completed", done=True)

    context = (
        "RLM restricted-runtime context.\n"
        f"Вопрос: {query}\n"
        f"Статистика: retrieved={len(raw_docs)}, chunks={len(docs)}, batches={len(batches)}, "
        f"max_depth={max_depth}, steps={len(internal_steps)}.\n\n"
        f"{reduced}\n\n"
        f"{sources_text}"
    )
    stats = {
        "steps": len(internal_steps),
        "tool_calls": tool_calls,
        "retrieved": len(raw_docs),
        "chunks_read": len(docs),
        "map_answers": len(notes),
        "max_depth": max_depth,
        "max_steps": max_steps,
        "max_tool_calls": max_tool_calls,
        "elapsed_sec": round(time.monotonic() - started, 3),
    }
    return {
        "answer": "" if mode == "context" else answer,
        "context": context,
        "sources": sources,
        "trace": trace,
        "recursion_tree": {"query": query, "depth": 0, "max_depth": max_depth, "steps": internal_steps, "children": []},
        "stats": stats,
        "model": model,
    }


__all__ = [
    "RLM_TOOLS",
    "RlmActionError",
    "RlmBudgetExceeded",
    "RlmCancelled",
    "run_rlm_analysis",
    "validate_rlm_action",
]
