"""HTTP API for the mobile app. Shares the SQLite database with the Telegram bot."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Annotated, Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from config import Config
from services.ocr import scan_text_ocr_with_meta
from utils.db import (
    authenticate_app_account,
    get_account_by_token,
    get_cached_ocr,
    get_daily_ocr_count,
    get_or_create_guest_account,
    increment_daily_ocr_count,
    link_account_to_telegram,
    log_app_activity,
    register_app_account,
    save_cached_ocr,
    sync_app_events,
)
from utils.file_manager import temp_image

logger = logging.getLogger(__name__)

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_MAX_EVENTS_PER_SYNC = 500


class Credentials(BaseModel):
    username: str
    password: str = Field(min_length=6, max_length=128)


class LinkRequest(BaseModel):
    code: str = Field(min_length=6, max_length=6)


class AppEvent(BaseModel):
    client_event_id: str = Field(min_length=1, max_length=64)
    action: str = Field(max_length=50)
    details: str = Field(default="", max_length=2000)
    timestamp: str | None = None
    source: str = Field(default="android", max_length=20)


class SyncRequest(BaseModel):
    events: list[AppEvent] = Field(default_factory=list, max_length=_MAX_EVENTS_PER_SYNC)
    since: str | None = None


def _extract_bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing_token")
    return authorization[7:].strip()


def current_account(
    authorization: Annotated[str | None, Header()] = None,
    x_device_id: Annotated[str | None, Header(alias="X-Device-Id")] = None,
) -> dict[str, Any]:
    """Resolve Bearer token or persistent guest X-Device-Id into an account."""
    if authorization is not None:
        token = _extract_bearer(authorization)
        account = get_account_by_token(token)
        if account is None:
            raise HTTPException(status_code=401, detail="invalid_token")
        return account
    if x_device_id is not None:
        device_id = x_device_id.strip()
        if not _DEVICE_ID_RE.match(device_id):
            raise HTTPException(status_code=400, detail="invalid_device_id")
        return get_or_create_guest_account(device_id)
    raise HTTPException(status_code=401, detail="missing_credentials")


def create_api_app(config: Config) -> FastAPI:
    """Build the FastAPI application bound to the given bot configuration."""
    app = FastAPI(title="SHK API", version=config.version)
    # The mobile app is a native client that authenticates with a bearer token (no cookies),
    # so a wildcard origin does not expose cookie-based sessions.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": config.version}

    @app.post("/api/auth/register")
    def register(body: Credentials) -> dict[str, Any]:
        if not _USERNAME_RE.match(body.username):
            raise HTTPException(status_code=400, detail="invalid_username")
        try:
            return register_app_account(body.username, body.password)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="username_taken") from exc

    @app.post("/api/auth/login")
    def login(body: Credentials) -> dict[str, Any]:
        result = authenticate_app_account(body.username, body.password)
        if result is None:
            raise HTTPException(status_code=401, detail="invalid_credentials")
        return result

    @app.get("/api/auth/me")
    def me(account: Annotated[dict[str, Any], Depends(current_account)]) -> dict[str, Any]:
        return {"account": account}

    @app.post("/api/auth/link-telegram")
    def link_telegram(
        body: LinkRequest,
        account: Annotated[dict[str, Any], Depends(current_account)],
    ) -> dict[str, Any]:
        telegram_user_id = link_account_to_telegram(int(account["id"]), body.code)
        if telegram_user_id is None:
            raise HTTPException(status_code=400, detail="invalid_or_expired_code")
        return {"linked": True, "telegram_user_id": telegram_user_id}

    @app.post("/api/sync")
    def sync(
        body: SyncRequest,
        account: Annotated[dict[str, Any], Depends(current_account)],
    ) -> dict[str, Any]:
        events = [event.model_dump() for event in body.events]
        return sync_app_events(account, events, body.since)

    @app.post("/api/ocr")
    def ocr(
        account: Annotated[dict[str, Any], Depends(current_account)],
        file: Annotated[UploadFile, File()],
        client_event_id: Annotated[str | None, Form()] = None,
        handwritten: Annotated[bool, Form()] = False,
    ) -> dict[str, Any]:
        max_bytes = config.max_file_size_mb * 1024 * 1024
        data = file.file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise HTTPException(status_code=413, detail="file_too_large")
        if not data:
            raise HTTPException(status_code=400, detail="empty_file")

        user_id = int(account["effective_user_id"])
        mode = "handwritten" if handwritten else "auto"
        cache_key = f"{hashlib.sha256(data).hexdigest()}:{mode}"

        cached = get_cached_ocr(cache_key)
        if cached is not None:
            codes, used_model = cached
            log_app_activity(account, "ocr", ", ".join(codes), client_event_id)
            return {"codes": codes, "used_model": used_model, "quota_exceeded": False, "from_cache": True}

        is_admin = config.admin_user_id is not None and user_id == config.admin_user_id
        limit_enabled = config.daily_ocr_limit > 0 and not is_admin
        if limit_enabled and get_daily_ocr_count(user_id) >= config.daily_ocr_limit:
            return {"codes": [], "used_model": "", "quota_exceeded": True, "from_cache": False}

        model = "handwritten" if handwritten else config.yandex_ocr_model
        with temp_image(suffix=".jpg") as tmp_path:
            tmp_path.write_bytes(data)
            codes, used_model, api_calls = scan_text_ocr_with_meta(
                str(tmp_path),
                config.yandex_api_key,
                model=model,
                allow_handwritten_fallback=False,
            )

        if api_calls > 0:
            increment_daily_ocr_count(user_id, api_calls)
            if used_model:
                save_cached_ocr(cache_key, codes, used_model)

        log_app_activity(account, "ocr", ", ".join(codes), client_event_id)
        return {"codes": codes, "used_model": used_model, "quota_exceeded": False, "from_cache": False}

    return app
