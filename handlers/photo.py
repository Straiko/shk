"""Обработка фото: сканирование штрих-кодов + OCR."""

import hashlib
import logging
from pathlib import Path
import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from PIL import Image, ImageOps

from config import Config
from services.scanner import scan_barcodes
from services.ocr import scan_text_ocr_with_meta
from handlers.barcode import send_barcode_image
from handlers.subscription_check import check_and_block
from utils.subscription import is_subscribed
from utils.file_manager import temp_image
from utils.rate_limiter import RateLimiter, rate_limit
from utils.db import (
    log_activity,
    get_cached_ocr,
    save_cached_ocr,
    get_daily_ocr_count,
    increment_daily_ocr_count,
)

logger = logging.getLogger(__name__)

# Temporary in-memory cache for long codes (>50 bytes) to respect Telegram's 64-byte callback_data limit
_LONG_CODE_CACHE: dict[str, str] = {}
# Temporary in-memory context for on-demand OCR / handwritten refinement inline buttons
_PHOTO_CTX_CACHE: dict[str, dict[str, object]] = {}
_MAX_CACHE_ITEMS = 500


def _store_photo_ctx(file_id: str, barcode_codes: list[str]) -> str:
    """Save file_id and local barcode codes under a compact 12-char callback key."""
    if len(_PHOTO_CTX_CACHE) >= _MAX_CACHE_ITEMS:
        _PHOTO_CTX_CACHE.pop(next(iter(_PHOTO_CTX_CACHE)), None)
    ctx_key = hashlib.md5(file_id.encode("utf-8")).hexdigest()[:12]
    _PHOTO_CTX_CACHE[ctx_key] = {
        "file_id": file_id,
        "barcode_codes": list(barcode_codes),
    }
    return ctx_key


def _resolve_photo_ctx(
    call: telebot.types.CallbackQuery, ctx_key: str
) -> tuple[str | None, list[str]]:
    """Resolve file_id and known barcode codes from memory cache or reply_to_message."""
    cached = _PHOTO_CTX_CACHE.get(ctx_key)
    if cached:
        return str(cached["file_id"]), list(cached.get("barcode_codes", []))
    reply_msg = getattr(call.message, "reply_to_message", None)
    if reply_msg is not None:
        file_id, _ = _extract_file_info(reply_msg)
        if file_id:
            return file_id, []
    return None, []


def _is_ocr_quota_exceeded(user_id: int, config: Config) -> bool:
    """Return True if daily per-user OCR call limit is enabled and reached."""
    if config.daily_ocr_limit <= 0:
        return False
    if config.admin_user_id and user_id == config.admin_user_id:
        return False
    return get_daily_ocr_count(user_id) >= config.daily_ocr_limit


def _run_cached_ocr(
    photo_path: Path,
    photo_sha256: str,
    user_id: int,
    config: Config,
    mode: str = "auto",
) -> tuple[list[str], str, bool]:
    """
    Run OCR with SQLite deduplication cache and daily per-user quota check.

    Returns (codes, used_model, quota_exceeded).
    """
    cache_key = f"{photo_sha256}:{mode}"
    cached = get_cached_ocr(cache_key)
    if cached is not None:
        codes, used_model = cached
        return codes, used_model, False

    if _is_ocr_quota_exceeded(user_id, config):
        return [], "", True

    if mode == "handwritten":
        codes, used_model, api_calls = scan_text_ocr_with_meta(
            str(photo_path),
            config.yandex_api_key,
            model="handwritten",
            allow_handwritten_fallback=False,
        )
    else:
        codes, used_model, api_calls = scan_text_ocr_with_meta(
            str(photo_path),
            config.yandex_api_key,
            model=config.yandex_ocr_model,
            allow_handwritten_fallback=True,
        )

    if api_calls > 0:
        increment_daily_ocr_count(user_id, api_calls)
        if used_model:
            save_cached_ocr(cache_key, codes, used_model)

    return codes, used_model, False


def _download_photo_to(
    bot: telebot.TeleBot, file_id: str, max_bytes: int, photo_path: Path
) -> str | None:
    """Download Telegram file to photo_path; returns sha256 hex or None if too large."""
    file_info = bot.get_file(file_id)
    if file_info.file_size and file_info.file_size > max_bytes:
        return None
    downloaded_file = bot.download_file(file_info.file_path)
    photo_path.write_bytes(downloaded_file)
    return hashlib.sha256(downloaded_file).hexdigest()


