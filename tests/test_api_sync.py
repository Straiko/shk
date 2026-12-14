"""Tests for the mobile-app HTTP API and the shared account/sync database layer."""

import sqlite3
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from api import server as api_server
from api.server import create_api_app
from config import Config
from utils import db


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "api_test.db"))
    db.init_db()
    config = Config(bot_token="test-token", yandex_api_key="AQVN_test", daily_ocr_limit=2)
    return TestClient(create_api_app(config))


def _register(client: TestClient, username: str = "worker1") -> dict:
    response = client.post("/api/auth/register", json={"username": username, "password": "secret123"})
    assert response.status_code == 200, response.text
    return response.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_register_login_me_flow(client):
    registered = _register(client)
    assert registered["account"]["effective_user_id"] < 0

    duplicate = client.post("/api/auth/register", json={"username": "worker1", "password": "secret123"})
    assert duplicate.status_code == 409

    bad_login = client.post("/api/auth/login", json={"username": "worker1", "password": "wrong-pass"})
    assert bad_login.status_code == 401

    login = client.post("/api/auth/login", json={"username": "worker1", "password": "secret123"})
    assert login.status_code == 200
    token = login.json()["token"]

    me = client.get("/api/auth/me", headers=_auth(token))
    assert me.status_code == 200
    assert me.json()["account"]["username"] == "worker1"

    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/me", headers=_auth("bogus")).status_code == 401


def test_register_rejects_bad_username(client):
    response = client.post("/api/auth/register", json={"username": "a b", "password": "secret123"})
    assert response.status_code == 400


def test_sync_is_idempotent_and_returns_server_events(client):
    token = _register(client)["token"]
    payload = {
        "events": [
            {"client_event_id": "evt-1", "action": "scan", "details": "4601234567890"},
            {"client_event_id": "evt-2", "action": "barcode_generate", "details": "ABC123"},
        ]
    }
    first = client.post("/api/sync", json=payload, headers=_auth(token))
    assert first.status_code == 200
    assert first.json()["synced_ids"] == ["evt-1", "evt-2"]

    second = client.post("/api/sync", json=payload, headers=_auth(token))
    assert second.status_code == 200
    assert len(second.json()["server_events"]) == 2

    with sqlite3.connect(db.DB_PATH) as conn:
        count = conn.execute("SELECT COUNT(*) FROM activity WHERE client_event_id IN ('evt-1','evt-2')").fetchone()[0]
    assert count == 2


def test_link_telegram_merges_history_with_bot_activity(client):
    token = _register(client)["token"]
    client.post(
        "/api/sync",
        json={"events": [{"client_event_id": "evt-a", "action": "scan", "details": "111"}]},
        headers=_auth(token),
    )

    telegram_user = MagicMock(id=777, username="tg", first_name="Tg", last_name=None)
    db.log_activity(telegram_user, "barcode_generate", "from telegram")

    code = db.create_telegram_link_code(777)
    wrong = client.post("/api/auth/link-telegram", json={"code": "000000"}, headers=_auth(token))
    assert wrong.status_code == 400

    linked = client.post("/api/auth/link-telegram", json={"code": code}, headers=_auth(token))
    assert linked.status_code == 200
    assert linked.json()["telegram_user_id"] == 777

    # Code is single-use.
    again = client.post("/api/auth/link-telegram", json={"code": code}, headers=_auth(token))
    assert again.status_code == 400

    synced = client.post("/api/sync", json={"events": []}, headers=_auth(token)).json()
    details = {event["details"] for event in synced["server_events"]}
    assert {"111", "from telegram"} <= details


