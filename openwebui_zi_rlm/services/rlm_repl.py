"""Recursive Language Model (REPL) orchestration.

This implements the Recursive Language Model paradigm (Zhang et al., MIT CSAIL,
arXiv:2512.24601): instead of stuffing a large corpus into the model's context
window, the corpus is placed in a ``PROMPT`` variable inside a sandboxed Python
REPL. The root model is given only metadata and a short preview, and it writes
Python code to inspect, slice, and recursively sub-query the corpus through an
``llm_query`` / ``rlm`` helper. Only the results of that code re-enter the
model's context, which sidesteps context-window limits and context rot.

The untrusted, model-authored code runs in :mod:`rlm_repl_sandbox` (Docker or
rootless bubblewrap). Because the sandbox has no network, recursive
``llm_query`` calls are fulfilled by the host: each REPL iteration runs as a
probe pass (collect requested sub-queries) followed by a resolve pass (re-run
with answers seeded into the sandbox cache). Sub-queries are answered by
recursively invoking the language model with a fresh, small context.
"""

from __future__ import annotations

import re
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
from ..indexing.service import RagService, chunk_locator, retrieval_query_variants
from ..ollama_client import OpenAIChatClient, make_generation_client
from ..text_utils import compact_dialog_context, trim_text
from .analysis import progress_event, resolve_generation_model
from .prompting import clamp_int
from .rlm_repl_sandbox import (
    SandboxResult,
    SandboxUnavailable,
    run_sandboxed_code,
    select_backend,
)


class RlmReplCancelled(RuntimeError):
    pass


CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)

ROOT_SYSTEM_PROMPT = (
    "Ты RLM-движок (Recursive Language Model). У тебя есть Python REPL, в котором "
    "переменная PROMPT хранит весь корпус (он слишком большой, чтобы прочитать его "
    "целиком). НЕ проси прислать PROMPT — вместо этого пиши код, который его исследует.\n\n"
    "Доступно в REPL:\n"
    "- PROMPT: str — весь корпус.\n"
    "- llm_query(text, question) -> str — задать под-вопрос языковой модели по фрагменту "
    "text; ответ возвращается строкой. Это рекурсивный вызов: дроби большой текст на "
    "части и агрегируй ответы.\n"
    "- rlm(text, question) — синоним llm_query.\n"
    "- стандартные модули: re, json, math, collections, itertools, functools, statistics, "
    "string, textwrap, difflib, heapq, bisect.\n\n"
    "Стратегия (важно):\n"
    "- СНАЧАЛА найди в PROMPT релевантные места по ключевым словам из вопроса "
    "(и их синонимам/формам) через regex или поиск подстроки, и выведи найденные "
    "фрагменты через print(). Не считай статистику и не строй гипотез, пока не "
    "посмотрел реальные фрагменты текста.\n"
    "- Если прямого совпадения нет, расширяй поиск: разбей PROMPT на части и "
    "примени llm_query к подходящим фрагментам.\n"
    "- Для вопросов о допустимости/запрете («можно ли», «допустимо ли», "
    "«разрешено ли») ищи не только разрешения, но и ЯВНЫЕ запреты/ограничения "
    "именно по этому действию (например: «запрещено», «не допускается», "
    "«запрещается», «нельзя», «ограничено», «только с согласования»). Фрагмент, "
    "где то же слово/понятие упомянуто в ДРУГОМ действии или контексте, НЕ "
    "является ответом на вопрос: убедись, что найденный текст относится именно к "
    "тому действию, о котором спрашивают, а не к похожему. При любом сомнении "
    "подтверди вывод через llm_query(фрагмент, вопрос) прежде чем писать "
    "FINAL_ANSWER. Если в тексте есть и разрешение, и запрет — приоритет у более "
    "конкретного/ограничивающего правила.\n"
    "- Отвечай строго по тексту PROMPT, не выдумывай числа и факты.\n\n"
    "Правила вывода:\n"
    "1. На каждом шаге выводи РОВНО ОДИН блок ```python ... ``` и ничего больше.\n"
    "2. Используй print(), чтобы видеть промежуточные результаты на следующем шаге.\n"
    "3. Переменные и модули (re, json, ...) уже доступны и сохраняются между шагами; "
    "import не требуется.\n"
    "4. Когда ответ найден в тексте, присвой его строке FINAL_ANSWER (например "
    "FINAL_ANSWER = '...'). Это завершает работу.\n"
    "5. Не пытайся обращаться к сети, файлам или ОС — это запрещено песочницей."
)