def _build_photo_markup(
    codes: list[str],
    ctx_key: str,
    *,
    include_ocr_run: bool = False,
    include_ocr_hd: bool = False,
) -> InlineKeyboardMarkup | None:
    """Build code selection buttons (when >1 code) plus optional OCR action button."""
    markup = _build_codes_keyboard(codes) if len(codes) > 1 else InlineKeyboardMarkup()
    if include_ocr_run:
        markup.row(InlineKeyboardButton("🔍 Искать текст (OCR)", callback_data=f"ocr_run:{ctx_key}"))
    if include_ocr_hd:
        markup.row(InlineKeyboardButton("✍️ Неточно? Уточнить OCR", callback_data=f"ocr_hd:{ctx_key}"))
    return markup if markup.keyboard else None


def _strip_action_button(
    bot: telebot.TeleBot, message: telebot.types.Message, prefix: str
) -> None:
    """Remove an exhausted OCR inline button row from an existing message."""
    existing_markup = getattr(message, "reply_markup", None)
    if not existing_markup or not getattr(existing_markup, "keyboard", None):
        return
    new_markup = InlineKeyboardMarkup()
    for row in existing_markup.keyboard:
        kept = [btn for btn in row if not (getattr(btn, "callback_data", "") or "").startswith(prefix)]
        if kept:
            new_markup.row(*kept)
    try:
        bot.edit_message_reply_markup(
            message.chat.id,
            message.message_id,
            reply_markup=new_markup if new_markup.keyboard else None,
        )
    except ApiTelegramException:
        pass


def _safe_edit_reply(
    bot: telebot.TeleBot,
    message: telebot.types.Message,
    text: str,
    markup: InlineKeyboardMarkup | None,
) -> None:
    """Update bot reply text and markup, ignoring unchanged-message errors."""
    try:
        bot.edit_message_text(
            text,
            message.chat.id,
            message.message_id,
            reply_markup=markup,
            parse_mode="HTML",
        )
    except ApiTelegramException as e:
        desc = getattr(e, "description", "") or str(e)
        if "message is not modified" in desc.lower():
            try:
                bot.edit_message_reply_markup(
                    message.chat.id,
                    message.message_id,
                    reply_markup=markup,
                )
            except ApiTelegramException:
                pass
            return
        bot.send_message(message.chat.id, text, reply_markup=markup, parse_mode="HTML")


