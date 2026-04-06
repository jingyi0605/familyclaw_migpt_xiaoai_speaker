from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha1
from typing import Iterable

from app.modules.voice.speaker_schemas import SpeakerTextTurnRequest, SpeakerTextTurnResult

from .runtime_state import MiGPTConversationCursor, build_dedupe_key
from .xiaomi_cloud import MiNAClient, XiaomiConversationRecord, XiaomiMinaDevice


@dataclass(slots=True)
class MiGPTTextTurnEnvelope:
    external_device_id: str
    conversation_id: str
    dedupe_key: str
    turn_id: str
    query_text: str
    answer_preview: str | None
    message_timestamp: int
    occurred_at: str


def load_new_text_turns(
    *,
    mina_client: MiNAClient,
    device: XiaomiMinaDevice,
    external_device_id: str,
    cursor: MiGPTConversationCursor,
    max_pages: int = 3,
    page_size: int = 10,
) -> list[MiGPTTextTurnEnvelope]:
    if cursor.last_message_timestamp <= 0:
        latest_records = mina_client.get_conversations(device, limit=1)
        if latest_records:
            baseline = _build_envelope(
                external_device_id=external_device_id,
                record=latest_records[0],
            )
            cursor.mark_processed(
                dedupe_key=baseline.dedupe_key,
                timestamp=baseline.message_timestamp,
            )
        return []

    collected: list[MiGPTTextTurnEnvelope] = []
    next_timestamp: int | None = None
    for _ in range(max_pages):
        records = mina_client.get_conversations(
            device,
            limit=page_size,
            timestamp=next_timestamp,
        )
        if not records:
            break
        oldest_timestamp: int | None = None
        for record in records:
            envelope = _build_envelope(
                external_device_id=external_device_id,
                record=record,
            )
            if envelope is None:
                continue
            if cursor.has_seen(dedupe_key=envelope.dedupe_key, timestamp=envelope.message_timestamp):
                continue
            collected.append(envelope)
            oldest_timestamp = record.time if oldest_timestamp is None else min(oldest_timestamp, record.time)
        if oldest_timestamp is None or oldest_timestamp <= cursor.last_message_timestamp:
            break
        next_timestamp = oldest_timestamp

    collected.sort(key=lambda item: (item.message_timestamp, item.dedupe_key))
    return collected


def build_text_turn_request(
    *,
    plugin_id: str,
    integration_instance_id: str,
    device_id: str | None,
    envelope: MiGPTTextTurnEnvelope,
    requester_member_id: str | None = None,
) -> SpeakerTextTurnRequest:
    return SpeakerTextTurnRequest(
        plugin_id=plugin_id,
        integration_instance_id=integration_instance_id,
        device_id=device_id,
        external_device_id=envelope.external_device_id,
        conversation_id=envelope.conversation_id,
        turn_id=envelope.turn_id,
        input_text=envelope.query_text,
        occurred_at=envelope.occurred_at,
        requester_member_id=requester_member_id,
        context={
            "source": "mina_conversation_polling",
            "answer_preview": envelope.answer_preview,
            "message_timestamp": envelope.message_timestamp,
            "dedupe_key": envelope.dedupe_key,
        },
    )


def should_advance_cursor(*, result: SpeakerTextTurnResult, playback_succeeded: bool) -> bool:
    if not result.accepted:
        return False
    if result.result_type in {"text", "audio_url"}:
        return playback_succeeded
    return True


def _build_envelope(
    *,
    external_device_id: str,
    record: XiaomiConversationRecord,
) -> MiGPTTextTurnEnvelope | None:
    query_text = (record.query or "").strip()
    if not query_text:
        return None
    dedupe_key = build_dedupe_key(
        external_device_id=external_device_id,
        request_id=record.request_id,
        timestamp=record.time,
        query=query_text,
    )
    answer_preview = _extract_answer_preview(record.answers)
    conversation_id = f"mina:{external_device_id}"
    turn_id = sha1(f"{conversation_id}:{dedupe_key}".encode("utf-8")).hexdigest()
    occurred_at = datetime.fromtimestamp(record.time / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return MiGPTTextTurnEnvelope(
        external_device_id=external_device_id,
        conversation_id=conversation_id,
        dedupe_key=dedupe_key,
        turn_id=turn_id,
        query_text=query_text,
        answer_preview=answer_preview,
        message_timestamp=record.time,
        occurred_at=occurred_at,
    )


def _extract_answer_preview(answers: Iterable[dict]) -> str | None:
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        answer_type = str(answer.get("type") or "").strip().upper()
        if answer_type == "TTS":
            payload = answer.get("tts")
            if isinstance(payload, dict):
                text = str(payload.get("text") or "").strip()
                if text:
                    return text
        if answer_type == "LLM":
            payload = answer.get("llm")
            if isinstance(payload, dict):
                text = str(payload.get("text") or "").strip()
                if text:
                    return text
    return None
