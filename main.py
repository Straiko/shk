"""
SHK Bot — Telegram-бот для сканирования и генерации штрих-кодов.

Точка входа приложения.
"""

import logging
import threading
from logging.handlers import RotatingFileHandler
import time

# Load .env before importing utils.db: DB_PATH is read from the environment at import time.
from dotenv import load_dotenv

load_dotenv()

from config import Config, load_config
from bot import create_bot
from utils.rate_limiter import RateLimiter
from utils.db import init_db
from handlers import commands, photo, barcode, admin


def setup_logging() -> None:
    """Настроить логирование в консоль + файл с ротацией."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(
                "bot.log",
                maxBytes=5 * 1024 * 1024,  # 5 МБ на файл
                backupCount=3,
                encoding="utf-8",
            ),
        ],
    )


def start_api_server(config: Config) -> None:
    """Run the mobile-app HTTP API in a daemon thread next to the bot polling loop."""
    import uvicorn

    from api.server import create_api_app

    api_app = create_api_app(config)
    uvicorn_config = uvicorn.Config(
        api_app, host=config.api_host, port=config.api_port, log_level="info"
    )
    server = uvicorn.Server(uvicorn_config)
    # Signal handlers can only be installed from the main thread; the bot owns it.
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, name="api-server", daemon=True)
    thread.start()


def main() -> None:
    """Запуск бота."""
    setup_logging()
    logger = logging.getLogger(__name__)

    # Инициализация БД
    init_db()

    # Загрузка конфигурации из .env
    config = load_config()
    logger.info("🚀 Бот v%s запускается...", config.version)

    if config.enable_api:
        start_api_server(config)
        logger.info("🌐 API запущен на %s:%d", config.api_host, config.api_port)

    # Создание бота и rate limiter
    bot = create_bot(config)
    limiter = RateLimiter(config.rate_limit_seconds)

    # Регистрация обработчиков (порядок важен — catch-all последним!)
    admin.register(bot, config, limiter)
    commands.register(bot, config)
    photo.register(bot, config, limiter)
    barcode.register(bot, config, limiter)

    logger.info(
        "⚙️ Потоки: %d | Rate limit: %dс | Макс. файл: %dMB | Канал: @%s",
        config.num_threads,
        config.rate_limit_seconds,
        config.max_file_size_mb,
        config.channel_username,
    )

    # Пропускаем накопившиеся за время простоя обновления только один раз при старте
    try:
        bot.skip_pending()
    except Exception:
        logger.warning("⚠️ Не удалось очистить старые обновления при старте, продолжаем запуск...")

    # Запуск с автоматическим переподключением
    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=False)
        except KeyboardInterrupt:
            logger.info("👋 Бот остановлен пользователем")
            logging.shutdown()
            break
        except Exception:
            logger.exception("Ошибка polling")
            logger.info("🔄 Переподключение через 5 секунд...")
            time.sleep(5)


if __name__ == "__main__":
    main()