def register(bot: telebot.TeleBot, config: Config, limiter: RateLimiter) -> None:
    """Зарегистрировать обработчик фото/документов."""

    @bot.message_handler(content_types=["photo", "document"])
    @rate_limit(limiter, bot)
    def handle_photo(message: telebot.types.Message) -> None:
        """Обработка входящего фото: локальное сканирование ШК -> платный OCR только как fallback."""
        if check_and_block(bot, message):
            return
        user_id = message.from_user.id
        bot.send_chat_action(message.chat.id, "typing")

        # Определяем file_id и проверяем тип
        file_id, file_size = _extract_file_info(message)
        if file_id is None:
            bot.reply_to(message, "Пожалуйста, отправьте изображение (картинку).")
            return

        # Проверка размера файла
        max_bytes = config.max_file_size_mb * 1024 * 1024
        if file_size and file_size > max_bytes:
            bot.reply_to(
                message, f"⚠️ Файл слишком большой (максимум {config.max_file_size_mb}MB)."
            )
            log_activity(message.from_user, "photo_scan", f"Превышен размер: {file_size} байт", file_id=file_id)
            return

        with temp_image(suffix=".jpg") as photo_path:
            try:
                photo_sha256 = _download_photo_to(bot, file_id, max_bytes, photo_path)
                if photo_sha256 is None:
                    bot.reply_to(
                        message, f"⚠️ Файл слишком большой (максимум {config.max_file_size_mb}MB)."
                    )
                    return

                # 1. Бесплатное локальное сканирование ШК / QR
                with Image.open(photo_path) as raw_img:
                    img = ImageOps.exif_transpose(raw_img)
                    decoded_objects = scan_barcodes(img)
                barcode_codes = list(dict.fromkeys(obj.text for obj in decoded_objects if obj.text))

                ctx_key = _store_photo_ctx(file_id, barcode_codes)

                # Если штрих-код уже считан локально — не тратим деньги на платный OCR автоматически
                if barcode_codes:
                    chosen = max(barcode_codes, key=len)
                    reply = _format_reply(barcode_codes, chosen)
                    markup = _build_photo_markup(barcode_codes, ctx_key, include_ocr_run=True)
                    bot.reply_to(message, reply, reply_markup=markup)
                    send_barcode_image(bot, message.chat.id, chosen, message.from_user)
                    log_activity(message.from_user, "photo_scan", f"Найдено (ШК): {chosen}", file_id=file_id)
                    return

                # 2. Платный OCR только как fallback, когда штрих-коды на фото не найдены
                ocr_codes, used_model, quota_exceeded = _run_cached_ocr(
                    photo_path, photo_sha256, user_id, config, mode="auto"
                )
                if quota_exceeded:
                    bot.reply_to(
                        message,
                        f"⏳ Штрих-коды на фото не найдены, а дневной лимит OCR ({config.daily_ocr_limit}) исчерпан.\n"
                        "Попробуйте завтра или отправьте более чёткое фото со штрих-кодом.",
                    )
                    log_activity(message.from_user, "photo_scan", "Лимит OCR исчерпан", file_id=file_id)
                    return

                codes = list(dict.fromkeys(ocr_codes))
                if not codes:
                    bot.reply_to(
                        message,
                        "❌ Штрих-коды или текст не найдены на фото.\n"
                        "Попробуй сделать фото чётче.",
                    )
                    log_activity(message.from_user, "photo_scan", "Ничего не найдено", file_id=file_id)
                    return

                chosen = max(codes, key=len)
                reply = _format_reply(codes, chosen)
                markup = _build_photo_markup(
                    codes,
                    ctx_key,
                    include_ocr_hd=(used_model == "page"),
                )
                bot.reply_to(message, reply, reply_markup=markup)
                send_barcode_image(bot, message.chat.id, chosen, message.from_user)
                log_activity(
                    message.from_user,
                    "photo_scan",
                    f"Найдено ({used_model or 'ocr'}): {chosen}",
                    file_id=file_id,
                )

            except Exception as e:
                bot.reply_to(message, "⚠️ Ошибка при обработке фото.")
                log_activity(message.from_user, "photo_error", f"Ошибка: {str(e)[:50]}", file_id=file_id)
                logger.exception("Ошибка обработки фото для user %d", user_id)

    @bot.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(("gen_bc:", "gen_bch:")))
    def handle_barcode_button(call: telebot.types.CallbackQuery) -> None:
        """Handle inline button click: generate Code128 barcode for selected code."""
        if not is_subscribed(bot, call.from_user.id):
            bot.answer_callback_query(
                call.id,
                "⚠️ Для использования бота необходимо подписаться на канал!",
                show_alert=True,
            )
            return

        if not limiter.is_allowed(call.from_user.id):
            bot.answer_callback_query(call.id, "⏳ Подожди немного, не спеши!")
            return

        if call.data.startswith("gen_bc:"):
            code = call.data.replace("gen_bc:", "", 1)
        else:
            code_hash = call.data.replace("gen_bch:", "", 1)
            code = _LONG_CODE_CACHE.get(code_hash)
            if not code:
                bot.answer_callback_query(
                    call.id,
                    "⚠️ Время действия кнопки истекло. Отправьте фото заново.",
                    show_alert=True,
                )
                return

        bot.answer_callback_query(call.id, f"Генерирую: {code[:15]}...")
        send_barcode_image(bot, call.message.chat.id, code, call.from_user)
        log_activity(call.from_user, "barcode_button_click", f"Выбран: {code[:50]}")

    @bot.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(("ocr_run:", "ocr_hd:")))
    def handle_ocr_action_button(call: telebot.types.CallbackQuery) -> None:
        """Handle on-demand OCR or handwritten clarification button clicks."""
        if not is_subscribed(bot, call.from_user.id):
            bot.answer_callback_query(
                call.id,
                "⚠️ Для использования бота необходимо подписаться на канал!",
                show_alert=True,
            )
            return

        if not limiter.is_allowed(call.from_user.id):
            bot.answer_callback_query(call.id, "⏳ Подожди немного, не спеши!")
            return

        is_hd = call.data.startswith("ocr_hd:")
        prefix = "ocr_hd:" if is_hd else "ocr_run:"
        ctx_key = call.data.replace(prefix, "", 1)

        file_id, existing_barcodes = _resolve_photo_ctx(call, ctx_key)
        if not file_id:
            bot.answer_callback_query(
                call.id,
                "⚠️ Время действия кнопки истекло. Отправьте фото заново.",
                show_alert=True,
            )
            return

        max_bytes = config.max_file_size_mb * 1024 * 1024
        with temp_image(suffix=".jpg") as photo_path:
            try:
                photo_sha256 = _download_photo_to(bot, file_id, max_bytes, photo_path)
                if photo_sha256 is None:
                    bot.answer_callback_query(
                        call.id,
                        f"⚠️ Файл слишком большой (максимум {config.max_file_size_mb}MB).",
                        show_alert=True,
                    )
                    return

                # Recover local barcode codes after restart if context came from reply_to_message
                if not existing_barcodes and not is_hd:
                    with Image.open(photo_path) as raw_img:
                        decoded = scan_barcodes(ImageOps.exif_transpose(raw_img))
                    existing_barcodes = list(dict.fromkeys(obj.text for obj in decoded if obj.text))

                mode = "handwritten" if is_hd else "auto"
                ocr_codes, used_model, quota_exceeded = _run_cached_ocr(
                    photo_path, photo_sha256, call.from_user.id, config, mode=mode
                )
                if quota_exceeded:
                    bot.answer_callback_query(
                        call.id,
                        f"⏳ Дневной лимит OCR ({config.daily_ocr_limit}) исчерпан.",
                        show_alert=True,
                    )
                    return

                if not ocr_codes:
                    msg = (
                        "⚠️ Уточняющий OCR не нашёл других кодов."
                        if is_hd
                        else "ℹ️ Текстовые коды на фото не найдены."
                    )
                    bot.answer_callback_query(call.id, msg, show_alert=True)
                    _strip_action_button(bot, call.message, prefix)
                    return

                all_codes = list(dict.fromkeys(existing_barcodes + ocr_codes))
                chosen = (
                    max(existing_barcodes, key=len)
                    if existing_barcodes
                    else max(all_codes, key=len)
                )
                reply = _format_reply(all_codes, chosen)
                markup = _build_photo_markup(
                    all_codes,
                    ctx_key,
                    include_ocr_hd=(not is_hd and used_model == "page"),
                )
                _safe_edit_reply(bot, call.message, reply, markup)
                bot.answer_callback_query(
                    call.id,
                    "✅ Готово!" if not is_hd else f"✅ Уточнено: {chosen[:20]}",
                )

                if is_hd and not existing_barcodes:
                    send_barcode_image(bot, call.message.chat.id, chosen, call.from_user)

                log_activity(
                    call.from_user,
                    "photo_ocr_hd" if is_hd else "photo_ocr_manual",
                    f"OCR ({used_model}): {', '.join(ocr_codes)[:50]}",
                    file_id=file_id,
                )
            except Exception:
                logger.exception("Ошибка on-demand OCR для user %d", call.from_user.id)
                bot.answer_callback_query(call.id, "⚠️ Ошибка при распознавании текста.", show_alert=True)

    logger.info("Обработчик фото зарегистрирован")


