"""
config.py — Загрузка и валидация конфигурации бота из .env.
Барбершоп, Беларусь. Все настройки доступны через Config.
"""

import os
import logging
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


@dataclass
class Config:
    """Конфигурация бота барбершопа (Беларусь)."""

    bot_token: str = ""
    admin_ids: list[int] = field(default_factory=list)
    sheet_url: str = ""
    # Допустимое время для отмены записи (часов до начала)
    cancel_deadline_hours: int = 6
    # За сколько часов отправлять напоминание
    reminder_before_hours: int = 2
    # Путь к файлу учётных данных Google сервисного аккаунта
    google_credentials_file: str = "credentials.json"
    # Имя базы данных SQLite
    db_path: str = "bot_database.db"
    # Рабочие часы барбершопа (для генерации слотов)
    work_hours_start: int = 10
    work_hours_end: int = 21
    # Шаг между слотами в минутах
    slot_interval_min: int = 60
    # Валюта
    currency: str = "BYN"
    # Код страны для телефонов
    phone_country_code: str = "+375"
    phone_digits: int = 9  # цифр после кода


def load_config() -> Config:
    """Загружает и валидирует конфигурацию."""
    config = Config()

    config.bot_token = os.getenv("BOT_TOKEN", "")
    if not config.bot_token or config.bot_token == "YOUR_BOT_TOKEN_HERE":
        logger.error("❌ BOT_TOKEN не задан в .env файле!")

    admin_raw = os.getenv("ADMIN_IDS", "")
    if admin_raw:
        try:
            config.admin_ids = [int(aid.strip()) for aid in admin_raw.split(",") if aid.strip()]
        except ValueError:
            logger.error("❌ ADMIN_IDS содержит некорректные значения: %s", admin_raw)
    else:
        logger.warning("⚠️ ADMIN_IDS не задан — админ-панель будет недоступна.")

    config.sheet_url = os.getenv("SHEET_URL", "")
    if not config.sheet_url or config.sheet_url == "YOUR_SHEET_ID":
        logger.warning("⚠️ SHEET_URL не задан — интеграция с Google Таблицами отключена.")

    config.cancel_deadline_hours = int(os.getenv("CANCEL_DEADLINE_HOURS", "6"))
    config.reminder_before_hours = int(os.getenv("REMINDER_BEFORE_HOURS", "2"))
    config.google_credentials_file = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
    config.db_path = os.getenv("DB_PATH", "bot_database.db")
    config.work_hours_start = int(os.getenv("WORK_HOURS_START", "10"))
    config.work_hours_end = int(os.getenv("WORK_HOURS_END", "21"))
    config.slot_interval_min = int(os.getenv("SLOT_INTERVAL_MIN", "60"))
    config.currency = os.getenv("CURRENCY", "BYN")
    config.phone_country_code = os.getenv("PHONE_COUNTRY_CODE", "+375")
    config.phone_digits = int(os.getenv("PHONE_DIGITS", "9"))

    logger.info("[OK] Конфигурация загружена. Админов: %d", len(config.admin_ids))
    return config
