from __future__ import annotations

import pytest

from openwebui_zi_rlm import runtime
from openwebui_zi_rlm.services.health import clear_health_cache


@pytest.fixture(autouse=True)
def isolate_runtime_state():
    runtime.set_get_config_provider(None)
    clear_health_cache()
    yield
    clear_health_cache()
    runtime.set_get_config_provider(None)
