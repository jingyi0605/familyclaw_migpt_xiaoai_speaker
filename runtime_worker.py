from __future__ import annotations

import argparse
import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.blocking import BlockingCallPolicy, run_blocking_db
from app.core.worker_runtime import WorkerRuntime, WorkerRuntimeConfig
from app.db.session import SessionLocal
from app.db.utils import load_json
from app.modules.device.models import Device, DeviceBinding
from app.modules.integration import repository as integration_repository
from app.modules.plugin import config_service as plugin_config_service
from app.modules.plugin.service import get_household_plugin
from app.modules.voice.speaker_host_service import speaker_host_service
from app.modules.voice.speaker_schemas import (
    SpeakerRuntimeHeartbeat,
    SpeakerRuntimeHeartbeatResult,
    SpeakerTextTurnResult,
)

from .config import MiGPTXiaoAiSpeakerConfig, parse_runtime_config
from .device_discovery import discover_speakers
from .model_profiles import resolve_profile
from .runtime_state import MiGPTConversationCursor, MiGPTRuntimeStateStore
from .text_turn_bridge import (
    build_text_turn_request,
    load_new_text_turns,
    should_advance_cursor,
)
from .xiaomi_auth import XiaomiAuthError
from .xiaomi_cloud import XiaomiCloudServiceFactory, XiaomiMinaDevice, XiaomiServiceError


logger = logging.getLogger(__name__)
PLUGIN_ID = "migpt-xiaoai-speaker"
HEARTBEAT_INTERVAL_SECONDS = 5
HEARTBEAT_REFRESH_SECONDS = 15


@dataclass(slots=True)
class RuntimeBoundDevice:
    device_id: str | None
    external_device_id: str
    name: str
    mina_device_id: str
    miot_did: str | None
    hardware: str | None
    miot_model: str | None
    serial_number: str | None
    device_sn_profile: str | None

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


@dataclass(slots=True)
class RuntimeContext:
    household_id: str
    plugin_id: str
    integration_instance_id: str
    plugin_enabled: bool
    disabled_reason: str | None
    config: MiGPTXiaoAiSpeakerConfig
    bound_devices: list[RuntimeBoundDevice]


