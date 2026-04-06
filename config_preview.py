from __future__ import annotations

from typing import Any

from .config import MiGPTDeviceSelector, MiGPTXiaoAiSpeakerConfig, parse_runtime_config
from .device_discovery import discover_speakers
from .xiaomi_auth import XiaomiAuthError, XiaomiRiskControlError
from .xiaomi_cloud import XiaomiCloudServiceFactory, XiaomiServiceError


LOGIN_AND_LOAD_DEVICES_ACTION = "login_and_load_devices"
PASS_TOKEN_FIELD = "pass_token_secret_ref"
PASSWORD_FIELD = "password_secret_ref"


def preview_setup(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    raw_payload = payload or {}
    operation = str(raw_payload.get("operation") or "preview").strip().lower()
    action_key = str(raw_payload.get("action_key") or "").strip()
    try:
        config = parse_runtime_config(raw_payload.get("runtime_config"))
    except Exception as exc:
        return {
            "field_errors": {"xiaomi_user_id": f"配置解析失败: {exc}"},
            "runtime_state": {
                "auth_status": "failed",
                "message": "当前配置还不完整，无法执行小米账号登录。",
                "device_candidates": [],
            },
        }

    if operation == "validate":
        return _validate_runtime_config(config)
    if action_key and action_key != LOGIN_AND_LOAD_DEVICES_ACTION:
        return {
            "runtime_state": {
                "auth_status": "idle",
                "message": f"未识别的预检动作: {action_key}",
                "device_candidates": [],
            }
        }
    if action_key != LOGIN_AND_LOAD_DEVICES_ACTION:
        return {
            "runtime_state": {
                "auth_status": "idle",
                "message": "请先执行“登录并加载设备”。",
                "device_candidates": [],
            }
        }
    return _login_and_load_devices(config)


def _validate_runtime_config(config: MiGPTXiaoAiSpeakerConfig) -> dict[str, Any]:
    field_errors: dict[str, str] = {}
    selector = config.device_selector
    external_device_id = (selector.external_device_id or "").strip()
    if not _has_device_selector(selector):
        field_errors["device_selector"] = "请先通过“登录并加载设备”选择当前实例要绑定的小爱设备。"

    try:
        factory = XiaomiCloudServiceFactory(config)
        factory.authenticator.get_account(service="mina")
        factory.authenticator.get_account(service="miot")

        runtime_state: dict[str, Any] = {
            "auth_status": "authenticated",
            "message": "小米账号验证通过。",
        }
        if field_errors:
            runtime_state["message"] = "账号可用，但还没有选择当前实例要绑定的小爱设备。"
            runtime_state["device_candidates"] = []
            return {
                "field_errors": field_errors,
                "runtime_state": runtime_state,
            }

        selected_devices = discover_speakers(
            config=config,
            selected_external_ids=[external_device_id] if external_device_id else None,
        )
        if not selected_devices:
            return {
                "field_errors": {
                    "device_selector": "当前选择的小爱设备已经不可用，请重新执行“登录并加载设备”。",
                },
                "runtime_state": {
                    "auth_status": "authenticated",
                    "message": "账号可用，但当前选择的设备已经不在这个账号下可用。",
                    "device_candidates": [],
                },
            }

        selected_device = _build_device_candidate(selected_devices[0])
        return {
            "runtime_state": {
                "auth_status": "authenticated",
                "message": "小米账号和目标设备验证通过。",
                "selected_device": selected_device,
                "device_candidates": [selected_device],
            }
        }
    except XiaomiRiskControlError as exc:
        return _build_verification_required_result(exc=exc)
    except (XiaomiAuthError, XiaomiServiceError) as exc:
        return _build_failed_result(
            message=str(exc),
            field_errors=_build_auth_field_errors(config, str(exc)),
        )


def _login_and_load_devices(config: MiGPTXiaoAiSpeakerConfig) -> dict[str, Any]:
    try:
        return _finish_login_and_load_devices(config)
    except XiaomiRiskControlError as exc:
        return _build_verification_required_result(exc=exc)
    except (XiaomiAuthError, XiaomiServiceError) as exc:
        return _build_failed_result(
            message=str(exc),
            field_errors=_build_auth_field_errors(config, str(exc)),
        )


def _finish_login_and_load_devices(config: MiGPTXiaoAiSpeakerConfig) -> dict[str, Any]:
    factory = XiaomiCloudServiceFactory(config)
    factory.authenticator.get_account(service="mina")
    factory.authenticator.get_account(service="miot")
    devices = discover_speakers(config=_build_device_listing_config(config))
    return {
        "runtime_state": {
            "auth_status": "authenticated",
            "message": f"登录成功，已发现 {len(devices)} 台可接入设备。",
            "device_candidates": [_build_device_candidate(item) for item in devices],
        }
    }


def _build_verification_required_result(*, exc: XiaomiRiskControlError) -> dict[str, Any]:
    return {
        "field_errors": {
            PASS_TOKEN_FIELD: "请先在浏览器完成小米二次验证，然后把浏览器 Cookie 里的最新 passToken 粘贴到这里，再重新点击“登录并加载设备”。",
        },
        "runtime_state": {
            "auth_status": "verification_required",
            "message": (
                "当前登录链路触发了小米二次验证。请先打开下面的验证链接在浏览器里完成验证，"
                "然后回到浏览器 Cookie 里重新复制最新的 passToken，再粘贴回“浏览器 passToken”字段后重试。"
            ),
            "verification_url": exc.verification_url,
            "device_candidates": [],
        },
    }


def _build_failed_result(
    *,
    message: str,
    field_key: str | None = PASSWORD_FIELD,
    field_errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    normalized_field_errors = field_errors or {}
    if not normalized_field_errors and field_key:
        normalized_field_errors = {field_key: message}
    return {
        "field_errors": normalized_field_errors,
        "runtime_state": {
            "auth_status": "failed",
            "message": message,
            "device_candidates": [],
        },
    }


def _build_auth_field_errors(config: MiGPTXiaoAiSpeakerConfig, message: str) -> dict[str, str]:
    field_keys = _resolve_auth_error_field_keys(config)
    return {field_key: message for field_key in field_keys}


def _resolve_auth_error_field_keys(config: MiGPTXiaoAiSpeakerConfig) -> list[str]:
    has_pass_token = bool(config.normalized_pass_token)
    has_password = bool(config.password)
    if has_pass_token and not has_password:
        return [PASS_TOKEN_FIELD]
    if has_password and not has_pass_token:
        return [PASSWORD_FIELD]
    if not has_pass_token and not has_password:
        return [PASS_TOKEN_FIELD, PASSWORD_FIELD]
    return [PASS_TOKEN_FIELD, PASSWORD_FIELD]


def _build_device_listing_config(config: MiGPTXiaoAiSpeakerConfig) -> MiGPTXiaoAiSpeakerConfig:
    return config.model_copy(update={"device_selector": MiGPTDeviceSelector()})


def _has_device_selector(selector: MiGPTDeviceSelector) -> bool:
    return any(
        (
            selector.external_device_id,
            selector.miot_did,
            selector.mina_device_id,
            selector.name,
            selector.hardware,
        )
    )


def _build_device_candidate(device: Any) -> dict[str, Any]:
    capabilities = device.capabilities if isinstance(device.capabilities, dict) else {}
    return {
        "external_device_id": device.external_device_id,
        "primary_entity_id": device.primary_entity_id,
        "name": device.name,
        "room_name": device.room_name,
        "entity_count": device.entity_count,
        "already_synced": False,
        "status": device.status,
        "miot_model": capabilities.get("miot_model"),
        "hardware": capabilities.get("hardware"),
        "miot_did": capabilities.get("miot_did"),
        "mina_device_id": capabilities.get("mina_device_id"),
    }
