# ZI_RLM 1.0.2

This patch fixes the Compliance section of the sidecar admin UI. In 1.0.1, the JavaScript loaded and saved `compliance_allow_user_index_override` through a checkbox named `complianceAllowUserIndexInput`, but the matching HTML control was missing. Opening Settings could therefore stop with a null `.checked` error.

## Fix

The Compliance tab once again includes the user-index override checkbox. Its ID matches the existing JavaScript binding, so the current value loads correctly and changes are included when the configuration is saved.

The bug was in the bundled ZI_RLM admin page, not in Open WebUI or a specific operating system. Any 1.0.1 installation using that page could encounter it.

## Compatibility

No migration, configuration change, or index rebuild is required. Replace the 1.0.1 files and restart the sidecar. Existing indexes and configuration files remain compatible.

## Verification

```text
python -m compileall -q openwebui_zi_rlm openwebui_functions tools tests/test_review_plan.py tests/conftest.py
node --check openwebui_zi_rlm/web/app.js
python -m ruff check openwebui_zi_rlm openwebui_functions tools tests/test_review_plan.py tests/conftest.py
python -m mypy openwebui_zi_rlm openwebui_functions
python -m pytest -q tests/test_review_plan.py
automated DOM contract check: 154 registered elements, 0 missing IDs
python tools/build_bundle.py --output dist/openwebui_zi_rlm_bundle.zip
```