def make_rlm_repl_client(
    cfg: SidecarConfig,
    *,
    request_timeout: float,
    connect_timeout: float,
    stream_idle_timeout: float,
) -> Any:
    """Build the generation client for the RLM REPL.

    Prefers the dedicated ``rlm_repl_generation_*`` provider settings and falls
    back to the shared ``deep_generation_*`` settings when they are unset, so a
    single OpenAI-compatible endpoint can serve both.
    """
    provider = str(getattr(cfg, "rlm_repl_generation_provider", "") or "").strip()
    base_url = str(getattr(cfg, "rlm_repl_generation_base_url", "") or "").strip()
    if provider or base_url:
        openai_providers = {"openai", "openai-compatible", "llamacpp", "llama.cpp", "giga"}
        if provider.lower() in openai_providers or (base_url and provider.lower() != "ollama"):
            return OpenAIChatClient(
                base_url or "http://127.0.0.1:8081/v1",
                api_key=str(getattr(cfg, "rlm_repl_generation_api_key", "") or ""),
                timeout=request_timeout,
                connect_timeout=connect_timeout,
                request_timeout=request_timeout,
                stream_idle_timeout=stream_idle_timeout,
            )
    return make_generation_client(
        cfg,
        request_timeout=request_timeout,
        connect_timeout=connect_timeout,
        stream_idle_timeout=stream_idle_timeout,
    )


def _resolve_model(payload: Any, cfg: SidecarConfig, client: Any) -> str:
    candidates = [
        str(getattr(payload, "generation_model", "") or "").strip(),
        str(getattr(cfg, "rlm_repl_generation_model", "") or "").strip(),
        str(getattr(cfg, "deep_generation_model", "") or "").strip(),
    ]
    candidates = [item for item in candidates if item]
    if not candidates:
        return ""
    if not hasattr(client, "list_models"):
        return candidates[0]
    return resolve_generation_model(candidates, client)


def _load_rag_prompt(
    payload: Any,
    cfg: SidecarConfig,
    service: RagService,
    *,
    top_k: int,
    score_threshold: float,
) -> tuple[str, list[dict[str, Any]]]:
    retrieval = service.retrieve(
        str(getattr(payload, "query", "") or ""),
        index_ids=getattr(payload, "index_ids", None) or None,
        extra_index_ids=getattr(payload, "extra_index_ids", None) or None,
        embedding_model=getattr(payload, "embedding_model", None) or None,
        top_k=top_k,
        score_threshold=score_threshold,
    )
    docs = [dict(item) for item in retrieval.get("results") or [] if isinstance(item, dict)]
    sources: list[dict[str, Any]] = []
    blocks: list[str] = []
    for index, doc in enumerate(docs, start=1):
        text = str(doc.get("text") or "")
        source = str(doc.get("source") or doc.get("filename") or "unknown")
        locator = str(doc.get("locator") or chunk_locator(text, doc.get("chunk_no")))
        sources.append(
            {
                "id": f"S{index}",
                "source": source,
                "locator": locator,
                "chunk_id": str(doc.get("chunk_id") or ""),
                "score": float(doc.get("score") or 0.0),
            }
        )
        blocks.append(f"[S{index}] source={source} locator={locator}\n{text}")
    return "\n\n".join(blocks), sources


def _load_document_prompt(
    payload: Any,
    service: RagService,
) -> tuple[str, list[dict[str, Any]]]:
    document_id = str(getattr(payload, "document_id", "") or "").strip()
    if not document_id:
        raise HTTPException(status_code=409, detail="source='document' requires document_id")
    document = service.registry.get_document(document_id)
    if not document or document.get("deleted_at"):
        raise HTTPException(status_code=409, detail=f"Document not found: {document_id}")
    text = service.registry.document_chunks_text(document_id)
    source = str(document.get("filename") or document.get("source_path") or document_id)
    return text, [{"id": "S1", "source": source, "locator": "весь документ", "score": 0.0}]


