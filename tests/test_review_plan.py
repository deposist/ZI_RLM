from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from openwebui_zi_rlm import runtime
from openwebui_zi_rlm.app import create_app
from openwebui_zi_rlm.config import SidecarConfig, load_config, save_config
from openwebui_zi_rlm.indexing.registry import JobStatus, sanitize_id
from openwebui_zi_rlm.indexing.service import JobQueueFull, RagService
from openwebui_zi_rlm.services import health as health_service


@pytest.fixture
def configured_app(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    monkeypatch.setenv("ZI_RLM_CONFIG", str(config_path))
    cfg = SidecarConfig(storage_dir=str(tmp_path), api_key="secret", require_api_key_localhost=True)
    save_config(cfg, config_path)
    service = RagService(cfg)
    app = create_app(config=cfg, service=service)
    with TestClient(app) as client:
        yield client, cfg, service, config_path


def auth() -> dict[str, str]:
    return {"X-API-Key": "secret"}


def test_parallel_first_runtime_initialization_creates_one_valid_config(tmp_path, monkeypatch):
    monkeypatch.setenv("ZI_RLM_STORAGE_DIR", str(tmp_path))
    runtime._APP_REF.clear()
    runtime._FALLBACK_STATE.__dict__.clear()
    calls = 0
    calls_lock = threading.Lock()
    original = runtime.load_config

    def counted_load():
        nonlocal calls
        with calls_lock:
            calls += 1
        return original()

    monkeypatch.setattr(runtime, "load_config", counted_load)
    with ThreadPoolExecutor(max_workers=12) as executor:
        states = list(executor.map(lambda _: runtime._runtime_state(), range(36)))
    try:
        assert calls == 1
        assert len({id(state.zi_rlm_service) for state in states}) == 1
        assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["storage_dir"]
        assert not list(tmp_path.glob("*.tmp"))
    finally:
        states[0].zi_rlm_service.close()
        runtime._FALLBACK_STATE.__dict__.clear()


def test_health_contracts_do_not_leak_paths(configured_app, monkeypatch):
    client, cfg, _, _ = configured_app
    monkeypatch.setattr(health_service, "_ollama_health", lambda _: {"status": "error", "error": str(cfg.storage_path)})
    health_service.clear_health_cache()
    started = time.perf_counter()
    live = client.get("/health/live")
    assert live.status_code == 200
    assert time.perf_counter() - started < 0.5
    assert client.get("/health/ready").status_code == 200
    public = client.get("/health")
    assert str(cfg.storage_path) not in public.text
    full = client.get("/health/full", headers=auth())
    assert full.status_code == 503
    assert full.json()["checks"]["ollama"]["status"] == "error"


def test_api_key_header_bearer_and_invalid(configured_app):
    client, _, _, _ = configured_app
    assert client.get("/config").status_code == 401
    assert client.get("/config", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/config", headers=auth()).status_code == 200
    assert client.get("/config", headers={"Authorization": "Bearer secret"}).status_code == 200


def test_index_lifecycle_and_config_reference_cleanup(configured_app):
    client, cfg, service, config_path = configured_app
    created = client.post("/indexes", headers=auth(), json={"name": "Unsafe name / quoted"})
    assert created.status_code == 200
    index_id = created.json()["id"]
    assert index_id == sanitize_id(index_id)
    duplicate = client.post("/indexes", headers=auth(), json={"name": "Unsafe name / quoted"})
    assert duplicate.status_code in {200, 409}
    cfg.default_index_ids = [index_id]
    cfg.compliance_index_ids = [index_id]
    save_config(cfg, config_path)
    deleted = client.delete(f"/indexes/{index_id}", headers=auth())
    assert deleted.status_code == 200
    persisted = load_config(config_path)
    assert index_id not in persisted.default_index_ids
    assert index_id not in persisted.compliance_index_ids
    assert client.delete(f"/indexes/{index_id}", headers=auth()).status_code == 404
    assert service.registry.get_index(index_id) is None


def test_upload_limits_empty_upload_and_bulk_limit(configured_app):
    client, cfg, service, _ = configured_app
    index = service.create_index({"name": "docs"})
    cfg.max_upload_mb = 1
    too_large = client.post(
        f"/indexes/{index['id']}/documents/upload",
        headers=auth(),
        files={"file": ("large.txt", b"x" * (1024 * 1024 + 1), "text/plain")},
    )
    assert too_large.status_code == 413
    empty = client.post(f"/indexes/{index['id']}/documents/upload-batch", headers=auth(), files=[])
    assert empty.status_code in {400, 422}
    bulk = client.post(
        f"/indexes/{index['id']}/documents/reindex",
        headers=auth(),
        json={"document_ids": [str(i) for i in range(501)], "force": False},
    )
    assert bulk.status_code == 413


def test_bounded_dispatcher_rejects_overflow_and_recovers(tmp_path):
    cfg = SidecarConfig(storage_dir=str(tmp_path), indexing_max_workers=1, indexing_max_queue_size=0)
    service = RagService(cfg)
    gate = threading.Event()
    index = service.create_index({"name": "queue"})
    first = service.registry.create_job("test", index_id=index["id"])
    second = service.registry.create_job("test", index_id=index["id"])

    def block(*, job_id):
        gate.wait(2)
        return {"job_id": job_id}

    try:
        service.submit_job(first["id"], block)
        with pytest.raises(JobQueueFull):
            service.submit_job(second["id"], block)
        assert service.registry.get_job(second["id"])["status"] == JobStatus.FAILED.value
        gate.set()
        deadline = time.time() + 3
        while service.registry.get_job(first["id"])["status"] not in {"completed", "failed"} and time.time() < deadline:
            time.sleep(0.02)
        assert service.registry.get_job(first["id"])["status"] == JobStatus.COMPLETED.value
    finally:
        gate.set()
        service.close()


def test_translation_catalogs_have_identical_keys():
    web = Path(__file__).parents[1] / "openwebui_zi_rlm" / "web"
    ru = json.loads((web / "messages.ru.json").read_text(encoding="utf-8"))
    en = json.loads((web / "messages.en.json").read_text(encoding="utf-8"))
    assert set(ru) == set(en)
