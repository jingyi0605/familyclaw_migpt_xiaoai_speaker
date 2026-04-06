from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import os
import time
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import MiGPTXiaoAiSpeakerConfig
from .xiaomi_auth import (
    XiaomiAccountAuthenticator,
    XiaomiAuthError,
    XiaomiServiceAccount,
    build_authenticator,
)

logger = logging.getLogger(__name__)


class XiaomiServiceError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "xiaomi_service_unavailable") -> None:
        super().__init__(message)
        self.error_code = error_code


class XiaomiUnauthorizedError(XiaomiServiceError):
    def __init__(self, message: str = "小米登录态已失效") -> None:
        super().__init__(message, error_code="xiaomi_auth_failed")


class XiaomiMinaDevice(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    device_id: str = Field(alias="deviceID")
    miot_did: str | None = Field(default=None, alias="miotDID")
    name: str | None = None
    alias: str | None = None
    presence: str | None = None
    hardware: str | None = None
    serial_number: str | None = Field(default=None, alias="serialNumber")
    device_sn_profile: str | None = Field(default=None, alias="deviceSNProfile")

    @property
    def display_name(self) -> str:
        return (self.alias or self.name or self.device_id).strip()


class XiaomiMiotDevice(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    did: str
    name: str | None = None
    model: str | None = None
    desc: str | None = None
    room_name: str | None = Field(default=None, alias="roomName")

    @field_validator("did", "name", "model", "desc", "room_name")
    @classmethod
    def validate_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class XiaomiConversationRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query: str
    time: int
    request_id: str | None = Field(default=None, alias="requestId")
    answers: list[dict[str, Any]] = Field(default_factory=list)


def _sha1_base64(value: str) -> str:
    return base64.b64encode(hashlib.sha1(value.encode("utf-8")).digest()).decode("utf-8")


def _sign_nonce(ssecurity: str, nonce: str) -> str:
    digest = hashlib.sha256(base64.b64decode(ssecurity) + base64.b64decode(nonce)).digest()
    return base64.b64encode(digest).decode("utf-8")


def _random_nonce() -> str:
    return base64.b64encode(os.urandom(12)).decode("utf-8")


def _encode_query(data: dict[str, Any]) -> str:
    return "&".join(
        f"{quote(str(key), safe='')}={quote('' if value is None else str(value), safe='')}"
        for key, value in data.items()
    )


def _rc4_hash(method: str | None, uri: str | None, data: dict[str, str] | None, ssecurity: str) -> str:
    parts: list[str] = []
    if method is not None:
        parts.append(method.upper())
    if uri is not None:
        parts.append(uri)
    if data is not None:
        for key, value in data.items():
            parts.append(f"{key}={value}")
    parts.append(ssecurity)
    return _sha1_base64("&".join(parts))


class _RC4:
    def __init__(self, key: bytes) -> None:
        self._s = list(range(256))
        self._i = 0
        self._j = 0
        j = 0
        for index in range(256):
            j = (j + self._s[index] + key[index % len(key)]) & 0xFF
            self._s[index], self._s[j] = self._s[j], self._s[index]

    def update(self, data: bytes) -> bytes:
        output = bytearray()
        for byte in data:
            self._i = (self._i + 1) & 0xFF
            self._j = (self._j + self._s[self._i]) & 0xFF
            self._s[self._i], self._s[self._j] = self._s[self._j], self._s[self._i]
            key_byte = self._s[(self._s[self._i] + self._s[self._j]) & 0xFF]
            output.append(byte ^ key_byte)
        return bytes(output)


def _encode_miot_payload(method: str, uri: str, data: dict[str, Any], ssecurity: str) -> dict[str, str]:
    nonce = _random_nonce()
    signed_nonce = _sign_nonce(ssecurity, nonce)
    rc4 = _RC4(base64.b64decode(signed_nonce))
    rc4.update(bytes(1024))
    payload: dict[str, str] = {"data": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}
    payload["rc4_hash__"] = _rc4_hash(method, uri, payload, signed_nonce)
    encrypted: dict[str, str] = {}
    for key, value in payload.items():
        encrypted[key] = base64.b64encode(rc4.update(value.encode("utf-8"))).decode("utf-8")
    encrypted["signature"] = _rc4_hash(method, uri, encrypted, signed_nonce)
    encrypted["_nonce"] = nonce
    encrypted["ssecurity"] = ssecurity
    return encrypted


def _decode_miot_payload(ssecurity: str, nonce: str, data: str, *, gzip_enabled: bool) -> dict[str, Any]:
    rc4 = _RC4(base64.b64decode(_sign_nonce(ssecurity, nonce)))
    rc4.update(bytes(1024))
    decrypted = rc4.update(base64.b64decode(data))
    if gzip_enabled:
        decrypted = gzip.decompress(decrypted)
    payload = json.loads(decrypted.decode("utf-8"))
    if not isinstance(payload, dict):
        raise XiaomiServiceError("解析 MIoT 响应失败")
    return payload


class MiNAClient:
    def __init__(
        self,
        *,
        config: MiGPTXiaoAiSpeakerConfig,
        authenticator: XiaomiAccountAuthenticator,
    ) -> None:
        self._config = config
        self._authenticator = authenticator

    def get_devices(self) -> list[XiaomiMinaDevice]:
        account = self._authenticator.get_account(service="mina")
        data = self._call(account, "GET", "/admin/v2/device_list")
        if not isinstance(data, list):
            raise XiaomiServiceError("MiNA 设备列表格式不合法")
        devices = [XiaomiMinaDevice.model_validate(item) for item in data]
        self._trace("loaded mina devices", count=len(devices))
        return devices

    def ubus(self, device: XiaomiMinaDevice, scope: str, command: str, message: dict[str, Any] | None = None) -> dict[str, Any] | None:
        payload = {
            "deviceId": device.device_id,
            "path": scope,
            "method": command,
            "message": json.dumps(message or {}, ensure_ascii=False, separators=(",", ":")),
        }
        data = self._call(
            account=self._authenticator.get_account(service="mina"),
            method="POST",
            path="/remote/ubus",
            data=payload,
            device=device,
        )
        return data if isinstance(data, dict) else None

    def play_url(self, device: XiaomiMinaDevice, *, url: str) -> bool:
        response = self.ubus(device, "mediaplayer", "player_play_url", {"url": url, "type": 1})
        accepted = bool(response and response.get("code") == 0)
        self._trace("play audio url", device_id=device.device_id, accepted=accepted)
        return accepted

    def tts(self, device: XiaomiMinaDevice, *, text: str) -> bool:
        response = self.ubus(device, "mibrain", "text_to_speech", {"text": text, "save": 0})
        accepted = bool(response and response.get("code") == 0)
        self._trace("send mina tts", device_id=device.device_id, accepted=accepted, text_length=len(text))
        return accepted

    def pause(self, device: XiaomiMinaDevice) -> bool:
        response = self.ubus(device, "mediaplayer", "player_play_operation", {"action": "pause"})
        return bool(response and response.get("code") == 0)

    def play_or_pause(self, device: XiaomiMinaDevice) -> bool:
        response = self.ubus(device, "mediaplayer", "player_play_operation", {"action": "toggle"})
        return bool(response and response.get("code") == 0)

    def stop(self, device: XiaomiMinaDevice) -> bool:
        response = self.ubus(device, "mediaplayer", "player_play_operation", {"action": "stop"})
        return bool(response and response.get("code") == 0)

    def set_volume(self, device: XiaomiMinaDevice, *, volume: int) -> bool:
        response = self.ubus(device, "mediaplayer", "player_set_volume", {"volume": max(0, min(int(volume), 100))})
        return bool(response and response.get("code") == 0)

    def get_conversations(
        self,
        device: XiaomiMinaDevice,
        *,
        limit: int = 10,
        timestamp: int | None = None,
    ) -> list[XiaomiConversationRecord]:
        account = self._authenticator.get_account(service="mina")
        data = self._request_profile(account, device=device, limit=limit, timestamp=timestamp)
        records = data.get("records")
        if not isinstance(records, list):
            return []
        parsed_records = [XiaomiConversationRecord.model_validate(item) for item in records]
        self._trace(
            "loaded mina conversations",
            device_id=device.device_id,
            count=len(parsed_records),
            limit=limit,
            timestamp=timestamp,
        )
        return parsed_records

    def _request_profile(
        self,
        account: XiaomiServiceAccount,
        *,
        device: XiaomiMinaDevice,
        limit: int,
        timestamp: int | None,
    ) -> dict[str, Any]:
        url = "https://userprofile.mina.mi.com/device_profile/v2/conversation"
        params: dict[str, Any] = {
            "limit": limit,
            "requestId": hashlib.md5(f"{device.device_id}:{limit}:{timestamp or 0}:{os.urandom(4).hex()}".encode("utf-8")).hexdigest(),
            "source": "dialogu",
            "hardware": device.hardware,
        }
        if timestamp is not None:
            params["timestamp"] = timestamp
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 10; 000; wv) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Version/4.0 Chrome/119.0.6045.193 Mobile Safari/537.36 "
                "/XiaoMi/HybridView/ micoSoundboxApp/i appVersion/A_2.4.40"
            ),
            "Referer": "https://userprofile.mina.mi.com/dialogue-note/index.html",
        }
        cookies = {
            "userId": account.user_id,
            "serviceToken": account.service_token or "",
            "deviceId": device.device_id,
        }
        response = self._send_request(
            method="GET",
            url=url,
            params=params,
            headers=headers,
            cookies=cookies,
            service="mina",
        )
        payload = response.json()
        if payload.get("code") != 0:
            raise XiaomiServiceError(f"拉取 MiNA 会话记录失败: {payload}")
        raw_data = payload.get("data")
        if isinstance(raw_data, str):
            decoded = json.loads(raw_data)
            return decoded if isinstance(decoded, dict) else {}
        return raw_data if isinstance(raw_data, dict) else {}

    def _call(
        self,
        account: XiaomiServiceAccount,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        device: XiaomiMinaDevice | None = None,
    ) -> Any:
        request_payload = dict(data or {})
        request_payload["requestId"] = hashlib.md5(f"{path}:{os.urandom(8).hex()}".encode("utf-8")).hexdigest()
        request_payload["timestamp"] = int(time.time())
        headers = {"User-Agent": "MICO/AndroidApp/@SHIP.TO.2A2FE0D7@/2.4.40"}
        cookies = {"userId": account.user_id, "serviceToken": account.service_token or ""}
        if device is not None:
            cookies.update(
                {
                    "sn": device.serial_number or "",
                    "hardware": device.hardware or "",
                    "deviceId": device.device_id,
                    "deviceSNProfile": device.device_sn_profile or "",
                }
            )
        response = self._send_request(
            method=method,
            url=f"https://api2.mina.mi.com{path}",
            params=request_payload if method == "GET" else None,
            content=_encode_query(request_payload) if method == "POST" else None,
            headers=headers,
            cookies=cookies,
            service="mina",
        )
        payload = response.json()
        if payload.get("code") != 0:
            raise XiaomiServiceError(f"MiNA 调用失败: {payload}")
        return payload.get("data")

    def _send_request(
        self,
        *,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        content: str | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        service: Literal["mina", "miot"],
        _allow_retry: bool = True,
    ) -> httpx.Response:
        try:
            response = httpx.request(
                method=method,
                url=url,
                params=params,
                content=content,
                headers=headers,
                cookies=cookies,
                timeout=self._config.request_timeout_ms / 1000,
            )
        except httpx.HTTPError as exc:
            raise XiaomiServiceError(f"请求小米云失败: {exc}") from exc
        self._trace("mina request finished", method=method, url=url, status=response.status_code)
        if response.status_code == 401:
            if not _allow_retry:
                raise XiaomiUnauthorizedError()
            self._trace("mina request unauthorized, relogin once", method=method, url=url)
            account = self._authenticator.get_account(service=service, relogin=True)
            refreshed_cookies = dict(cookies or {})
            refreshed_cookies["userId"] = account.user_id
            refreshed_cookies["serviceToken"] = account.service_token or ""
            return self._send_request(
                method=method,
                url=url,
                params=params,
                content=content,
                headers=headers,
                cookies=refreshed_cookies,
                service=service,
                _allow_retry=False,
            )
        response.raise_for_status()
        return response

    def _trace(self, message: str, **context: object) -> None:
        if not self._config.enable_trace:
            return
        if context:
            details = " ".join(f"{key}={value}" for key, value in context.items())
            logger.info("[migpt-mina] %s %s", message, details)
            return
        logger.info("[migpt-mina] %s", message)


