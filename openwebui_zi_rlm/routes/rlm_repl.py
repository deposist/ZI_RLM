"""Recursive Language Model (REPL) routes."""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..config import SidecarConfig
from ..indexing.service import RagService
from ..ollama_client import OllamaCancelled, OllamaError
from ..runtime import (
    get_config,
    get_service,
    require_api_key,
    rlm_repl_jobs,
    rlm_repl_jobs_lock,
)
from ..schemas import RlmReplRequest
from ..services.rlm_repl import RlmReplCancelled
from ..services.rlm_repl_sandbox import SandboxUnavailable
from ..services.rlm_repl_jobs import (
    RLM_REPL_JOB_GONE_DETAIL,
    cleanup_rlm_repl_jobs,
    rlm_repl_job_event_stream,
    rlm_repl_job_snapshot,
    run_rlm_repl_job,
)

router = APIRouter()


@router.post("/rlm/repl")
def rlm_repl_analyze(
    payload: RlmReplRequest,
    _: None = Depends(require_api_key),
    service: RagService = Depends(get_service),
    cfg: SidecarConfig = Depends(get_config),
) -> dict[str, Any]:
    from .. import server as _server

    try:
        return _server.run_rlm_repl_analysis(payload, cfg=cfg, service=service)
    except HTTPException:
        raise
    except (RlmReplCancelled, OllamaCancelled) as exc:
        raise HTTPException(status_code=499, detail="RLM REPL analysis canceled") from exc
    except SandboxUnavailable as exc:
        # The sandbox backend can be lost mid-run (Docker daemon / bwrap becomes
        # unreachable after the initial probe) — surface it as 503, mirroring the
        # startup probe, instead of a generic 500.
        raise HTTPException(status_code=503, detail=f"RLM sandbox unavailable: {exc}") from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc) or "RLM REPL analysis timed out") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OllamaError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/rlm/repl/jobs")
def start_rlm_repl_job(
    payload: RlmReplRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_api_key),
    service: RagService = Depends(get_service),
    cfg: SidecarConfig = Depends(get_config),
) -> dict[str, Any]:
    cleanup_rlm_repl_jobs()
    job_id = uuid.uuid4().hex
    now = time.time()
    job: dict[str, Any] = {
        "id": job_id,
        "status": "queued",
        "message": "RLM REPL анализ поставлен в очередь",
        "events": [],
        "result": None,
        "error": "",
        "cancel_event": threading.Event(),
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
    }
    with rlm_repl_jobs_lock():
        rlm_repl_jobs()[job_id] = job
    background_tasks.add_task(run_rlm_repl_job, job_id, payload, cfg, service)
    return rlm_repl_job_snapshot(job)


@router.get("/rlm/repl/jobs/{job_id}")
def read_rlm_repl_job(
    job_id: str,
    _: None = Depends(require_api_key),
) -> dict[str, Any]:
    cleanup_rlm_repl_jobs()
    with rlm_repl_jobs_lock():
        job = rlm_repl_jobs().get(job_id)
        if not job:
            raise HTTPException(status_code=410, detail=RLM_REPL_JOB_GONE_DETAIL)
        return rlm_repl_job_snapshot(job)


@router.get("/rlm/repl/jobs/{job_id}/events")
def stream_rlm_repl_job_events(
    job_id: str,
    request: Request,
    _: None = Depends(require_api_key),
) -> StreamingResponse:
    cleanup_rlm_repl_jobs()
    with rlm_repl_jobs_lock():
        status_code = 410 if job_id not in rlm_repl_jobs() else 200
    return StreamingResponse(
        rlm_repl_job_event_stream(job_id, request),
        status_code=status_code,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/rlm/repl/jobs/{job_id}/cancel")
def cancel_rlm_repl_job(
    job_id: str,
    _: None = Depends(require_api_key),
) -> dict[str, Any]:
    with rlm_repl_jobs_lock():
        job = rlm_repl_jobs().get(job_id)
        if not job:
            raise HTTPException(status_code=410, detail=RLM_REPL_JOB_GONE_DETAIL)
        cancel_event = job.get("cancel_event")
        if cancel_event is not None and hasattr(cancel_event, "set"):
            cancel_event.set()
        if str(job.get("status") or "") in {"queued", "running"}:
            job["status"] = "cancel_requested"
            job["message"] = "Cancel requested"
            job["updated_at"] = time.time()
        return rlm_repl_job_snapshot(job)


__all__ = ["router"]
