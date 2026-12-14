"""Конфигурация бота — загрузка из .env файла."""

import os
import sys
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Config:
    """Настройки бота. Все секреты загружаются из переменных окружения."""

    bot_token: str
    ocr_api_key: str = "helloworld"
    rate_limit_seconds: int = 2
    max_file_size_mb: int = 20
    num_threads: int = 4
    admin_user_id: int | None = None
    miniapp_url: str | None = None
    channel_username: str = "ozonwariors"
    max_bot_link: str = "https://max.ru/id771692758487_bot"
    version: str = "3.2.0"
    yandex_api_key: str | None = None
    yandex_folder_id: str | None = None
    yandex_ocr_model: str = "page"
    daily_ocr_limit: int = 100
    enable_api: bool = True
    api_host: str = "0.0.0.0"
    api_port: int = 8000


def load_config() -> Config:
    """Загрузить конфигурацию из переменных окружения (.env файла)."""
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        logger.warning("python-dotenv не установлен, используем только переменные окружения")

    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.critical("❌ BOT_TOKEN не задан! Создайте .env файл (см. .env.example)")
        sys.exit(1)

    admin_id_str = os.getenv("ADMIN_USER_ID")
    admin_user_id = int(admin_id_str) if admin_id_str else None
    yandex_ocr_model = (os.getenv("YANDEX_OCR_MODEL", "page") or "page").strip() or "page"
    daily_ocr_limit = max(0, int(os.getenv("DAILY_OCR_LIMIT", "100")))

    return Config(
        bot_token=token,
        ocr_api_key=os.getenv("OCR_API_KEY", "helloworld"),
        rate_limit_seconds=int(os.getenv("RATE_LIMIT_SECONDS", "2")),
        max_file_size_mb=int(os.getenv("MAX_FILE_SIZE_MB", "20")),
        num_threads=int(os.getenv("NUM_THREADS", "4")),
        admin_user_id=admin_user_id,
        miniapp_url=os.getenv("MINIAPP_URL"),
        channel_username=os.getenv("CHANNEL_USERNAME", "ozonwariors"),
        max_bot_link=os.getenv("MAX_BOT_LINK", "https://max.ru/id771692758487_bot"),
        yandex_api_key=os.getenv("YANDEX_API_KEY"),
        yandex_folder_id=os.getenv("YANDEX_FOLDER_ID"),
        yandex_ocr_model=yandex_ocr_model,
        daily_ocr_limit=daily_ocr_limit,
        enable_api=os.getenv("ENABLE_API", "true").strip().lower() not in ("0", "false", "no"),
        api_host=os.getenv("API_HOST", "0.0.0.0"),
        api_port=int(os.getenv("PORT") or os.getenv("API_PORT") or "8000"),
    )
