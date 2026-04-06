from __future__ import annotations

from typing import Any


def create_adapter(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    _ = payload or {}
    return {
        "adapter_code": "migpt_xiaoai_speaker",
        "supported_modes": ["text_turn"],
        "status": "runtime_worker_ready",
        "message": "第三方小爱插件已接入真实小米认证、设备发现、speaker 动作，以及 MiNA 轮询到宿主 text_turn 的 runtime worker。",
    }
