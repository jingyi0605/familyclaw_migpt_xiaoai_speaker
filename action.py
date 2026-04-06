from __future__ import annotations

from typing import Any

from .action_executor import execute_speaker_action


def execute(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return execute_speaker_action(payload)
