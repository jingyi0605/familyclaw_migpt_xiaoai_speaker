from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


ActionCommand = tuple[int, int]
PropertyCommand = tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class XiaoAiSpeakerProfile:
    profile_code: str
    match_models: tuple[str, ...]
    tts_command: ActionCommand
    wake_up_command: ActionCommand | None
    playing_command: PropertyCommand | None
    supports_custom_audio_play: bool
    supports_keep_alive_simulation: bool

    def to_capabilities_payload(self) -> dict[str, Any]:
        return {
            "profile_code": self.profile_code,
            "tts_command": list(self.tts_command),
            "wake_up_command": list(self.wake_up_command) if self.wake_up_command else None,
            "playing_command": list(self.playing_command) if self.playing_command else None,
            "supports_custom_audio_play": self.supports_custom_audio_play,
            "supports_keep_alive_simulation": self.supports_keep_alive_simulation,
        }


GENERIC_XIAOAI_PROFILE = XiaoAiSpeakerProfile(
    profile_code="generic_xiaoai_speaker",
    match_models=(),
    tts_command=(5, 1),
    wake_up_command=(5, 3),
    playing_command=None,
    supports_custom_audio_play=True,
    supports_keep_alive_simulation=True,
)

XIAOAI_PLAY_PROFILE = XiaoAiSpeakerProfile(
    profile_code="xiaoai_play_lx05",
    match_models=("xiaomi.wifispeaker.lx05",),
    tts_command=(5, 1),
    wake_up_command=(5, 3),
    playing_command=(3, 1, 1),
    supports_custom_audio_play=True,
    supports_keep_alive_simulation=True,
)

XIAOAI_PRO_PROFILE = XiaoAiSpeakerProfile(
    profile_code="xiaoai_pro_lx06",
    match_models=("xiaomi.wifispeaker.lx06",),
    tts_command=(5, 1),
    wake_up_command=(5, 3),
    playing_command=None,
    supports_custom_audio_play=True,
    supports_keep_alive_simulation=True,
)


PROFILE_REGISTRY: tuple[XiaoAiSpeakerProfile, ...] = (
    XIAOAI_PLAY_PROFILE,
    XIAOAI_PRO_PROFILE,
    GENERIC_XIAOAI_PROFILE,
)

PROFILE_BY_MODEL: dict[str, XiaoAiSpeakerProfile] = {
    model: profile
    for profile in PROFILE_REGISTRY
    for model in profile.match_models
}

PROFILE_BY_CODE: dict[str, XiaoAiSpeakerProfile] = {profile.profile_code: profile for profile in PROFILE_REGISTRY}


def resolve_profile(model: str | None, *, overrides: Mapping[str, str] | None = None) -> XiaoAiSpeakerProfile:
    normalized_model = (model or "").strip()
    if overrides:
        override_profile_code = (overrides.get(normalized_model) or "").strip()
        if override_profile_code:
            override_profile = PROFILE_BY_CODE.get(override_profile_code)
            if override_profile is not None:
                return override_profile
    if normalized_model:
        return PROFILE_BY_MODEL.get(normalized_model, GENERIC_XIAOAI_PROFILE)
    return GENERIC_XIAOAI_PROFILE