def _extract_file_info(
    message: telebot.types.Message,
) -> tuple[str | None, int | None]:
    """Извлечь file_id и file_size из сообщения."""
    if message.content_type == "photo":
        return message.photo[-1].file_id, message.photo[-1].file_size
    elif message.content_type == "document":
        if message.document.mime_type and message.document.mime_type.startswith("image/"):
            return message.document.file_id, message.document.file_size
    return None, None


def _format_reply(codes: list[str], chosen: str) -> str:
    """Сформировать ответное сообщение со списком кодов."""
    if len(codes) == 1:
        return f"✅ Найдено:\n\n<code>{chosen}</code>"

    all_codes_text = "\n".join(f"• <code>{c}</code>" for c in codes)
    return (
        f"🔍 Найдено (штрих-коды + текст):\n\n"
        f"{all_codes_text}\n\n"
        f"🏆 Выбран главный код (самый длинный): <code>{chosen}</code>\n\n"
        f"👇 <i>Нажмите кнопку ниже, чтобы получить штрих-код для нужного кода:</i>"
    )


def _build_codes_keyboard(codes: list[str]) -> InlineKeyboardMarkup:
    """Build inline keyboard for generating barcodes from detected codes."""
    if len(_LONG_CODE_CACHE) > 500:
        _LONG_CODE_CACHE.clear()

    markup = InlineKeyboardMarkup()
    buttons = []

    for code in codes:
        btn_label = f"📊 {code[:22]}..." if len(code) > 22 else f"📊 {code}"
        raw_bytes = code.encode("utf-8")
        if len(raw_bytes) <= 50:
            cb_data = f"gen_bc:{code}"
        else:
            code_hash = hashlib.md5(raw_bytes).hexdigest()[:12]
            _LONG_CODE_CACHE[code_hash] = code
            cb_data = f"gen_bch:{code_hash}"

        buttons.append(InlineKeyboardButton(text=btn_label, callback_data=cb_data))

    max_len = max(len(c) for c in codes) if codes else 0
    row_width = 1 if max_len > 15 else 2

    for i in range(0, len(buttons), row_width):
        markup.row(*buttons[i : i + row_width])

    return markup