class MiGPTSpeakerRuntimeWorker:
    def __init__(self, *, integration_instance_id: str) -> None:
        self.integration_instance_id = integration_instance_id.strip()
        if not self.integration_instance_id:
            raise ValueError("integration_instance_id 不能为空")
        self._state_store = MiGPTRuntimeStateStore(integration_instance_id=self.integration_instance_id)
        self._runtime = WorkerRuntime(
            config=WorkerRuntimeConfig(
                worker_name=f"migpt-speaker-{self.integration_instance_id}",
                interval_seconds=5,
                tick_timeout_seconds=30,
                max_consecutive_failures=3,
                degrade_interval_seconds=10,
            ),
            logger=logger,
        )
        self._stop_requested = False
        self._last_heartbeat_signature: tuple[str, int, str | None] | None = None
        self._last_heartbeat_reported_at = 0.0

    async def run_once(self) -> bool:
        await self._report_manual_heartbeat(
            state="idle",
            consecutive_failures=0,
            last_error_summary=None,
        )
        processed = await self._runtime.run_once(self._tick)
        await self._report_runtime_snapshot(force=True)
        return processed

    async def run_forever(self) -> None:
        await self._report_manual_heartbeat(
            state="idle",
            consecutive_failures=0,
            last_error_summary=None,
        )
        await self._runtime.start(self._tick)
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name=f"{self.integration_instance_id}-heartbeat")
        try:
            while self._runtime.is_running():
                if self._stop_requested:
                    await self._runtime.stop()
                    break
                await asyncio.sleep(0.5)
        finally:
            with suppress(Exception):
                await self._runtime.stop()
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task
            await self._report_runtime_snapshot(force=True)

    async def _tick(self) -> bool:
        context = await self._load_runtime_context()
        self._runtime.config = WorkerRuntimeConfig(
            worker_name=self._runtime.config.worker_name,
            interval_seconds=context.config.poll_interval_seconds,
            tick_timeout_seconds=max(context.config.poll_interval_seconds * 2, 30),
            max_consecutive_failures=self._runtime.config.max_consecutive_failures,
            degrade_interval_seconds=max(context.config.poll_interval_seconds, 10),
        )
        self._trace(
            context.config,
            "loaded runtime context",
            plugin_enabled=context.plugin_enabled,
            bound_device_count=len(context.bound_devices),
            poll_interval_seconds=context.config.poll_interval_seconds,
        )

        if not context.plugin_enabled:
            self._stop_requested = True
            self._trace(context.config, "stop worker because plugin is disabled", disabled_reason=context.disabled_reason)
            await self._report_manual_heartbeat(
                state="stopped",
                consecutive_failures=0,
                last_error_summary=context.disabled_reason or "插件已停用",
            )
            return False

        runtime_devices = context.bound_devices or self._discover_runtime_devices(context.config)
        if not runtime_devices:
            self._trace(context.config, "skip tick because no bound devices are available")
            await self._report_manual_heartbeat(
                state="idle",
                consecutive_failures=0,
                last_error_summary=None,
            )
            return False
        if not context.bound_devices:
            self._trace(
                context.config,
                "use runtime devices discovered from device selector",
                discovered_device_count=len(runtime_devices),
            )

        state_file = self._state_store.load()
        processed_any = False
        factory = XiaomiCloudServiceFactory(context.config)
        mina_client = factory.create_mina_client()

        for device in runtime_devices:
            cursor = state_file.cursors.get(device.external_device_id)
            if cursor is None:
                cursor = MiGPTConversationCursor(external_device_id=device.external_device_id)
                state_file.cursors[device.external_device_id] = cursor

            envelopes = load_new_text_turns(
                mina_client=mina_client,
                device=device.to_mina_device(),
                external_device_id=device.external_device_id,
                cursor=cursor,
            )
            self._trace(
                context.config,
                "loaded new text turns",
                external_device_id=device.external_device_id,
                envelope_count=len(envelopes),
            )
            if not envelopes:
                continue

            for envelope in envelopes:
                self._trace(
                    context.config,
                    "submit speaker text turn",
                    external_device_id=device.external_device_id,
                    turn_id=envelope.turn_id,
                    conversation_id=envelope.conversation_id,
                )
                result = await self._submit_text_turn(
                    context=context,
                    device=device,
                    envelope=envelope,
                )
                self._trace(
                    context.config,
                    "speaker text turn finished",
                    external_device_id=device.external_device_id,
                    turn_id=result.turn_id,
                    result_type=result.result_type,
                    accepted=result.accepted,
                    degraded=result.degraded,
                )
                playback_succeeded = await self._play_reply(
                    mina_client=mina_client,
                    device=device,
                    result=result,
                    config=context.config,
                )
                self._trace(
                    context.config,
                    "speaker reply playback finished",
                    external_device_id=device.external_device_id,
                    turn_id=result.turn_id,
                    playback_succeeded=playback_succeeded,
                )
                if should_advance_cursor(result=result, playback_succeeded=playback_succeeded):
                    cursor.mark_processed(
                        dedupe_key=envelope.dedupe_key,
                        timestamp=envelope.message_timestamp,
                    )
                    processed_any = True

        self._state_store.save(state_file)
        return processed_any

    async def _heartbeat_loop(self) -> None:
        while not self._stop_requested:
            await self._report_runtime_snapshot(force=False)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def _report_runtime_snapshot(self, *, force: bool) -> None:
        snapshot = self._runtime.get_health_snapshot()
        state = _resolve_runtime_state(snapshot=snapshot, stop_requested=self._stop_requested)
        last_error_summary = snapshot.last_error_summary
        current_signature = (state, snapshot.consecutive_failures, last_error_summary)
        now = time.monotonic()
        if (
            not force
            and self._last_heartbeat_signature == current_signature
            and now - self._last_heartbeat_reported_at < HEARTBEAT_REFRESH_SECONDS
        ):
                return
        await self._report_manual_heartbeat(
            state=state,
            consecutive_failures=snapshot.consecutive_failures,
            last_succeeded_at=snapshot.last_succeeded_at,
            last_failed_at=snapshot.last_failed_at,
            last_error_summary=last_error_summary,
        )
        self._last_heartbeat_signature = current_signature
        self._last_heartbeat_reported_at = now

    async def _report_manual_heartbeat(
        self,
        *,
        state: str,
        consecutive_failures: int,
        last_succeeded_at: str | None = None,
        last_failed_at: str | None = None,
        last_error_summary: str | None = None,
    ) -> None:
        heartbeat = SpeakerRuntimeHeartbeat(
            plugin_id=PLUGIN_ID,
            integration_instance_id=self.integration_instance_id,
            state=state,  # type: ignore[arg-type]
            consecutive_failures=consecutive_failures,
            last_succeeded_at=last_succeeded_at,
            last_failed_at=last_failed_at,
            last_error_summary=last_error_summary,
        )
        result = await run_blocking_db(
            lambda db: speaker_host_service.report_runtime_heartbeat(db, heartbeat=heartbeat).model_dump(mode="json"),
            session_factory=SessionLocal,
            policy=BlockingCallPolicy(
                label="migpt.runtime.report_heartbeat",
                kind="sync_db",
                timeout_seconds=10,
            ),
            commit=True,
            logger=logger,
            context={"integration_instance_id": self.integration_instance_id, "state": state},
        )
        SpeakerRuntimeHeartbeatResult.model_validate(result)

    async def _load_runtime_context(self) -> RuntimeContext:
        payload = await run_blocking_db(
            self._load_runtime_context_sync,
            session_factory=SessionLocal,
            policy=BlockingCallPolicy(
                label="migpt.runtime.load_context",
                kind="sync_db",
                timeout_seconds=15,
            ),
            commit=False,
            logger=logger,
            context={"integration_instance_id": self.integration_instance_id},
        )
        return payload

    def _load_runtime_context_sync(self, db: Session) -> RuntimeContext:
        instance = integration_repository.get_integration_instance(db, self.integration_instance_id)
        if instance is None:
            raise RuntimeError(f"集成实例不存在: {self.integration_instance_id}")
        plugin = get_household_plugin(
            db,
            household_id=instance.household_id,
            plugin_id=instance.plugin_id,
        )
        runtime_config = plugin_config_service.get_integration_instance_runtime_config(
            db,
            integration_instance_id=instance.id,
            plugin_id=instance.plugin_id,
        )
        bound_devices = _load_bound_devices(
            db,
            integration_instance_id=instance.id,
            plugin_id=instance.plugin_id,
        )
        return RuntimeContext(
            household_id=instance.household_id,
            plugin_id=instance.plugin_id,
            integration_instance_id=instance.id,
            plugin_enabled=plugin.enabled,
            disabled_reason=plugin.disabled_reason,
            config=parse_runtime_config(runtime_config.values),
            bound_devices=bound_devices,
        )

    def _discover_runtime_devices(self, config: MiGPTXiaoAiSpeakerConfig) -> list[RuntimeBoundDevice]:
        discovered_devices = discover_speakers(config=config)
        runtime_devices: list[RuntimeBoundDevice] = []
        for device in discovered_devices:
            capabilities = device.capabilities if isinstance(device.capabilities, dict) else {}
            mina_device_id = str(capabilities.get("mina_device_id") or "").strip()
            if not mina_device_id:
                continue
            runtime_devices.append(
                RuntimeBoundDevice(
                    device_id=None,
                    external_device_id=device.external_device_id,
                    name=device.name,
                    mina_device_id=mina_device_id,
                    miot_did=str(capabilities.get("miot_did") or "").strip() or None,
                    hardware=str(capabilities.get("hardware") or "").strip() or None,
                    miot_model=str(capabilities.get("miot_model") or capabilities.get("model") or "").strip() or None,
                    serial_number=str(capabilities.get("serial_number") or "").strip() or None,
                    device_sn_profile=str(capabilities.get("device_sn_profile") or "").strip() or None,
                )
            )
        return runtime_devices

    async def _submit_text_turn(
        self,
        *,
        context: RuntimeContext,
        device: RuntimeBoundDevice,
        envelope,
    ) -> SpeakerTextTurnResult:
        request = build_text_turn_request(
            plugin_id=context.plugin_id,
            integration_instance_id=context.integration_instance_id,
            device_id=device.device_id,
            envelope=envelope,
        )
        payload = await run_blocking_db(
            lambda db: self._submit_text_turn_sync(db, request=request),
            session_factory=SessionLocal,
            policy=BlockingCallPolicy(
                label="migpt.runtime.submit_text_turn",
                kind="sync_db",
                timeout_seconds=30,
            ),
            commit=True,
            logger=logger,
            context={
                "integration_instance_id": self.integration_instance_id,
                "external_device_id": device.external_device_id,
                "turn_id": envelope.turn_id,
            },
        )
        return SpeakerTextTurnResult.model_validate(payload)

    def _submit_text_turn_sync(self, db: Session, *, request) -> dict[str, Any]:
        result = asyncio.run(
            speaker_host_service.submit_text_turn(
                db,
                request=request,
            )
        )
        return result.model_dump(mode="json")

    async def _play_reply(
        self,
        *,
        mina_client,
        device: RuntimeBoundDevice,
        result: SpeakerTextTurnResult,
        config: MiGPTXiaoAiSpeakerConfig,
    ) -> bool:
        if result.result_type == "audio_url":
            return self._play_audio_reply(
                mina_client=mina_client,
                device=device,
                result=result,
                config=config,
            )
        if result.result_type != "text":
            return result.accepted
        reply_text = (result.reply_text or "").strip()
        if not reply_text:
            return False
        target_device = device.to_mina_device()
        self._trace(
            config,
            "play text reply with mina tts",
            external_device_id=device.external_device_id,
            text_length=len(reply_text),
            tts_mode=config.tts_mode,
        )
        if config.tts_mode == "xiaoai":
            return mina_client.tts(target_device, text=reply_text)
        return mina_client.tts(target_device, text=reply_text)

    def _play_audio_reply(
        self,
        *,
        mina_client,
        device: RuntimeBoundDevice,
        result: SpeakerTextTurnResult,
        config: MiGPTXiaoAiSpeakerConfig,
    ) -> bool:
        audio_url = (result.audio_url or "").strip()
        reply_text = (result.reply_text or "").strip()
        if not audio_url:
            return False

        profile = resolve_profile(device.miot_model, overrides=config.profile_overrides)
        target_device = device.to_mina_device()
        if profile.supports_custom_audio_play and (config.tts_mode == "custom_audio_url" or not reply_text):
            self._trace(
                config,
                "play speaker audio url directly",
                external_device_id=device.external_device_id,
                tts_mode=config.tts_mode,
                has_fallback_text=bool(reply_text),
            )
            return mina_client.play_url(target_device, url=audio_url)
        if reply_text:
            self._trace(
                config,
                "fallback to mina tts for audio reply",
                external_device_id=device.external_device_id,
                tts_mode=config.tts_mode,
                text_length=len(reply_text),
            )
            return mina_client.tts(target_device, text=reply_text)
        return False

    def _trace(self, config: MiGPTXiaoAiSpeakerConfig, message: str, **context: object) -> None:
        if not config.enable_trace:
            return
        if context:
            details = " ".join(f"{key}={value}" for key, value in context.items())
            logger.info("[migpt-runtime] %s %s", message, details)
            return
        logger.info("[migpt-runtime] %s", message)


