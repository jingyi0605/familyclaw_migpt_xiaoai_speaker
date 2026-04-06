from __future__ import annotations

from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MiGPTDeviceSelector(BaseModel):
    """插件内部使用的设备筛选条件。"""

    model_config = ConfigDict(extra="ignore")

    external_device_id: str | None = None
    miot_did: str | None = None
    mina_device_id: str | None = None
    name: str | None = None
    hardware: str | None = None

    @field_validator("external_device_id", "miot_did", "mina_device_id", "name", "hardware")
    @classmethod
    def validate_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    def matches(
        self,
        *,
        external_device_id: str | None,
        miot_did: str | None,
        mina_device_id: str | None,
        name: str | None,
        hardware: str | None,
    ) -> bool:
        if self.external_device_id and self.external_device_id != (external_device_id or "").strip():
            return False
        if self.miot_did and self.miot_did != (miot_did or "").strip():
            return False
        if self.mina_device_id and self.mina_device_id != (mina_device_id or "").strip():
            return False
        if self.hardware and self.hardware != (hardware or "").strip():
            return False
        if self.name:
            current_name = (name or "").strip().lower()
            if self.name.lower() not in current_name:
                return False
        return True


class MiGPTXiaoAiSpeakerConfig(BaseModel):
    """第三方音箱插件的运行配置。"""

    model_config = ConfigDict(extra="ignore")

    xiaomi_user_id: str = Field(min_length=1)
    pass_token_secret_ref: str | None = None
    password_secret_ref: str | None = None
    poll_interval_seconds: int = Field(default=5, ge=1, le=300)
    tts_mode: Literal["xiaoai", "custom_audio_url"] = "xiaoai"
    country_code: str = Field(default="CN", min_length=2, max_length=8)
    locale: str = Field(default="zh_CN", min_length=2, max_length=16)
    timezone: str = Field(default="GMT+08:00", min_length=3, max_length=32)
    timezone_id: str = Field(default="Asia/Shanghai", min_length=3, max_length=64)
    request_timeout_ms: int = Field(default=5000, ge=1000, le=30000)
    enable_trace: bool = False
    device_selector: MiGPTDeviceSelector = Field(default_factory=MiGPTDeviceSelector)
    profile_overrides: dict[str, str] = Field(default_factory=dict)

    @field_validator(
        "xiaomi_user_id",
        "country_code",
        "locale",
        "timezone",
        "timezone_id",
    )
    @classmethod
    def validate_text_fields(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("字段不能为空")
        return normalized

    @field_validator("pass_token_secret_ref", "password_secret_ref")
    @classmethod
    def validate_optional_secret_fields(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @field_validator("profile_overrides")
    @classmethod
    def validate_profile_overrides(cls, value: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for key, item in value.items():
            normalized_key = str(key).strip()
            normalized_value = str(item).strip()
            if not normalized_key or not normalized_value:
                continue
            normalized[normalized_key] = normalized_value
        return normalized

    @property
    def password(self) -> str | None:
        """宿主传入的 secret 字段已经是解密后的真实密码。"""

        raw_value = self.password_secret_ref
        if raw_value is None:
            return None
        normalized = raw_value.strip()
        return normalized or None

    @property
    def normalized_pass_token(self) -> str | None:
        raw_value = self.pass_token_secret_ref
        if raw_value is None:
            return None
        normalized = raw_value.strip()
        return normalized or None


def parse_runtime_config(raw_config: Mapping[str, Any] | None) -> MiGPTXiaoAiSpeakerConfig:
    payload = dict(raw_config or {})
    return MiGPTXiaoAiSpeakerConfig.model_validate(payload)