def _load_index_prompt(
    payload: Any,
    cfg: SidecarConfig,
    service: RagService,
    *,
    max_chars: int,
) -> tuple[str, list[dict[str, Any]]]:
    index_ids = [str(item).strip() for item in (getattr(payload, "index_ids", None) or []) if str(item).strip()]
    if not index_ids:
        index_ids = [str(item).strip() for item in (cfg.default_index_ids or []) if str(item).strip()]
    if not index_ids:
        index_ids = [str(item.get("id")) for item in service.registry.list_indexes()]
    blocks: list[str] = []
    sources: list[dict[str, Any]] = []
    total = 0
    counter = 0
    for index_id in index_ids:
        for document in service.registry.list_documents(index_id):
            text = service.registry.document_chunks_text(str(document.get("id") or ""))
            if not text.strip():
                continue
            counter += 1
            source = str(document.get("filename") or document.get("source_path") or document.get("id"))
            block = f"[D{counter}] source={source}\n{text}"
            total += len(block)
            if total > max_chars:
                break
            blocks.append(block)
            sources.append({"id": f"D{counter}", "source": source, "locator": "весь документ", "score": 0.0})
        if total > max_chars:
            break
    return "\n\n".join(blocks), sources


def _load_prompt_corpus(
    payload: Any,
    cfg: SidecarConfig,
    service: RagService,
    *,
    source: str,
    top_k: int,
    score_threshold: float,
    max_chars: int,
) -> tuple[str, list[dict[str, Any]], str]:
    if source == "document":
        text, sources = _load_document_prompt(payload, service)
        return trim_text(text, max_chars), sources, "document"
    if source in {"index", "all"}:
        text, sources = _load_index_prompt(payload, cfg, service, max_chars=max_chars)
        return text, sources, "index"
    text, sources = _load_rag_prompt(
        payload, cfg, service, top_k=top_k, score_threshold=score_threshold
    )
    return trim_text(text, max_chars), sources, "rag"


def _extract_code(reply: str) -> str:
    match = CODE_BLOCK_RE.search(reply or "")
    if match:
        return match.group(1).strip()
    return ""


def _chat(
    client: Any,
    model: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    cancel_check: Callable[[], bool] | None,
) -> str:
    return str(
        client.chat(
            model,
            messages,
            temperature=0.1,
            num_predict=max_tokens,
            cancel_check=cancel_check,
        )
    ).strip()