class MiIOTClient:
    def __init__(
        self,
        *,
        config: MiGPTXiaoAiSpeakerConfig,
        authenticator: XiaomiAccountAuthenticator,
    ) -> None:
        self._config = config
        self._authenticator = authenticator

    def get_devices(self, *, get_virtual_model: bool = False, get_huami_devices: int = 0) -> list[XiaomiMiotDevice]:
        result = self._call(
            method="POST",
            path="/home/device_list",
            data={"getVirtualModel": get_virtual_model, "getHuamiDevices": get_huami_devices},
        )
        raw_devices = result.get("list") if isinstance(result, dict) else None
        if not isinstance(raw_devices, list):
            raise XiaomiServiceError("MIoT 设备列表格式不合法")
        devices = [XiaomiMiotDevice.model_validate(item) for item in raw_devices]
        self._trace("loaded miot devices", count=len(devices))
        return devices

    def get_property(self, *, did: str, siid: int, piid: int) -> Any:
        result = self._call(
            method="POST",
            path="/miotspec/prop/get",
            data={"params": [{"did": did, "siid": siid, "piid": piid}], "datasource": 2},
        )
        if not isinstance(result, list) or not result:
            return None
        item = result[0]
        return item.get("value") if isinstance(item, dict) else None

    def do_action(self, *, did: str, siid: int, aiid: int, args: list[Any] | None = None) -> dict[str, Any]:
        result = self._call(
            method="POST",
            path="/miotspec/action",
            data={"params": {"did": did, "siid": siid, "aiid": aiid, "in": list(args or [])}, "datasource": 2},
        )
        self._trace("miot action finished", did=did, siid=siid, aiid=aiid)
        return result if isinstance(result, dict) else {}

    def _call(self, *, method: str, path: str, data: dict[str, Any]) -> Any:
        account = self._authenticator.get_account(service="miot")
        if not account.pass_payload or not account.pass_payload.ssecurity:
            raise XiaomiAuthError("缺少 MIoT 登录安全凭证")
        encoded_payload = _encode_miot_payload(method, path, data, account.pass_payload.ssecurity)
        cookies = {
            "countryCode": self._config.country_code,
            "locale": self._config.locale,
            "timezone": self._config.timezone,
            "timezone_id": self._config.timezone_id,
            "userId": account.user_id,
            "cUserId": account.pass_payload.c_user_id or "",
            "PassportDeviceId": account.device_id,
            "serviceToken": account.service_token or "",
            "yetAnotherServiceToken": account.service_token or "",
        }
        headers = {
            "User-Agent": "MICO/AndroidApp/@SHIP.TO.2A2FE0D7@/2.4.40",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "miot-accept-encoding": "GZIP",
            "miot-encrypt-algorithm": "ENCRYPT-RC4",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        response = self._send_request(
            method=method,
            url=f"https://api.io.mi.com/app{path}",
            params=encoded_payload if method == "GET" else None,
            content=_encode_query(encoded_payload) if method == "POST" else None,
            headers=headers,
            cookies=cookies,
            _allow_retry=True,
        )
        if not response.text:
            raise XiaomiServiceError("MIoT 返回空响应")
        decoded = _decode_miot_payload(
            account.pass_payload.ssecurity,
            encoded_payload["_nonce"],
            response.text,
            gzip_enabled=response.headers.get("miot-content-encoding", "").upper() == "GZIP",
        )
        return decoded.get("result")

    def _send_request(
        self,
        *,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        content: str | None,
        headers: dict[str, str],
        cookies: dict[str, str],
        _allow_retry: bool,
    ) -> httpx.Response:
        try:
            response = httpx.request(
                method=method,
                url=url,
                params=params,
                content=content,
                headers=headers,
                cookies=cookies,
                timeout=self._config.request_timeout_ms / 1000,
            )
        except httpx.HTTPError as exc:
            raise XiaomiServiceError(f"请求 MIoT 失败: {exc}") from exc
        self._trace("miot request finished", method=method, url=url, status=response.status_code)
        if response.status_code == 401:
            if not _allow_retry:
                raise XiaomiUnauthorizedError()
            self._trace("miot request unauthorized, relogin once", method=method, url=url)
            refreshed = self._authenticator.get_account(service="miot", relogin=True)
            cookies["userId"] = refreshed.user_id
            cookies["cUserId"] = refreshed.pass_payload.c_user_id if refreshed.pass_payload else ""
            cookies["PassportDeviceId"] = refreshed.device_id
            cookies["serviceToken"] = refreshed.service_token or ""
            cookies["yetAnotherServiceToken"] = refreshed.service_token or ""
            return self._send_request(
                method=method,
                url=url,
                params=params,
                content=content,
                headers=headers,
                cookies=cookies,
                _allow_retry=False,
            )
        response.raise_for_status()
        return response

    def _trace(self, message: str, **context: object) -> None:
        if not self._config.enable_trace:
            return
        if context:
            details = " ".join(f"{key}={value}" for key, value in context.items())
            logger.info("[migpt-miot] %s %s", message, details)
            return
        logger.info("[migpt-miot] %s", message)


class XiaomiCloudServiceFactory:
    def __init__(self, config: MiGPTXiaoAiSpeakerConfig) -> None:
        self._config = config
        self._authenticator = build_authenticator(config)

    @property
    def authenticator(self) -> XiaomiAccountAuthenticator:
        return self._authenticator

    def create_mina_client(self) -> MiNAClient:
        return MiNAClient(config=self._config, authenticator=self._authenticator)

    def create_miot_client(self) -> MiIOTClient:
        return MiIOTClient(config=self._config, authenticator=self._authenticator)
