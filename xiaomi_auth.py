from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import MiGPTXiaoAiSpeakerConfig


LOGIN_BASE_URL = "https://account.xiaomi.com/pass"
logger = logging.getLogger(__name__)
DEFAULT_LOGIN_HEADERS = {
    "Accept-Encoding": "gzip, deflate",
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": (
        "Dalvik/2.1.0 (Linux; U; Android 10; RMX2111 Build/QP1A.190711.020) "
        "APP/xiaomi.mico APPV/2004040 MK/Uk1YMjExMQ== "
        "PassportSDK/3.8.3 passport-ui/3.8.3"
    ),
}


class XiaomiAuthError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "xiaomi_auth_failed") -> None:
        super().__init__(message)
        self.error_code = error_code


class XiaomiRiskControlError(XiaomiAuthError):
    def __init__(self, message: str, *, verification_url: str | None = None) -> None:
        super().__init__(message, error_code="xiaomi_risk_controlled")
        self.verification_url = verification_url


class XiaomiPassPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    qs: str | None = None
    sign: str | None = Field(default=None, alias="_sign")
    callback: str | None = None
    location: str | None = None
    ssecurity: str | None = None
    pass_token: str | None = Field(default=None, alias="passToken")
    nonce: str | None = None
    user_id: str | None = Field(default=None, alias="userId")
    c_user_id: str | None = Field(default=None, alias="cUserId")
    psecurity: str | None = None
    notification_url: str | None = Field(default=None, alias="notificationUrl")
    captcha_url: str | None = Field(default=None, alias="captchaUrl")
    code: int | None = None

    @field_validator(
        "qs",
        "sign",
        "callback",
        "location",
        "ssecurity",
        "pass_token",
        "nonce",
        "user_id",
        "c_user_id",
        "psecurity",
        "notification_url",
        "captcha_url",
        mode="before",
    )
    @classmethod
    def normalize_optional_scalar_text(cls, value: Any) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None