def _answer_sub_query(
    client: Any,
    model: str,
    *,
    text: str,
    question: str,
    max_tokens: int,
    cancel_check: Callable[[], bool] | None,
) -> str:
    prompt = (
        "Ответь на под-вопрос, используя ТОЛЬКО приведённый фрагмент. "
        "Если ответа во фрагменте нет, ответь 'нет данных'.\n\n"
        f"Под-вопрос: {question or 'Кратко изложи ключевые факты этого фрагмента.'}\n\n"
        f"Фрагмент:\n{trim_text(text, 12000)}"
    )
    return _chat(
        client,
        model,
        [
            {"role": "system", "content": "Ты под-модель RLM. Работай только по переданному фрагменту."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=max_tokens,
        cancel_check=cancel_check,
    )


def run_rlm_repl_analysis(
    payload: Any,
    *,
    cfg: SidecarConfig,
    service: RagService,
    progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    query = str(getattr(payload, "query", "") or "").strip()
    empty_tree = {"query": query, "depth": 0, "children": []}
    if not query:
        return {
            "answer": "",
            "reasoning": "",
            "context": "",
            "sources": [],
            "trace": [],
            "recursion_tree": empty_tree,
            "stats": {"iterations": 0, "sub_calls": 0},
            "model": "",
        }
    if not bool(getattr(cfg, "rlm_repl_enabled", True)):
        raise HTTPException(status_code=409, detail="RLM REPL is disabled")

    started = time.monotonic()
    timeout_sec = clamp_int(getattr(cfg, "rlm_repl_timeout_sec", 1200), 1200, 1, 7200)
    deadline = started + timeout_sec
    max_iterations = clamp_int(
        getattr(payload, "max_iterations", None), int(getattr(cfg, "rlm_repl_max_iterations", 12) or 12), 1, 100
    )
    max_depth = clamp_int(
        getattr(payload, "max_recursion_depth", None),
        int(getattr(cfg, "rlm_repl_max_recursion_depth", 3) or 3),
        0,
        8,
    )
    sub_call_budget = clamp_int(getattr(cfg, "rlm_repl_sub_call_budget", 60), 60, 1, 1000)
    top_k = clamp_int(getattr(payload, "top_k", None), int(getattr(cfg, "rlm_repl_top_k", 70) or 70), 1, 500)
    raw_threshold = getattr(payload, "score_threshold", None)
    score_threshold = (
        float(raw_threshold) if raw_threshold is not None else float(getattr(cfg, "score_threshold", 0.5) or 0.5)
    )
    prompt_max_chars = clamp_int(getattr(cfg, "rlm_repl_prompt_max_chars", 2000000), 2000000, 1000, 50000000)
    preview_chars = clamp_int(getattr(cfg, "rlm_repl_preview_chars", 2000), 2000, 100, 40000)
    root_max_tokens = clamp_int(getattr(cfg, "rlm_repl_root_max_tokens", 1536), 1536, 128, 8192)
    sub_max_tokens = clamp_int(getattr(cfg, "rlm_repl_sub_max_tokens", 1024), 1024, 128, 8192)
    iteration_timeout = clamp_int(getattr(cfg, "rlm_repl_iteration_timeout_sec", 60), 60, 1, 3600)
    trace_requested = getattr(payload, "trace", None)
    include_trace = bool(
        getattr(cfg, "rlm_repl_trace_visible", True) if trace_requested is None else trace_requested
    )
    mode = str(getattr(payload, "mode", "answer") or "answer").strip().lower()
    source = str(getattr(payload, "source", "") or getattr(cfg, "rlm_repl_source", "rag") or "rag").strip().lower()
    if source not in {"rag", "document", "index", "all"}:
        source = "rag"

    backend_pref = str(getattr(cfg, "rlm_repl_sandbox_backend", "auto") or "auto")
    docker_path = str(getattr(cfg, "rlm_repl_docker_path", "docker") or "docker")
    bwrap_path = str(getattr(cfg, "rlm_repl_bwrap_path", "bwrap") or "bwrap")
    try:
        backend = select_backend(backend_pref, docker_path=docker_path, bwrap_path=bwrap_path)
    except SandboxUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"RLM sandbox unavailable: {exc}") from exc

    trace: list[dict[str, Any]] = []
    reasoning_parts: list[str] = []
    sub_calls = 0
    sub_call_tree: list[dict[str, Any]] = []

    def add_event(stage: str, message: str, **extra: Any) -> None:
        event = {"stage": stage, "message": message, "ts": round(time.time(), 3)}
        event.update(extra)
        if include_trace:
            trace.append(dict(event))
        progress_event(progress, stage, message, **extra)

    def _check_alive() -> None:
        if cancel_check is not None and cancel_check():
            raise RlmReplCancelled("RLM REPL canceled")
        if time.monotonic() > deadline:
            raise TimeoutError("RLM REPL timed out")

    client = make_rlm_repl_client(
        cfg,
        request_timeout=float(timeout_sec),
        connect_timeout=float(getattr(cfg, "connect_timeout_sec", 10.0) or 10.0),
        stream_idle_timeout=float(getattr(cfg, "stream_idle_timeout_sec", 120.0) or 120.0),
    )
    model = _resolve_model(payload, cfg, client)
    if not model:
        raise HTTPException(status_code=409, detail="RLM REPL generation model is not configured")

    add_event("load", f"Загрузка корпуса (source={source})", done=False)
    prompt_text, sources, resolved_source = _load_prompt_corpus(
        payload,
        cfg,
        service,
        source=source,
        top_k=top_k,
        score_threshold=score_threshold,
        max_chars=prompt_max_chars,
    )
    add_event(
        "load",
        f"Корпус загружен: {len(prompt_text)} символов, источников {len(sources)}",
        chars=len(prompt_text),
        sources=len(sources),
        backend=backend,
        done=True,
    )

    def fulfil_sub_queries(requests: list[dict[str, Any]], *, parent_depth: int) -> dict[str, str]:
        nonlocal sub_calls
        cache: dict[str, str] = {}
        for request in requests:
            _check_alive()
            # NOTE: sub-queries are answered by a flat sub-model call
            # (_answer_sub_query) that does NOT itself re-enter the sandbox, so a
            # sub-model cannot issue its own llm_query. Request depth is therefore
            # always 1 and rlm_repl_max_recursion_depth acts as a boolean: 0 =
            # sub-queries disabled, >=1 = one level of sub-queries enabled. Values
            # >1 do not currently add further recursion levels.
            depth = int(request.get("depth") or (parent_depth + 1))
            if depth > max_depth:
                cache[str(request.get("key"))] = "нет данных (превышена глубина рекурсии)"
                continue
            if sub_calls >= sub_call_budget:
                cache[str(request.get("key"))] = "нет данных (исчерпан бюджет под-вызовов)"
                continue
            sub_calls += 1
            text = str(request.get("text") or "")
            question = str(request.get("question") or "")
            add_event(
                "sub_query",
                f"Под-вызов глубины {depth}: {trim_text(question, 80) or 'обзор фрагмента'}",
                depth=depth,
                chars=len(text),
                done=False,
            )
            answer = _answer_sub_query(
                client,
                model,
                text=text,
                question=question,
                max_tokens=sub_max_tokens,
                cancel_check=cancel_check,
            )
            cache[str(request.get("key"))] = answer
            sub_call_tree.append(
                {
                    "depth": depth,
                    "question": trim_text(question, 200),
                    "chars": len(text),
                    "answer_excerpt": trim_text(answer, 200),
                }
            )
            reasoning_parts.append(
                f"↳ суб-агент (глубина {depth}, фрагмент {len(text)} симв.) "
                f"вопрос: {trim_text(question, 300) or 'обзор фрагмента'}\n"
                f"  ответ: {trim_text(answer, 800)}"
            )
            add_event(
                "sub_query",
                f"Под-вызов глубины {depth} готов",
                depth=depth,
                question=trim_text(question, 300),
                answer=trim_text(answer, 800),
                done=True,
            )
        return cache

    dialog_context = compact_dialog_context(getattr(payload, "messages", []) or [], max_messages=4)
    preview = prompt_text[:preview_chars]
    tail = prompt_text[-min(len(prompt_text), preview_chars // 2):] if len(prompt_text) > preview_chars else ""
    # Inject the same domain synonyms/aliases that RAG and Deep use (query_synonyms
    # + built-in bundles) so the RLM model greps for the right terminology — a
    # naive keyword grep over the raw question otherwise misses, e.g., the
    # restriction wording a policy ("можно ли X?") question actually needs.
    term_hints = [
        variant
        for variant in retrieval_query_variants(query, getattr(cfg, "query_synonyms", None))
        if variant.strip().lower() != query.strip().lower()
    ]
    hints_block = ""
    if term_hints:
        joined = "\n".join(f"- {hint}" for hint in term_hints[:6])
        hints_block = (
            "\nДоменные подсказки по терминам (синонимы и связанные формулировки из "
            "настроек). Используй их как дополнительные ключевые слова при поиске по "
            "PROMPT, особенно термины запрета/ограничения:\n"
            f"{joined}\n"
        )
    user_intro = (
        f"Вопрос пользователя: {query}\n\n"
        f"{'Контекст диалога: ' + dialog_context + chr(10) + chr(10) if dialog_context else ''}"
        f"PROMPT содержит {len(prompt_text)} символов.\n"
        f"Начало PROMPT:\n\"\"\"\n{preview}\n\"\"\"\n"
        + (f"Конец PROMPT:\n\"\"\"\n{tail}\n\"\"\"\n" if tail else "")
        + hints_block
        + "\nПервым делом напиши код, который ищет в PROMPT ключевые слова из "
        "вопроса (и доменных подсказок выше, если они есть) и печатает найденные "
        "фрагменты."
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": ROOT_SYSTEM_PROMPT},
        {"role": "user", "content": user_intro},
    ]

    state: dict[str, Any] = {}
    final_answer: str | None = None
    iterations = 0
    last_stdout = ""
    last_error = ""

    for iteration in range(1, max_iterations + 1):
        _check_alive()
        iterations = iteration
        add_event("think", f"Итерация {iteration}/{max_iterations}: модель пишет код", iteration=iteration, done=False)
        reply = _chat(client, model, messages, max_tokens=root_max_tokens, cancel_check=cancel_check)
        messages.append({"role": "assistant", "content": reply})
        code = _extract_code(reply)
        if not code:
            messages.append(
                {
                    "role": "user",
                    "content": "Не найден блок ```python```. Выведи РОВНО один python-блок или присвой FINAL_ANSWER.",
                }
            )
            add_event("think", f"Итерация {iteration}: код не найден, повтор", iteration=iteration, done=True)
            continue

        reasoning_parts.append(f"### Итерация {iteration}\nКод основной модели:\n```python\n{code}\n```")
        add_event(
            "exec",
            f"Итерация {iteration}: запуск кода в песочнице ({backend})",
            iteration=iteration,
            code=code,
            done=False,
        )
        result = _run_iteration(
            code,
            prompt_text=prompt_text,
            state=state,
            backend=backend,
            cfg=cfg,
            max_depth=max_depth,
            iteration_timeout=iteration_timeout,
            docker_path=docker_path,
            bwrap_path=bwrap_path,
            fulfil=lambda reqs: fulfil_sub_queries(reqs, parent_depth=0),
        )
        state = result.state
        last_stdout = result.stdout
        last_error = result.error
        if result.stdout.strip():
            reasoning_parts.append(f"stdout:\n```\n{trim_text(result.stdout, 4000)}\n```")
        if result.error:
            reasoning_parts.append(f"ошибка:\n```\n{trim_text(result.error, 1500)}\n```")
        add_event(
            "exec",
            f"Итерация {iteration} завершена"
            + (f" с ошибкой: {trim_text(result.error, 160)}" if result.error else ""),
            iteration=iteration,
            sub_calls=len(result.requests),
            stdout=trim_text(result.stdout, 4000),
            error=trim_text(result.error, 1500),
            done=True,
        )

        if result.final_answer is not None:
            final_answer = result.final_answer
            reasoning_parts.append(f"→ FINAL_ANSWER получен на итерации {iteration}.")
            add_event("final", "Получен FINAL_ANSWER", done=True)
            break

        feedback = _build_feedback(result)
        messages.append({"role": "user", "content": feedback})

    if final_answer is None:
        reasoning_parts.append("Лимит итераций исчерпан — синтез ответа из собранного состояния.")
        add_event("final", "Лимит итераций исчерпан, синтез из текущего состояния", done=True)
        final_answer = _synthesize_fallback(
            client, model, query=query, stdout=last_stdout, state=state, error=last_error,
            max_tokens=root_max_tokens, cancel_check=cancel_check,
        )

    sources_block = _sources_details(sources)
    answer = final_answer if mode != "context" else ""
    if mode != "context" and answer and "<details>" not in answer and sources:
        answer = f"{answer.rstrip()}\n\n{sources_block}"

    stats = {
        "iterations": iterations,
        "sub_calls": sub_calls,
        "max_depth": max_depth,
        "max_iterations": max_iterations,
        "prompt_chars": len(prompt_text),
        "source": resolved_source,
        "backend": backend,
        "elapsed_sec": round(time.monotonic() - started, 3),
    }
    return {
        "answer": answer,
        "reasoning": "\n\n".join(reasoning_parts),
        "context": _context_summary(query, prompt_text, sources_block, stats),
        "sources": sources,
        "trace": trace,
        "recursion_tree": {
            "query": query,
            "depth": 0,
            "max_depth": max_depth,
            "children": sub_call_tree,
        },
        "stats": stats,
        "model": model,
    }


def _run_iteration(
    code: str,
    *,
    prompt_text: str,
    state: dict[str, Any],
    backend: str,
    cfg: SidecarConfig,
    max_depth: int,
    iteration_timeout: int,
    docker_path: str,
    bwrap_path: str,
    fulfil: Callable[[list[dict[str, Any]]], dict[str, str]],
) -> SandboxResult:
    image = str(getattr(cfg, "rlm_repl_sandbox_image", "python:3.12-slim") or "python:3.12-slim")
    mem_mb = int(getattr(cfg, "rlm_repl_sandbox_mem_mb", 512) or 512)
    cpus = float(getattr(cfg, "rlm_repl_sandbox_cpus", 1.0) or 1.0)
    pids = int(getattr(cfg, "rlm_repl_sandbox_pids", 128) or 128)

    def execute(llm_cache: dict[str, str]) -> SandboxResult:
        return run_sandboxed_code(
            code,
            prompt=prompt_text,
            state=state,
            llm_cache=llm_cache,
            max_depth=int(max_depth),
            backend=backend,
            image=image,
            docker_path=docker_path,
            bwrap_path=bwrap_path,
            mem_mb=mem_mb,
            cpus=cpus,
            pids=pids,
            timeout_sec=int(iteration_timeout),
        )

    probe = execute({})
    if not probe.requests:
        return probe
    cache: dict[str, str] = {}
    seen_keys: set[str] = set()
    result = probe
    for _ in range(4):
        new_requests = [req for req in result.requests if str(req.get("key")) not in seen_keys]
        if not new_requests:
            break
        for req in new_requests:
            seen_keys.add(str(req.get("key")))
        resolved = fulfil(new_requests)
        for key, value in resolved.items():
            cache.setdefault(key, value)
        for req in new_requests:
            cache.setdefault(str(req.get("key")), "нет данных")
        result = execute(cache)
    return result


def _build_feedback(result: SandboxResult) -> str:
    parts: list[str] = []
    if result.stdout.strip():
        parts.append(f"Вывод stdout:\n{trim_text(result.stdout, 6000)}")
    else:
        parts.append("stdout пуст.")
    if result.error:
        parts.append(f"Ошибка выполнения:\n{trim_text(result.error, 2000)}")
    if result.state:
        keys = ", ".join(sorted(result.state.keys())[:20])
        parts.append(f"Сохранённые переменные: {keys}")
    parts.append(
        "Продолжай: напиши следующий python-блок или присвой FINAL_ANSWER, если ответ готов."
    )
    return "\n\n".join(parts)


def _synthesize_fallback(
    client: Any,
    model: str,
    *,
    query: str,
    stdout: str,
    state: dict[str, Any],
    error: str,
    max_tokens: int,
    cancel_check: Callable[[], bool] | None,
) -> str:
    state_text = ", ".join(f"{key}={trim_text(str(value), 200)}" for key, value in list(state.items())[:20])
    prompt = (
        f"Вопрос: {query}\n\n"
        "RLM не присвоил FINAL_ANSWER за отведённые итерации. "
        "Сформулируй наилучший ответ по собранным данным ниже. Если данных недостаточно, "
        "честно скажи об этом.\n\n"
        f"Последний stdout:\n{trim_text(stdout, 6000)}\n\n"
        f"Переменные состояния: {state_text or 'нет'}\n"
        + (f"Последняя ошибка: {trim_text(error, 1000)}\n" if error else "")
    )
    return _chat(
        client,
        model,
        [
            {"role": "system", "content": "Ты собираешь финальный ответ RLM из собранных данных."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=max_tokens,
        cancel_check=cancel_check,
    )


def _sources_details(sources: list[dict[str, Any]]) -> str:
    if not sources:
        return ""
    lines = ["<details>", "<summary>Источники</summary>", ""]
    for source in sources:
        score = float(source.get("score") or 0.0)
        suffix = f", score={score:.3f}" if score else ""
        lines.append(f"{source.get('id')}. **{source.get('source')}** ({source.get('locator')}{suffix})")
    lines.append("</details>")
    return "\n".join(lines)


def _context_summary(query: str, prompt_text: str, sources_block: str, stats: dict[str, Any]) -> str:
    return (
        "RLM recursive REPL context.\n"
        f"Вопрос: {query}\n"
        f"Корпус: {len(prompt_text)} символов; итераций {stats.get('iterations')}, "
        f"под-вызовов {stats.get('sub_calls')}, backend {stats.get('backend')}.\n\n"
        f"{sources_block}"
    )


__all__ = [
    "RlmReplCancelled",
    "make_rlm_repl_client",
    "run_rlm_repl_analysis",
]
