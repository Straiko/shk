"""Распознавание текста через Yandex Cloud OCR API."""

import base64
import io
import logging
import os
import re
import requests
from PIL import Image, ImageEnhance, ImageOps

logger = logging.getLogger(__name__)

YANDEX_OCR_URL = "https://ocr.api.cloud.yandex.net/ocr/v1/recognizeText"
_MAX_OCR_IMAGE_SIDE = 2048


def _resolve_api_key(api_key: str | None) -> str:
    """Resolve and validate Yandex Cloud API key (must start with AQVN)."""
    key = (api_key or os.getenv("YANDEX_API_KEY") or "").strip()
    if not key.startswith("AQVN"):
        fallback_key = os.getenv("OCR_API_KEY", "").strip()
        if fallback_key.startswith("AQVN"):
            key = fallback_key

    if not key or not key.startswith("AQVN"):
        logger.error(
            "YANDEX_API_KEY не задан или указан неверно! "
            "Получен ключ: %s. Ключ Яндекса должен начинаться на 'AQVN...'. "
            "Пожалуйста, добавьте переменную YANDEX_API_KEY в панели управления Bothost.",
            f"'{key[:4]}***'" if key else "None",
        )
        return ""
    return key


def _prepare_image_bytes(photo_path: str) -> bytes:
    """Fix EXIF orientation, bound max resolution, enhance contrast, and encode JPEG."""
    try:
        with Image.open(photo_path) as img:
            oriented = ImageOps.exif_transpose(img)
            if oriented.mode in ("RGBA", "LA") or (oriented.mode == "P" and "transparency" in oriented.info):
                rgba = oriented.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[3])
                rgb_img = background
            else:
                rgb_img = oriented.convert("RGB")
            if max(rgb_img.size) > _MAX_OCR_IMAGE_SIDE:
                rgb_img.thumbnail((_MAX_OCR_IMAGE_SIDE, _MAX_OCR_IMAGE_SIDE), Image.Resampling.LANCZOS)
            rgb_img = ImageEnhance.Contrast(rgb_img).enhance(1.25)
            buf = io.BytesIO()
            rgb_img.save(buf, format="JPEG", quality=88)
            return buf.getvalue()
    except Exception:
        with open(photo_path, "rb") as f:
            return f.read()


def _call_yandex_ocr(
    image_base64: str,
    key: str,
    folder_id: str | None,
    model: str,
) -> tuple[bool, str]:
    """Perform a single Yandex Vision OCR call; returns (succeeded, full_text)."""
    headers = {
        "Authorization": f"Api-Key {key}",
        "Content-Type": "application/json",
    }
    if folder_id:
        headers["x-folder-id"] = folder_id

    # Model 'handwritten' requires explicit languages and does not accept ["*"].
    language_codes = ["en", "ru"] if model == "handwritten" else ["*"]
    payload = {
        "mimeType": "JPEG",
        "languageCodes": language_codes,
        "model": model,
        "content": image_base64,
    }

    max_attempts = 2
    response = None
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.post(YANDEX_OCR_URL, headers=headers, json=payload, timeout=(5, 25))
            break
        except requests.ReadTimeout:
            # Never retry ReadTimeout because server may already have processed and billed the request.
            logger.warning("Yandex OCR API ReadTimeout (%s), повтор отменён во избежание двойного списания", model)
            return False, ""
        except requests.Timeout:
            if attempt < max_attempts:
                logger.warning(
                    "Yandex OCR API timeout (попытка %d/%d), повторяем запрос...",
                    attempt,
                    max_attempts,
                )
                continue
            logger.warning("Yandex OCR API timeout после %d попыток", max_attempts)
            return False, ""

    if response is None or response.status_code != 200:
        if response is not None:
            logger.warning(
                "Yandex OCR (%s) вернул ошибку %d: %s",
                model,
                response.status_code,
                response.text[:250],
            )
        return False, ""

    data = response.json()
    full_text = data.get("result", {}).get("textAnnotation", {}).get("fullText", "")
    return True, full_text