class XiaomiServiceAccount(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    sid: Literal["micoapi", "xiaomiio"]
    device_id: str = Field(alias="deviceId")
    user_id: str = Field(alias="userId")
    password: str | None = None
    service_token: str | None = Field(default=None, alias="serviceToken")
    pass_payload: XiaomiPassPayload | None = Field(default=None, alias="pass")

    @field_validator("device_id", "user_id")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("字段不能为空")
        return normalized

    @field_validator("password")
    @classmethod
    def validate_optional_password(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    def to_cache_payload(self) -> dict[str, object]:
        payload = self.model_dump(by_alias=True, mode="json")
        payload.pop("password", None)
        return payload


class XiaomiSessionStore:
    """把登录态缓存到插件目录，避免每次都重新登录。"""

    def __init__(self, *, cache_path: Path | None = None) -> None:
        self._cache_path = cache_path or (Path(__file__).resolve().parent / ".runtime" / "xiaomi_sessions.json")

    def load(self, *, sid: str, user_id: str, password: str | None) -> XiaomiServiceAccount | None:
        store = self._read_store()
        payload = store.get(self._build_key(sid=sid, user_id=user_id))
        if not isinstance(payload, dict):
            return None
        payload["password"] = password
        try:
            return XiaomiServiceAccount.model_validate(payload)
        except Exception:
            return None

    def save(self, account: XiaomiServiceAccount) -> None:
        store = self._read_store()
        store[self._build_key(sid=account.sid, user_id=account.user_id)] = account.to_cache_payload()
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache_path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")

    def _read_store(self) -> dict[str, object]:
        if not self._cache_path.exists():
            return {}
        try:
            payload = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _build_key(*, sid: str, user_id: str) -> str:
        return f"{sid}:{user_id.strip()}"


class XiaomiAccountAuthenticator:
    def __init__(
        self,
        config: MiGPTXiaoAiSpeakerConfig,
        *,
        session_store: XiaomiSessionStore | None = None,
    ) -> None:
        self._config = config
        self._session_store = session_store or XiaomiSessionStore()

    def get_account(
        self,
        *,
        service: Literal["mina", "miot"],
        relogin: bool = False,
    ) -> XiaomiServiceAccount:
        sid = "micoapi" if service == "mina" else "xiaomiio"
        cached = self._session_store.load(
            sid=sid,
            user_id=self._config.xiaomi_user_id,
            password=self._config.password,
        )
        if not relogin and cached and cached.service_token and cached.pass_payload and cached.pass_payload.ssecurity:
            self._trace("reuse cached xiaomi session", service=service, sid=sid)
            return cached

        configured_password = self._config.password
        imported_pass_token = self._config.normalized_pass_token
        cached_pass_token = self._extract_cached_pass_token(cached)
        seed_pass_token = imported_pass_token or cached_pass_token
        if not configured_password and not seed_pass_token:
            raise XiaomiAuthError("请先在表单里导入浏览器 passToken，或填写密码作为兜底。")

        self._trace(
            "build fresh xiaomi session",
            service=service,
            sid=sid,
            relogin=relogin,
            use_pass_token=bool(seed_pass_token),
            use_password=bool(configured_password),
        )

        seed_device_id = cached.device_id if cached and cached.device_id else f"android_{uuid4().hex}"
        if seed_pass_token:
            try:
                account = self._login(
                    XiaomiServiceAccount(
                        sid=sid,
                        deviceId=seed_device_id,
                        userId=self._config.xiaomi_user_id,
                        password=configured_password,
                        pass_payload=XiaomiPassPayload(passToken=seed_pass_token),
                    ),
                    service=service,
                )
                self._session_store.save(account)
                return account
            except XiaomiRiskControlError:
                if not configured_password:
                    raise
                self._trace("imported passToken still requires password fallback", service=service, sid=sid)
            except XiaomiAuthError:
                if not configured_password:
                    raise
                self._trace("imported passToken failed, fallback to password login", service=service, sid=sid)

        if not configured_password:
            raise XiaomiAuthError("导入的 passToken 已失效，请重新从已登录浏览器导入。")

        account = self._login(
            XiaomiServiceAccount(
                sid=sid,
                deviceId=seed_device_id,
                userId=self._config.xiaomi_user_id,
                password=configured_password,
            ),
            service=service,
        )
        self._session_store.save(account)
        return account

    def _login(
        self,
        account: XiaomiServiceAccount,
        *,
        service: Literal["mina", "miot"],
    ) -> XiaomiServiceAccount:
        self._trace("start xiaomi login", sid=account.sid, user_id=account.user_id)
        pass_payload = self._request_service_login(account)
        return self._complete_login(account, pass_payload, service=service)

    def _request_service_login(self, account: XiaomiServiceAccount) -> XiaomiPassPayload:
        cookies = self._build_login_cookies(account)
        params = {"sid": account.sid, "_json": "true", "_locale": "zh_CN"}
        response = self._request("GET", f"{LOGIN_BASE_URL}/serviceLogin", params=params, cookies=cookies)
        pass_payload = self._parse_pass_payload(response.text)
        self._trace("xiaomi serviceLogin parsed", sid=account.sid, code=pass_payload.code)
        return pass_payload

    def _complete_login(
        self,
        account: XiaomiServiceAccount,
        pass_payload: XiaomiPassPayload,
        *,
        service: Literal["mina", "miot"],
    ) -> XiaomiServiceAccount:
        current_pass_payload = pass_payload
        if current_pass_payload.code != 0:
            verification_url = _resolve_verification_url(current_pass_payload)
            if verification_url:
                raise self._build_risk_control_error(
                    account=account,
                    service=service,
                    pass_payload=current_pass_payload,
                )
            if not current_pass_payload.qs or not current_pass_payload.sign or not current_pass_payload.callback:
                raise XiaomiAuthError("小米账号登录初始化失败。")
            if not self._can_use_password_login(account):
                raise XiaomiAuthError("导入的 passToken 已失效，请重新从已登录浏览器导入，或填写密码作为兜底。")

            assert account.password is not None
            auth_data = {
                "_json": "true",
                "qs": current_pass_payload.qs,
                "sid": account.sid,
                "_sign": current_pass_payload.sign,
                "callback": current_pass_payload.callback,
                "user": account.user_id,
                "hash": hashlib.md5(account.password.encode("utf-8")).hexdigest().upper(),
            }
            response = self._request(
                "POST",
                f"{LOGIN_BASE_URL}/serviceLoginAuth2",
                content=_encode_query(auth_data),
                cookies=self._build_login_cookies(account),
            )
            current_pass_payload = self._parse_pass_payload(response.text)
            self._trace("xiaomi serviceLoginAuth2 parsed", sid=account.sid, code=current_pass_payload.code)

        if (
            not current_pass_payload.location
            or not current_pass_payload.nonce
            or not current_pass_payload.pass_token
            or not current_pass_payload.ssecurity
        ):
            verification_url = _resolve_verification_url(current_pass_payload)
            if verification_url:
                raise self._build_risk_control_error(
                    account=account,
                    service=service,
                    pass_payload=current_pass_payload,
                )
            raise XiaomiAuthError("小米账号登录失败，未拿到有效的 location/nonce/serviceToken。")

        service_token = self._get_service_token(current_pass_payload)
        self._trace("xiaomi login succeeded", sid=account.sid, user_id=account.user_id)
        return XiaomiServiceAccount(
            sid=account.sid,
            deviceId=account.device_id,
            userId=account.user_id,
            password=account.password,
            serviceToken=service_token,
            pass_payload=current_pass_payload,
        )

    def _build_risk_control_error(
        self,
        *,
        account: XiaomiServiceAccount,
        service: Literal["mina", "miot"],
        pass_payload: XiaomiPassPayload,
    ) -> XiaomiRiskControlError:
        del account, service
        verification_url = _resolve_verification_url(pass_payload)
        return XiaomiRiskControlError(
            f"小米账号触发安全验证，请先在浏览器完成授权：{verification_url or ''}",
            verification_url=verification_url,
        )

    def _get_service_token(self, pass_payload: XiaomiPassPayload) -> str:
        assert pass_payload.location is not None
        assert pass_payload.nonce is not None
        assert pass_payload.ssecurity is not None

        client_sign = _sha1_base64(f"nonce={pass_payload.nonce}&{pass_payload.ssecurity}")
        response = self._request(
            "GET",
            f"{pass_payload.location}&clientSign={quote(client_sign, safe='')}",
        )
        service_token = response.cookies.get("serviceToken")
        if service_token:
            self._trace("xiaomi serviceToken acquired")
            return service_token.strip()
        raise XiaomiAuthError("获取小米 serviceToken 失败。")

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        content: str | None = None,
        cookies: dict[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> httpx.Response:
        try:
            response = httpx.request(
                method=method,
                url=url,
                params=params,
                content=content,
                headers=dict(DEFAULT_LOGIN_HEADERS),
                cookies=cookies,
                timeout=self._config.request_timeout_ms / 1000,
                follow_redirects=follow_redirects,
            )
        except httpx.HTTPError as exc:
            raise XiaomiAuthError(f"访问小米登录接口失败: {exc}") from exc
        self._trace(
            "xiaomi auth request finished",
            method=method,
            url=url,
            status=response.status_code,
        )
        return response

    @staticmethod
    def _parse_pass_payload(raw_text: str) -> XiaomiPassPayload:
        sanitized = raw_text.replace("&&&START&&&", "").strip()
        try:
            payload = json.loads(sanitized)
        except json.JSONDecodeError as exc:
            raise XiaomiAuthError(f"解析小米登录响应失败: {exc}") from exc
        return XiaomiPassPayload.model_validate(payload)

    @staticmethod
    def _build_login_cookies(account: XiaomiServiceAccount) -> dict[str, str]:
        cookies = {
            "userId": account.user_id,
            "deviceId": account.device_id,
        }
        if account.pass_payload and account.pass_payload.pass_token:
            cookies["passToken"] = account.pass_payload.pass_token
        return cookies

    @staticmethod
    def _extract_cached_pass_token(account: XiaomiServiceAccount | None) -> str | None:
        if account is None or account.pass_payload is None or account.pass_payload.pass_token is None:
            return None
        normalized = account.pass_payload.pass_token.strip()
        return normalized or None

    @staticmethod
    def _can_use_password_login(account: XiaomiServiceAccount) -> bool:
        password = account.password
        if password is None:
            return False
        return bool(password.strip())

    def _trace(self, message: str, **context: object) -> None:
        if not self._config.enable_trace:
            return
        if context:
            details = " ".join(f"{key}={value}" for key, value in context.items())
            logger.info("[migpt-auth] %s %s", message, details)
            return
        logger.info("[migpt-auth] %s", message)


def build_authenticator(config: MiGPTXiaoAiSpeakerConfig) -> XiaomiAccountAuthenticator:
    return XiaomiAccountAuthenticator(config)


def _encode_query(data: dict[str, object]) -> str:
    return "&".join(
        f"{quote(str(key), safe='')}={quote('' if value is None else str(value), safe='')}"
        for key, value in data.items()
    )


def _sha1_base64(value: str) -> str:
    digest = hashlib.sha1(value.encode("utf-8")).digest()
    return base64.b64encode(digest).decode("utf-8")


def _resolve_verification_url(pass_payload: XiaomiPassPayload) -> str | None:
    for candidate in (
        pass_payload.notification_url,
        pass_payload.captcha_url,
        pass_payload.location,
    ):
        normalized = (candidate or "").strip()
        if not normalized:
            continue
        if normalized.startswith("http://") or normalized.startswith("https://"):
            return normalized
    return None
