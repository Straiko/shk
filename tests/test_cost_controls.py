"""Regression tests for OCR cost controls: barcode gating, cache, quota, and buttons."""

import io
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from config import Config
from handlers import photo as photo_handler
from utils import db
from utils.rate_limiter import RateLimiter


def _make_jpeg_bytes(color: str = "white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=color).save(buf, format="JPEG")
    return buf.getvalue()


def _make_bot_mock(image_bytes: bytes) -> MagicMock:
    bot = MagicMock()
    registered_message_handlers = []
    registered_callback_handlers = []

    def message_handler(**kwargs):
        def decorator(fn):
            registered_message_handlers.append(fn)
            return fn
        return decorator

    def callback_query_handler(**kwargs):
        def decorator(fn):
            registered_callback_handlers.append((kwargs["func"], fn))
            return fn
        return decorator

    bot.message_handler.side_effect = message_handler
    bot.callback_query_handler.side_effect = callback_query_handler
    bot.get_file.return_value = SimpleNamespace(file_size=len(image_bytes), file_path="photos/test.jpg")
    bot.download_file.return_value = image_bytes
    bot._test_message_handlers = registered_message_handlers
    bot._test_callback_handlers = registered_callback_handlers
    return bot


def _make_photo_message(user_id: int = 1001, file_id: str = "file_1") -> SimpleNamespace:
    return SimpleNamespace(
        content_type="photo",
        chat=SimpleNamespace(id=500),
        from_user=SimpleNamespace(id=user_id, username="tester", first_name="Test", last_name="User"),
        photo=[SimpleNamespace(file_id=file_id, file_size=1024)],
    )


def _setup_env(monkeypatch, tmp_path, *, daily_ocr_limit: int = 100, admin_user_id: int | None = None):
    db_file = tmp_path / "test_bot.db"
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    db.init_db()
    photo_handler._PHOTO_CTX_CACHE.clear()
    photo_handler._LONG_CODE_CACHE.clear()
    monkeypatch.setattr(photo_handler, "check_and_block", lambda bot, msg: False)
    monkeypatch.setattr(photo_handler, "is_subscribed", lambda bot, uid: True)
    monkeypatch.setattr(photo_handler, "send_barcode_image", MagicMock())
    return Config(
        bot_token="test-token",
        yandex_api_key="AQVN_test",
        daily_ocr_limit=daily_ocr_limit,
        admin_user_id=admin_user_id,
    )


def test_barcode_found_skips_paid_ocr_and_adds_ocr_button(monkeypatch, tmp_path):
    """When local barcode scan succeeds, paid OCR must NOT be called automatically."""
    img_bytes = _make_jpeg_bytes()
    config = _setup_env(monkeypatch, tmp_path)
    bot = _make_bot_mock(img_bytes)

    monkeypatch.setattr(
        photo_handler,
        "scan_barcodes",
        lambda img: [SimpleNamespace(text="4601234567890")],
    )
    ocr_mock = MagicMock(return_value=(["ii999"], "page", 1))
    monkeypatch.setattr(photo_handler, "scan_text_ocr_with_meta", ocr_mock)

    photo_handler.register(bot, config, RateLimiter(interval_seconds=0))
    handle_photo = bot._test_message_handlers[0]
    handle_photo(_make_photo_message())

    ocr_mock.assert_not_called()
    assert db.get_daily_ocr_count(1001) == 0
    _, kwargs = bot.reply_to.call_args
    markup = kwargs["reply_markup"]
    callbacks = [btn.callback_data for row in markup.keyboard for btn in row]
    assert any(cb.startswith("ocr_run:") for cb in callbacks)


def test_ocr_result_is_cached_by_image_hash(monkeypatch, tmp_path):
    """Identical photo bytes must hit SQLite cache on repeat and avoid a second OCR charge."""
    img_bytes = _make_jpeg_bytes("blue")
    config = _setup_env(monkeypatch, tmp_path)
    bot = _make_bot_mock(img_bytes)

    monkeypatch.setattr(photo_handler, "scan_barcodes", lambda img: [])
    ocr_mock = MagicMock(return_value=(["ii15370898457"], "page", 1))
    monkeypatch.setattr(photo_handler, "scan_text_ocr_with_meta", ocr_mock)

    photo_handler.register(bot, config, RateLimiter(interval_seconds=0))
    handle_photo = bot._test_message_handlers[0]

    handle_photo(_make_photo_message(user_id=1001, file_id="file_a"))
    handle_photo(_make_photo_message(user_id=2002, file_id="file_b"))

    assert ocr_mock.call_count == 1
    assert db.get_daily_ocr_count(1001) == 1
    assert db.get_daily_ocr_count(2002) == 0


def test_daily_ocr_quota_blocks_non_admin_after_limit(monkeypatch, tmp_path):
    """Per-user daily OCR limit stops extra paid calls while admin remains exempt."""
    img_bytes_1 = _make_jpeg_bytes("red")
    img_bytes_2 = _make_jpeg_bytes("green")
    config = _setup_env(monkeypatch, tmp_path, daily_ocr_limit=1, admin_user_id=9999)
    bot = _make_bot_mock(img_bytes_1)

    monkeypatch.setattr(photo_handler, "scan_barcodes", lambda img: [])
    ocr_mock = MagicMock(return_value=(["ii111222333"], "page", 1))
    monkeypatch.setattr(photo_handler, "scan_text_ocr_with_meta", ocr_mock)

    photo_handler.register(bot, config, RateLimiter(interval_seconds=0))
    handle_photo = bot._test_message_handlers[0]

    # First OCR call allowed
    handle_photo(_make_photo_message(user_id=1001, file_id="file_1"))
    assert ocr_mock.call_count == 1

    # Second distinct photo for same non-admin user blocked by quota
    bot.get_file.return_value = SimpleNamespace(file_size=len(img_bytes_2), file_path="photos/test2.jpg")
    bot.download_file.return_value = img_bytes_2
    handle_photo(_make_photo_message(user_id=1001, file_id="file_2"))
    assert ocr_mock.call_count == 1
    assert "лимит OCR" in bot.reply_to.call_args[0][1]

    # Admin user bypasses daily limit
    handle_photo(_make_photo_message(user_id=9999, file_id="file_3"))
    assert ocr_mock.call_count == 2


def test_page_only_mode_omits_handwritten_button_and_fallback(monkeypatch, tmp_path):
    """Photo OCR runs page model without handwritten fallback or clarification button."""
    img_bytes = _make_jpeg_bytes("yellow")
    config = _setup_env(monkeypatch, tmp_path)
    bot = _make_bot_mock(img_bytes)

    monkeypatch.setattr(photo_handler, "scan_barcodes", lambda img: [])
    call_log = []

    def fake_ocr(path, key, model=None, allow_handwritten_fallback=False):
        call_log.append((model, allow_handwritten_fallback))
        return ["ii15370898457"], "page", 1

    monkeypatch.setattr(photo_handler, "scan_text_ocr_with_meta", fake_ocr)

    photo_handler.register(bot, config, RateLimiter(interval_seconds=0))
    handle_photo = bot._test_message_handlers[0]
    handle_photo(_make_photo_message(user_id=1001, file_id="file_hd"))

    assert call_log == [("page", False)]
    assert bot.reply_to.call_args[1]["reply_markup"] is None


def test_legacy_ocr_hd_button_is_disabled_without_api_call(monkeypatch, tmp_path):
    """Clicking an old ocr_hd button from history does not trigger any paid OCR call."""
    img_bytes = _make_jpeg_bytes("orange")
    config = _setup_env(monkeypatch, tmp_path)
    bot = _make_bot_mock(img_bytes)
    ocr_mock = MagicMock()
    monkeypatch.setattr(photo_handler, "scan_text_ocr_with_meta", ocr_mock)

    photo_handler.register(bot, config, RateLimiter(interval_seconds=0))
    ocr_cb_handler = next(
        fn for pred, fn in bot._test_callback_handlers if pred(SimpleNamespace(data="ocr_hd:old123"))
    )
    ocr_cb_handler(
        SimpleNamespace(
            id="cb_legacy",
            data="ocr_hd:old123",
            from_user=SimpleNamespace(id=1001, username="tester", first_name="Test", last_name="User"),
            message=SimpleNamespace(chat=SimpleNamespace(id=500), message_id=77, reply_markup=None),
        )
    )

    ocr_mock.assert_not_called()
    assert "отключено" in bot.answer_callback_query.call_args[0][1]


def test_ocr_run_button_merges_barcode_and_ocr_codes(monkeypatch, tmp_path):
    """Clicking 'ocr_run:' after a barcode scan runs OCR on demand and merges codes."""
    img_bytes = _make_jpeg_bytes("purple")
    config = _setup_env(monkeypatch, tmp_path)
    bot = _make_bot_mock(img_bytes)

    monkeypatch.setattr(
        photo_handler,
        "scan_barcodes",
        lambda img: [SimpleNamespace(text="4601234567890")],
    )
    ocr_mock = MagicMock(return_value=(["ii15370898457"], "page", 1))
    monkeypatch.setattr(photo_handler, "scan_text_ocr_with_meta", ocr_mock)

    photo_handler.register(bot, config, RateLimiter(interval_seconds=0))
    handle_photo = bot._test_message_handlers[0]
    handle_photo(_make_photo_message(user_id=1001, file_id="file_run"))

    ocr_mock.assert_not_called()
    markup = bot.reply_to.call_args[1]["reply_markup"]
    run_cb = next(
        btn.callback_data
        for row in markup.keyboard
        for btn in row
        if btn.callback_data.startswith("ocr_run:")
    )

    ocr_cb_handler = next(
        fn for pred, fn in bot._test_callback_handlers if pred(SimpleNamespace(data=run_cb))
    )
    call = SimpleNamespace(
        id="cb_run",
        data=run_cb,
        from_user=SimpleNamespace(id=1001, username="tester", first_name="Test", last_name="User"),
        message=SimpleNamespace(chat=SimpleNamespace(id=500), message_id=88, reply_to_message=None),
    )
    ocr_cb_handler(call)

    ocr_mock.assert_called_once()
    edited_text, _, _ = bot.edit_message_text.call_args[0]
    assert "4601234567890" in edited_text
    assert "ii15370898457" in edited_text
    edited_markup = bot.edit_message_text.call_args[1]["reply_markup"]
    callbacks = [btn.callback_data for row in edited_markup.keyboard for btn in row]
    assert "gen_bc:4601234567890" in callbacks
    assert "gen_bc:ii15370898457" in callbacks
    assert not any(cb.startswith("ocr_hd:") for cb in callbacks)
