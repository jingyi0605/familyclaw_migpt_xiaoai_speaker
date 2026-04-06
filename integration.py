from __future__ import annotations

from typing import Any

from app.modules.device_integration.schemas import IntegrationSyncPluginPayload

from .config import parse_runtime_config
from .device_discovery import PLATFORM_CODE, discover_speakers
from .xiaomi_auth import XiaomiAuthError
from .xiaomi_cloud import XiaomiServiceError


def sync(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    raw_payload = payload or {}
    plugin_id = str(raw_payload.get("plugin_id") or "migpt-xiaoai-speaker")
    try:
        request = IntegrationSyncPluginPayload.model_validate(raw_payload)
        plugin_id = request.plugin_id
        config = parse_runtime_config(request.runtime_config)
    except Exception as exc:
        return _error_result(
            plugin_id=plugin_id,
            reason=f"migpt_xiaoai_speaker payload 不合法: {exc}",
        )

    if request.sync_scope not in {"device_candidates", "device_sync"}:
        return {
            "schema_version": "integration-sync-result.v1",
            "plugin_id": request.plugin_id,
            "platform": PLATFORM_CODE,
            "device_candidates": [],
            "room_candidates": [],
            "devices": [],
            "rooms": [],
            "failures": [],
            "records": [
                {
                    "type": "noop",
                    "sync_scope": request.sync_scope,
                    "message": "migpt_xiaoai_speaker 当前只实现 speaker 设备发现和同步。",
                }
            ],
        }

    try:
        discovered_devices = discover_speakers(
            config=config,
            selected_external_ids=request.selected_external_ids,
        )
    except (XiaomiAuthError, XiaomiServiceError) as exc:
        return _error_result(plugin_id=request.plugin_id, reason=str(exc), error_code=exc.error_code)
    except Exception as exc:
        return _error_result(plugin_id=request.plugin_id, reason=str(exc))

    records = [
        {
            "type": "discovery_summary",
            "sync_scope": request.sync_scope,
            "device_count": len(discovered_devices),
            "selected_external_ids": list(request.selected_external_ids),
        }
    ]
    return {
        "schema_version": "integration-sync-result.v1",
        "plugin_id": request.plugin_id,
        "platform": PLATFORM_CODE,
        "device_candidates": [item.to_candidate_item() for item in discovered_devices]
        if request.sync_scope == "device_candidates"
        else [],
        "room_candidates": [],
        "devices": [item.to_sync_item() for item in discovered_devices] if request.sync_scope == "device_sync" else [],
        "rooms": [],
        "failures": [],
        "records": records,
    }


def _error_result(
    *,
    plugin_id: str,
    reason: str,
    error_code: str = "plugin_execution_failed",
) -> dict[str, Any]:
    return {
        "schema_version": "integration-sync-result.v1",
        "plugin_id": plugin_id,
        "platform": PLATFORM_CODE,
        "device_candidates": [],
        "room_candidates": [],
        "devices": [],
        "rooms": [],
        "failures": [{"external_ref": error_code, "reason": reason}],
        "records": [],
    }
