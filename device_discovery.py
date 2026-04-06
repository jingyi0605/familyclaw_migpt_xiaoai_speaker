from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .config import MiGPTXiaoAiSpeakerConfig
from .model_profiles import resolve_profile
from .xiaomi_cloud import XiaomiCloudServiceFactory, XiaomiMinaDevice, XiaomiMiotDevice


PLATFORM_CODE = "migpt_xiaoai"


@dataclass(slots=True)
class DiscoveredSpeakerDevice:
    external_device_id: str
    primary_entity_id: str
    name: str
    room_name: str | None
    device_type: str
    entity_count: int
    controllable: bool
    status: str
    capabilities: dict[str, Any]

    def to_candidate_item(self) -> dict[str, Any]:
        return {
            "external_device_id": self.external_device_id,
            "primary_entity_id": self.primary_entity_id,
            "name": self.name,
            "room_name": self.room_name,
            "device_type": self.device_type,
            "entity_count": self.entity_count,
        }

    def to_sync_item(self) -> dict[str, Any]:
        return {
            **self.to_candidate_item(),
            "controllable": self.controllable,
            "status": self.status,
            "capabilities": self.capabilities,
        }


def discover_speakers(
    *,
    config: MiGPTXiaoAiSpeakerConfig,
    selected_external_ids: Iterable[str] | None = None,
) -> list[DiscoveredSpeakerDevice]:
    factory = XiaomiCloudServiceFactory(config)
    mina_client = factory.create_mina_client()
    miot_client = factory.create_miot_client()

    mina_devices = mina_client.get_devices()
    miot_devices = miot_client.get_devices()
    miot_by_did = {device.did: device for device in miot_devices if device.did}
    selected_id_set = {
        item.strip()
        for item in (selected_external_ids or [])
        if isinstance(item, str) and item.strip()
    }

    discovered: list[DiscoveredSpeakerDevice] = []
    seen_external_ids: set[str] = set()
    for mina_device in mina_devices:
        external_device_id = (mina_device.miot_did or mina_device.device_id or "").strip()
        if not external_device_id or external_device_id in seen_external_ids:
            continue
        if selected_id_set and external_device_id not in selected_id_set:
            continue
        miot_device = miot_by_did.get((mina_device.miot_did or "").strip())
        if not _matches_selector(config=config, mina_device=mina_device, miot_device=miot_device, external_device_id=external_device_id):
            continue

        model = (miot_device.model if miot_device else None) or (mina_device.hardware or None)
        profile = resolve_profile(model, overrides=config.profile_overrides)
        room_name = _pick_room_name(miot_device)
        capabilities = {
            "vendor_code": "xiaomi",
            "platform_code": PLATFORM_CODE,
            "model": model,
            "hardware": mina_device.hardware,
            "presence": mina_device.presence,
            "serial_number": mina_device.serial_number,
            "device_sn_profile": mina_device.device_sn_profile,
            "mina_device_id": mina_device.device_id,
            "miot_did": miot_device.did if miot_device else mina_device.miot_did,
            "miot_model": miot_device.model if miot_device else None,
            "profile": profile.to_capabilities_payload(),
        }
        discovered.append(
            DiscoveredSpeakerDevice(
                external_device_id=external_device_id,
                primary_entity_id=external_device_id,
                name=_pick_device_name(mina_device, miot_device),
                room_name=room_name,
                device_type="speaker",
                entity_count=1,
                controllable=True,
                status=_map_presence_status(mina_device.presence),
                capabilities=capabilities,
            )
        )
        seen_external_ids.add(external_device_id)
    return discovered


def _matches_selector(
    *,
    config: MiGPTXiaoAiSpeakerConfig,
    mina_device: XiaomiMinaDevice,
    miot_device: XiaomiMiotDevice | None,
    external_device_id: str,
) -> bool:
    return config.device_selector.matches(
        external_device_id=external_device_id,
        miot_did=(miot_device.did if miot_device else None) or mina_device.miot_did,
        mina_device_id=mina_device.device_id,
        name=_pick_device_name(mina_device, miot_device),
        hardware=mina_device.hardware,
    )


def _pick_device_name(mina_device: XiaomiMinaDevice, miot_device: XiaomiMiotDevice | None) -> str:
    for value in (
        mina_device.alias,
        mina_device.name,
        miot_device.name if miot_device else None,
        miot_device.desc if miot_device else None,
        mina_device.device_id,
    ):
        normalized = (value or "").strip()
        if normalized:
            return normalized
    return "小爱音箱"


def _pick_room_name(miot_device: XiaomiMiotDevice | None) -> str | None:
    if miot_device is None:
        return None
    normalized = (miot_device.room_name or "").strip()
    return normalized or None


def _map_presence_status(presence: str | None) -> str:
    if presence == "online":
        return "active"
    if presence == "offline":
        return "offline"
    return "inactive"
