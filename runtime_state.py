from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from hashlib import sha1
from pathlib import Path


def build_dedupe_key(*, external_device_id: str, request_id: str | None, timestamp: int, query: str) -> str:
    raw_key = f"{external_device_id}:{request_id or ''}:{timestamp}:{query.strip()}"
    return sha1(raw_key.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class MiGPTConversationCursor:
    external_device_id: str
    last_message_timestamp: int = 0
    last_seen_dedupe_keys: list[str] = field(default_factory=list)

    def has_seen(self, *, dedupe_key: str, timestamp: int) -> bool:
        if timestamp < self.last_message_timestamp:
            return True
        if timestamp == self.last_message_timestamp and dedupe_key in self.last_seen_dedupe_keys:
            return True
        return False

    def mark_processed(self, *, dedupe_key: str, timestamp: int, keep_recent: int = 20) -> None:
        if timestamp > self.last_message_timestamp:
            self.last_message_timestamp = timestamp
            self.last_seen_dedupe_keys = [dedupe_key]
            return
        if dedupe_key not in self.last_seen_dedupe_keys:
            self.last_seen_dedupe_keys.append(dedupe_key)
            self.last_seen_dedupe_keys = self.last_seen_dedupe_keys[-keep_recent:]


@dataclass(slots=True)
class MiGPTRuntimeStateFile:
    integration_instance_id: str
    cursors: dict[str, MiGPTConversationCursor] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: dict) -> "MiGPTRuntimeStateFile":
        integration_instance_id = str(payload.get("integration_instance_id") or "").strip()
        raw_cursors = payload.get("cursors")
        cursors: dict[str, MiGPTConversationCursor] = {}
        if isinstance(raw_cursors, dict):
            for external_device_id, raw_item in raw_cursors.items():
                if not isinstance(raw_item, dict):
                    continue
                device_id = str(external_device_id).strip()
                if not device_id:
                    continue
                cursors[device_id] = MiGPTConversationCursor(
                    external_device_id=device_id,
                    last_message_timestamp=int(raw_item.get("last_message_timestamp") or 0),
                    last_seen_dedupe_keys=[
                        str(item).strip()
                        for item in raw_item.get("last_seen_dedupe_keys", [])
                        if str(item).strip()
                    ],
                )
        return cls(integration_instance_id=integration_instance_id, cursors=cursors)

    def to_dict(self) -> dict:
        return {
            "integration_instance_id": self.integration_instance_id,
            "cursors": {
                external_device_id: asdict(cursor)
                for external_device_id, cursor in self.cursors.items()
            },
        }


class MiGPTRuntimeStateStore:
    def __init__(self, *, integration_instance_id: str, root_dir: Path | None = None) -> None:
        base_dir = root_dir or (Path(__file__).resolve().parent / ".runtime" / "worker-state")
        self._file_path = base_dir / f"{integration_instance_id}.json"
        self._integration_instance_id = integration_instance_id

    def load(self) -> MiGPTRuntimeStateFile:
        if not self._file_path.exists():
            return MiGPTRuntimeStateFile(integration_instance_id=self._integration_instance_id)
        try:
            payload = json.loads(self._file_path.read_text(encoding="utf-8"))
        except Exception:
            return MiGPTRuntimeStateFile(integration_instance_id=self._integration_instance_id)
        if not isinstance(payload, dict):
            return MiGPTRuntimeStateFile(integration_instance_id=self._integration_instance_id)
        return MiGPTRuntimeStateFile.from_dict(payload)

    def save(self, state: MiGPTRuntimeStateFile) -> None:
        self._file_path.parent.mkdir(parents=True, exist_ok=True)
        self._file_path.write_text(
            json.dumps(state.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
