from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.modules.device_control.schemas import DeviceControlPluginPayload

from .config import parse_runtime_config
from .model_profiles import XiaoAiSpeakerProfile, resolve_profile
from .xiaomi_cloud import XiaomiCloudServiceFactory, XiaomiMinaDevice, XiaomiServiceError


PLATFORM_CODE = "migpt_xiaoai"
SUPPORTED_ACTIONS = frozenset({"play_pause", "turn_on", "turn_off", "set_volume"})


@dataclass(slots=True)
class BoundSpeakerDevice:
    external_device_id: str
    miot_did: str | None
    mina_device_id: str
    name: str
    hardware: str | None
    serial_number: str | None
    device_sn_profile: str | None
    model: str | None
    profile: XiaoAiSpeakerProfile

    def to_mina_device(self) -> XiaomiMinaDevice:
        return XiaomiMinaDevice.model_validate(
            {
                "deviceID": self.mina_device_id,
                "miotDID": self.miot_did,
                "name": self.name,
                "alias": self.name,
                "hardware": self.hardware,
                "serialNumber": self.serial_number,
                "deviceSNProfile": self.device_sn_profile,
            }
        )


def execute_speaker_action(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    raw_payload = payload or {}
    try:
        request = DeviceControlPluginPayload.model_validate(raw_payload)
        config = parse_runtime_config(request.runtime_config)
        bound_device = _resolve_bound_device(request)
    except Exception as exc:
        plugin_id = str(raw_payload.get("plugin_id") or "migpt-xiaoai-speaker")
        action = str(raw_payload.get("action") or "play_pause")
        return _error_result(
            plugin_id=plugin_id,
            action=action,
            error_code="plugin_payload_invalid",
            error_message=f"插件控制 payload 不合法: {exc}",
        )

    if request.action not in SUPPORTED_ACTIONS:
        return _error_result(
            plugin_id=request.plugin_id,
            action=request.action,
            error_code="action_not_supported",
            error_message=f"migpt_xiaoai_speaker 暂不支持动作: {request.action}",
        )

    try:
        factory = XiaomiCloudServiceFactory(config)
        mina_client = factory.create_mina_client()
        miot_client = factory.create_miot_client()
        mina_device = bound_device.to_mina_device()

        external_request = {
            "external_device_id": bound_device.external_device_id,
            "miot_did": bound_device.miot_did,
            "mina_device_id": bound_device.mina_device_id,
            "profile_code": bound_device.profile.profile_code,
        }
        external_response: dict[str, Any]
        normalized_state_patch: dict[str, Any] | None = None

        if request.action == "play_pause":
            accepted = mina_client.play_or_pause(mina_device)
            external_request["command"] = "MiNA.player_play_operation.toggle"
            external_response = {"accepted": accepted}
        elif request.action == "turn_off":
            accepted = mina_client.stop(mina_device)
            external_request["command"] = "MiNA.player_play_operation.stop"
            external_response = {"accepted": accepted}
            normalized_state_patch = {"status": "inactive"}
        elif request.action == "set_volume":
            volume_pct = int(request.params.get("volume_pct", 0))
            accepted = mina_client.set_volume(mina_device, volume=volume_pct)
            external_request["command"] = "MiNA.player_set_volume"
            external_request["volume_pct"] = volume_pct
            external_response = {"accepted": accepted, "volume_pct": volume_pct}
            normalized_state_patch = {"volume_pct": volume_pct}
        else:
            if not bound_device.miot_did:
                return _error_result(
                    plugin_id=request.plugin_id,
                    action=request.action,
                    error_code="speaker_device_invalid",
                    error_message="当前绑定缺少 miot_did，无法执行唤醒动作",
                )
            if bound_device.profile.wake_up_command is None:
                return _error_result(
                    plugin_id=request.plugin_id,
                    action=request.action,
                    error_code="speaker_action_not_supported",
                    error_message="当前机型 profile 未声明 wake_up_command",
                )
            external_response = miot_client.do_action(
                did=bound_device.miot_did,
                siid=bound_device.profile.wake_up_command[0],
                aiid=bound_device.profile.wake_up_command[1],
                args=[],
            )
            if external_response.get("code") not in {0, None}:
                return _error_result(
                    plugin_id=request.plugin_id,
                    action=request.action,
                    error_code="speaker_action_failed",
                    error_message=f"MIoT 唤醒动作执行失败: {external_response}",
                )
            external_request["command"] = "MIoT.action.wake_up"
            external_request["siid"] = bound_device.profile.wake_up_command[0]
            external_request["aiid"] = bound_device.profile.wake_up_command[1]

        return {
            "schema_version": "device-control-result.v1",
            "success": True,
            "platform": PLATFORM_CODE,
            "plugin_id": request.plugin_id,
            "executed_action": request.action,
            "external_request": external_request,
            "external_response": external_response,
            "normalized_state_patch": normalized_state_patch,
        }
    except XiaomiServiceError as exc:
        return _error_result(
            plugin_id=request.plugin_id,
            action=request.action,
            error_code=exc.error_code,
            error_message=str(exc),
        )
    except Exception as exc:
        return _error_result(
            plugin_id=request.plugin_id,
            action=request.action,
            error_code="plugin_internal_error",
            error_message=str(exc),
        )


def _resolve_bound_device(request: DeviceControlPluginPayload) -> BoundSpeakerDevice:
    capabilities = request.binding.capabilities or {}
    profile = resolve_profile(
        capabilities.get("miot_model") or capabilities.get("model"),
        overrides=request.runtime_config.get("profile_overrides") if isinstance(request.runtime_config, dict) else None,
    )
    mina_device_id = str(capabilities.get("mina_device_id") or request.binding.external_entity_id or "").strip()
    if not mina_device_id:
        raise ValueError("binding.capabilities.mina_device_id 不能为空")
    return BoundSpeakerDevice(
        external_device_id=str(request.binding.external_device_id or request.binding.external_entity_id or "").strip(),
        miot_did=str(capabilities.get("miot_did") or "").strip() or None,
        mina_device_id=mina_device_id,
        name=request.device_snapshot.name,
        hardware=str(capabilities.get("hardware") or "").strip() or None,
        serial_number=str(capabilities.get("serial_number") or "").strip() or None,
        device_sn_profile=str(capabilities.get("device_sn_profile") or "").strip() or None,
        model=str(capabilities.get("miot_model") or capabilities.get("model") or "").strip() or None,
        profile=profile,
    )


def _error_result(*, plugin_id: str, action: str, error_code: str, error_message: str) -> dict[str, Any]:
    return {
        "schema_version": "device-control-result.v1",
        "success": False,
        "platform": PLATFORM_CODE,
        "plugin_id": plugin_id,
        "executed_action": action,
        "error_code": error_code,
        "error_message": error_message,
    }