def test_ocr_uses_cache_quota_and_logs_activity(client, monkeypatch):
    token = _register(client)["token"]
    ocr_mock = MagicMock(return_value=(["ii123456789"], "page", 1))
    monkeypatch.setattr(api_server, "scan_text_ocr_with_meta", ocr_mock)

    def upload(content: bytes, event_id: str):
        return client.post(
            "/api/ocr",
            headers=_auth(token),
            files={"file": ("p.jpg", content, "image/jpeg")},
            data={"client_event_id": event_id},
        )

    first = upload(b"image-one", "ocr-1").json()
    assert first["codes"] == ["ii123456789"]
    assert first["from_cache"] is False

    repeat = upload(b"image-one", "ocr-2").json()
    assert repeat["from_cache"] is True
    assert ocr_mock.call_count == 1

    upload(b"image-two", "ocr-3")
    assert ocr_mock.call_count == 2

    # Daily limit is 2 paid calls, so a third distinct image is refused.
    blocked = upload(b"image-three", "ocr-4").json()
    assert blocked["quota_exceeded"] is True
    assert ocr_mock.call_count == 2

    events = client.post("/api/sync", json={"events": []}, headers=_auth(token)).json()["server_events"]
    assert any(event["client_event_id"] == "ocr-1" and event["action"] == "ocr" for event in events)


def test_ocr_requires_auth(client):
    response = client.post("/api/ocr", files={"file": ("p.jpg", b"x", "image/jpeg")})
    assert response.status_code == 401


def test_guest_device_id_invalid_or_missing(client):
    bad = client.post("/api/sync", json={"events": []}, headers={"X-Device-Id": "bad!"})
    assert bad.status_code == 400
    missing = client.post("/api/sync", json={"events": []})
    assert missing.status_code == 401


def test_guest_sync_ocr_and_telegram_link(client, monkeypatch):
    guest_headers = {"X-Device-Id": "dev-abc123456789"}

    # Sync works without registration or login, and is idempotent.
    payload = {
        "events": [{"client_event_id": "g-evt-1", "action": "scan", "details": "4600001"}]
    }
    first = client.post("/api/sync", json=payload, headers=guest_headers)
    assert first.status_code == 200
    assert first.json()["synced_ids"] == ["g-evt-1"]

    repeat = client.post("/api/sync", json=payload, headers=guest_headers)
    assert repeat.status_code == 200
    assert len(repeat.json()["server_events"]) == 1

    # Merging extra OCR codes into the same client_event_id updates details without duplicating.
    merged_payload = {
        "events": [{"client_event_id": "g-evt-1", "action": "photo_scan", "details": "4600001, B, C"}]
    }
    merged = client.post("/api/sync", json=merged_payload, headers=guest_headers)
    assert merged.status_code == 200
    assert len(merged.json()["server_events"]) == 1
    assert merged.json()["server_events"][0]["details"] == "4600001, B, C"

    # OCR works as guest and respects cache/quota.
    ocr_mock = MagicMock(return_value=(["ii987654321"], "page", 1))
    monkeypatch.setattr(api_server, "scan_text_ocr_with_meta", ocr_mock)
    ocr_resp = client.post(
        "/api/ocr",
        headers=guest_headers,
        files={"file": ("p.jpg", b"guest-img", "image/jpeg")},
        data={"client_event_id": "g-ocr-1"},
    )
    assert ocr_resp.status_code == 200
    assert ocr_resp.json()["codes"] == ["ii987654321"]
    assert ocr_mock.call_count == 1

    # Guest account gets a numbered mobile label and is excluded from Telegram broadcasts.
    me = client.get("/api/auth/me", headers=guest_headers)
    assert me.status_code == 200
    guest_acc = me.json()["account"]
    expected_label = f"Приложение #{guest_acc['id']}"
    assert guest_acc["display_name"] == expected_label
    assert any(u["user_id"] == -guest_acc["id"] and u["first_name"] == expected_label for u in db.get_users())
    assert -guest_acc["id"] not in db.get_all_user_ids()
    assert client.post("/api/auth/login", json={"username": guest_acc["username"], "password": "secret123"}).status_code == 401

    # Guest account can link Telegram via /link code and receive Telegram history.
    tg_user = MagicMock(id=888, username="tg_guest", first_name="Tg", last_name=None)
    db.log_activity(tg_user, "barcode_generate", "tg guest item")
    code = db.create_telegram_link_code(888)
    linked = client.post("/api/auth/link-telegram", json={"code": code}, headers=guest_headers)
    assert linked.status_code == 200
    assert linked.json()["telegram_user_id"] == 888

    synced = client.post("/api/sync", json={"events": []}, headers=guest_headers).json()
    details = {e["details"] for e in synced["server_events"]}
    assert {"4600001, B, C", "tg guest item"} <= details