def _load_bound_devices(db: Session, *, integration_instance_id: str, plugin_id: str) -> list[RuntimeBoundDevice]:
    stmt = (
        select(DeviceBinding, Device)
        .join(Device, Device.id == DeviceBinding.device_id)
        .where(
            DeviceBinding.integration_instance_id == integration_instance_id,
            DeviceBinding.plugin_id == plugin_id,
            Device.device_type == "speaker",
        )
        .order_by(DeviceBinding.id.asc())
    )
    rows = db.execute(stmt).all()
    devices: list[RuntimeBoundDevice] = []
    for binding, device in rows:
        capabilities = load_json(binding.capabilities) if binding.capabilities else {}
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        mina_device_id = str(capabilities.get("mina_device_id") or "").strip()
        if not mina_device_id:
            continue
        external_device_id = str(binding.external_device_id or binding.external_entity_id or "").strip()
        if not external_device_id:
            continue
        devices.append(
            RuntimeBoundDevice(
                device_id=device.id,
                external_device_id=external_device_id,
                name=device.name,
                mina_device_id=mina_device_id,
                miot_did=str(capabilities.get("miot_did") or "").strip() or None,
                hardware=str(capabilities.get("hardware") or "").strip() or None,
                miot_model=str(capabilities.get("miot_model") or capabilities.get("model") or "").strip() or None,
                serial_number=str(capabilities.get("serial_number") or "").strip() or None,
                device_sn_profile=str(capabilities.get("device_sn_profile") or "").strip() or None,
            )
        )
    return devices