def scan_text_ocr_with_meta(
    photo_path: str,
    api_key: str | None = None,
    model: str | None = None,
    allow_handwritten_fallback: bool = True,
) -> tuple[list[str], str, int]:
    """
    Recognize codes via Yandex OCR using the cheap 'page' model first.

    Falls back to 'handwritten' only if 'page' succeeded (HTTP 200) and extracted
    zero valid codes. Returns (codes, used_model, api_calls_made).
    """
    key = _resolve_api_key(api_key)
    if not key:
        return [], "", 0

    folder_id = os.getenv("YANDEX_FOLDER_ID", "").strip() or None
    primary_model = (model or os.getenv("YANDEX_OCR_MODEL") or "page").strip() or "page"

    try:
        image_bytes = _prepare_image_bytes(photo_path)
        image_base64 = base64.b64encode(image_bytes).decode("utf-8")

        api_calls = 0
        ok, full_text = _call_yandex_ocr(image_base64, key, folder_id, primary_model)
        if not ok:
            return [], "", api_calls

        api_calls += 1
        codes = _extract_codes(full_text) if full_text else []
        if codes:
            logger.info(
                "Yandex OCR (%s) распознал текст: %s",
                primary_model,
                full_text[:60].replace("\n", " "),
            )
            return codes, primary_model, api_calls

        # Only escalate to expensive 'handwritten' if 'page' yielded zero codes.
        if allow_handwritten_fallback and primary_model != "handwritten":
            logger.info("Yandex OCR (%s) не нашёл коды, fallback на handwritten", primary_model)
            hd_ok, hd_text = _call_yandex_ocr(image_base64, key, folder_id, "handwritten")
            if not hd_ok:
                return [], "", api_calls
            api_calls += 1
            hd_codes = _extract_codes(hd_text) if hd_text else []
            if hd_codes:
                logger.info(
                    "Yandex OCR (handwritten fallback) распознал текст: %s",
                    hd_text[:60].replace("\n", " "),
                )
            return hd_codes, "handwritten", api_calls

        return [], primary_model, api_calls

    except Exception:
        logger.exception("Ошибка при обращении к Yandex OCR")

    return [], "", 0


def scan_text_ocr(
    photo_path: str,
    api_key: str | None = None,
    model: str | None = None,
    allow_handwritten_fallback: bool = True,
) -> list[str]:
    """Распознать текст с изображения через Yandex Cloud OCR."""
    codes, _, _ = scan_text_ocr_with_meta(
        photo_path,
        api_key=api_key,
        model=model,
        allow_handwritten_fallback=allow_handwritten_fallback,
    )
    return codes


def _extract_codes(text: str) -> list[str]:
    """Extract barcode and product codes from OCR text."""
    # 1. Join any alphanumeric prefix that ends with '_' or '-' if OCR inserted an accidental space before numbers
    text = re.sub(r"\b([A-Za-z0-9]+[_-])\s+(?=\d{4,})", r"\1", text)

    # 2. Normalize Cyrillic abbreviations (РДЦ, РДС, ВБ) to standard Latin prefixes
    text = re.sub(r"\b(РДЦ|РДС)[_\s\-]+(?=\d{5,})", "RDC_", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(ВБ)[_\s\-]+(?=\d{5,})", "WB_", text, flags=re.IGNORECASE)

    # 3. Join Wildberries 'ii' prefix WITHOUT underscore (WB codes are 'ii123...', not 'ii_123...')
    text = re.sub(r"\b([iI]{2})\s+(?=\d{5,})", "ii", text)

    # 4. Join ANY other short Latin prefix (2-8 letters, e.g. RDC, BOX, KGT, SKU, OZON, WB, PAL, etc.)
    # if OCR separated it from a long number (6+ digits) with spaces or dashes.
    # Exclude common device brand logos like ZEBRA, and Wildberries 'ii'.
    text = re.sub(r"\b(?!(?:ZEBRA|[iI]{2})\b)([A-Za-z]{2,8})\s+(?=\d{6,})", r"\1_", text)

    codes: list[str] = []
    for word in text.split():


        w = word.strip()

        # Fix OCR artifacts for Wildberries 'ii' prefix before stripping punctuation.
        # Yandex OCR often confuses screen font 'ii' with '!!', '!i', 'i!', '||', or Cyrillic 'й'.
        # If 3 punctuation/pipe marks precede 10 digits, the first two are 'ii' and third is digit '1' (e.g. !!!538... -> ii1538...).
        w = re.sub(r"^([!|]{3}|[!|iI]{2}[1!|])(?=\d{10}$)", "ii1", w)
        w = re.sub(r"^([!|]{2}|[!|][iIl]|[iIl][!|])(?=\d{5,})", "ii", w)
        w = re.sub(r"^[йЙ](?=\d{5,})", "ii", w)


        # Strip surrounding punctuation
        clean = w.strip(".,;:!?\'\"()[]{}")

        # Strip any underscore or dash accidentally attached to Wildberries 'ii' prefix
        clean = re.sub(r"^[iI]{2}[_\-]+(?=\d{5,})", "ii", clean)

        # Handle cases where OCR sees single 'i' or 'l' before 10-12 digits without consuming any digits
        clean = re.sub(r"^[iIl](?=\d{10,12}$)", "ii", clean)

        # Handle misread prefix like 'i1' or '1i' (must include a letter, never pure digits '11')
        clean = re.sub(r"^([iIl][1]|[1][iIl])(?=\d{5,}$)", "ii", clean, flags=re.IGNORECASE)

        # Standardize 'II' to lowercase 'ii'
        clean = re.sub(r"^[iI]{2}(?=\d{5,})", "ii", clean)

        # Validate code structure (alphanumeric with - and _, contains at least one digit)
        if len(clean) > 4 and re.match(r"^[A-Za-z0-9_-]+$", clean):
            if any(c.isdigit() for c in clean):
                codes.append(clean)

    # Return unique codes preserving original order
    return list(dict.fromkeys(codes))

