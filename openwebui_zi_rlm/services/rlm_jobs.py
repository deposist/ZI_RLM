"""RLM job helpers (queueing, snapshots, SSE streaming)."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import anyio
from fastapi import Request

from ..config import SidecarConfig
from ..indexing.service import RagService
from ..ollama_client import OllamaCancelled
from ..runtime import rlm_jobs, rlm_jobs_lock
from . import rlm as _rlm_service
from .jobs import sse_event
from .rlm import RlmCancelled


RLM_JOB_TTL_SEC = 3600
RLM_TERMINAL_STATUSES = {"completed", "failed", "canceled"}
RLM_JOB_GONE_DETAIL = "Sidecar restarted, RLM job is gone. Retry from filter."


def cleanup_rlm_jobs() -> None:
    cutoff = time.time() - RLM_JOB_TTL_SEC
    jobs = rlm_jobs()
    with rlm_jobs_lock():
        stale = [
            job_id
            for job_id, job in jobs.items()
            if float(job.get("updated_at") or 0.0) < cutoff
            and str(job.get("status") or "") in RLM_TERMINAL_STATUSES
        ]
        for job_id in stale:
            jobs.pop(job_id, None)


def rlm_job_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job.get("id"),
        "status": job.get("status"),
        "message": job.get("message") or "",
        "events": list(job.get("events") or []),
        "result": job.get("result"),
        "error": job.get("error") or "",
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "finished_at": job.get("finished_at"),
    }


async def rlm_job_event_stream(
    job_id: str, request: Request | None = None, *, poll_sec: float = 0.5
) -> AsyncIterator[str]:
    last_event_count = -1
    last_status = ""
    while True:
        if request is not None and await request.is_disconnected():
            return
        with rlm_jobs_lock():
            job = rlm_jobs().get(job_id)
            if not job:
                yield sse_event("error", {"id": job_id, "error": RLM_JOB_GONE_DETAIL})
                return
            snapshot = rlm_job_snapshot(job)

        events = snapshot.get("events") or []
        status = str(snapshot.get("status") or "")
        event_count = len(events)
        changed = event_count != last_event_count or status != last_status
        if changed:
            yield sse_event("rlm", snapshot)
            last_event_count = event_count
            last_status = status
        if status in RLM_TERMINAL_STATUSES:
            yield sse_event("done", snapshot)
            return
        await anyio.sleep(max(0.05, float(poll_sec)))


def rlm_cancel_requested(job_id: str) -> bool:
    with rlm_jobs_lock():
        job = rlm_jobs().get(job_id)
        if not job:
            return True
        cancel_event = job.get("cancel_event")
        return bool(
            str(job.get("status") or "") in {"cancel_requested", "canceled"}
            or (cancel_event is not None and hasattr(cancel_event, "is_set") and cancel_event.is_set())
        )


def append_rlm_event(job_id: str, event: dict[str, Any]) -> None:
    with rlm_jobs_lock():
        job = rlm_jobs().get(job_id)
        if not job:
            return
        events = list(job.get("events") or [])
        events.append(dict(event))
        if len(events) > 300:
            events = events[-300:]
        job["events"] = events
        job["message"] = str(event.get("message") or job.get("message") or "")
        job["updated_at"] = time.time()


def run_rlm_job(
    job_id: str,
    payload: Any,
    cfg: SidecarConfig,
    service: RagService,
) -> None:
    with rlm_jobs_lock():
        job = rlm_jobs().get(job_id)
        if job:
            cancel_event = job.get("cancel_event")
            if str(job.get("status") or "") == "cancel_requested" or (
                cancel_event is not None and hasattr(cancel_event, "is_set") and cancel_event.is_set()
            ):
                job["status"] = "canceled"
                job["message"] = "RLM анализ остановлен"
                job["error"] = "RLM analysis canceled"
                job["updated_at"] = time.time()
                job["finished_at"] = time.time()
                return
            job["status"] = "running"
            job["message"] = "RLM анализ запущен"
            job["updated_at"] = time.time()
    try:
        result = _rlm_service.run_rlm_analysis(
            payload,
            cfg=cfg,
            service=service,
            progress=lambda event: append_rlm_event(job_id, event),
            cancel_check=lambda: rlm_cancel_requested(job_id),
        )
    except (RlmCancelled, OllamaCancelled) as exc:
        append_rlm_event(
            job_id,
            {
                "stage": "canceled",
                "message": "RLM анализ остановлен пользователем",
                "done": True,
            },
        )
        with rlm_jobs_lock():
            job = rlm_jobs().get(job_id)
            if job:
                job["status"] = "canceled"
                job["message"] = "RLM анализ остановлен"
                job["error"] = str(exc)
                job["updated_at"] = time.time()
                job["finished_at"] = time.time()
        return
    except Exception as exc:
        with rlm_jobs_lock():
            job = rlm_jobs().get(job_id)
            if job:
                job["status"] = "failed"
                job["message"] = "RLM анализ завершился ошибкой"
                job["error"] = str(exc)
                job["updated_at"] = time.time()
                job["finished_at"] = time.time()
        return

    with rlm_jobs_lock():
        job = rlm_jobs().get(job_id)
        if job:
            # Honor a complete result even if a cancel/timeout landed in the small
            # window after completion — discarding a finished answer just forces a
            # needless retry. A cancel that interrupts the work is raised as a
            # cancellation and handled above (the early return), not here.
            job["status"] = "completed"
            job["message"] = "RLM анализ готов"
            job["result"] = result
            job["updated_at"] = time.time()
            job["finished_at"] = time.time()


__all__ = [
    "RLM_JOB_TTL_SEC",
    "RLM_TERMINAL_STATUSES",
    "RLM_JOB_GONE_DETAIL",
    "append_rlm_event",
    "cleanup_rlm_jobs",
    "rlm_cancel_requested",
    "rlm_job_event_stream",
    "rlm_job_snapshot",
    "run_rlm_job",
]