def _map_worker_state(state: str) -> str:
    if state == "running":
        return "running"
    if state == "degraded":
        return "degraded"
    if state == "stopped":
        return "stopped"
    return "idle"


def _resolve_runtime_state(*, snapshot, stop_requested: bool) -> str:
    if stop_requested:
        return "stopped"
    if snapshot.state == "degraded":
        return "degraded"
    if snapshot.state == "stopped":
        return "stopped"
    if snapshot.consecutive_failures > 0 and snapshot.last_error_summary:
        return "error"
    if snapshot.last_succeeded_at is None:
        return "idle"
    return _map_worker_state(snapshot.state)


async def _run_cli_async(args) -> int:
    worker = MiGPTSpeakerRuntimeWorker(integration_instance_id=args.integration_instance_id)
    try:
        if args.once:
            await worker.run_once()
        else:
            await worker.run_forever()
    except (XiaomiAuthError, XiaomiServiceError) as exc:
        await worker._report_manual_heartbeat(
            state="error",
            consecutive_failures=1,
            last_error_summary=str(exc),
        )
        raise
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 migpt_xiaoai_speaker runtime worker")
    parser.add_argument("--integration-instance-id", required=True, help="目标集成实例 ID")
    parser.add_argument("--once", action="store_true", help="只执行一次 tick")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(_run_cli_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
