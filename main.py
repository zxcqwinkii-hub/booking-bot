"""
main.py — Точка входа Telegram-бота барбершопа (Беларусь).
Инициализирует БД, планировщик, обработчики и запускает поллинг.

Запуск:
  python main.py

Перед запуском заполните .env файл с BOT_TOKEN и ADMIN_IDS.
"""

import asyncio
import logging
import sys
from contextlib import asynccontextmanager

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from config import load_config, Config
from database import init_db
from google_sheets import GoogleSheetsClient
from scheduler import ReminderScheduler
from admin import admin_router, setup_admin_module
from user import user_router, setup_user_module

# ─── Логирование ────────────────────────────────────────────────────────────

LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-20s | %(message)s"
LOG_FILE = "bot.log"

logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)

logging.getLogger("aiogram").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("gspread").setLevel(logging.WARNING)
logging.getLogger("oauth2client").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)

logger = logging.getLogger("bot")


# ─── Менеджер соединений с БД ──────────────────────────────────────────────

class DatabaseManager:
    """Управляет подключением к SQLite с защитой от гонок."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self):
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        logger.info("🔗 Подключено к БД: %s", self.db_path)

    @asynccontextmanager
    async def connection(self):
        async with self._lock:
            yield self._conn

    async def close(self):
        if self._conn:
            await self._conn.close()
            logger.info("🔌 Соединение с БД закрыто")


# ─── Жизненный цикл ─────────────────────────────────────────────────────────

async def setup_bot_commands(bot: Bot):
    commands = [
        BotCommand(command="start", description="🏠 Главное меню / запись"),
        BotCommand(command="help", description="❓ Справка"),
        BotCommand(command="admin", description="🔐 Админ-панель"),
        BotCommand(command="stats", description="📊 Статистика"),
    ]
    await bot.set_my_commands(commands)


async def notify_admin_on_startup(bot: Bot, config: Config):
    from datetime import datetime
    msg = f"🟢 <b>Бот BARBERSHOP запущен!</b>\n\n🕒 {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}"
    for admin_id in config.admin_ids:
        try:
            await bot.send_message(admin_id, msg, parse_mode="HTML")
        except Exception as e:
            logger.warning("Не удалось уведомить админа %d: %s", admin_id, e)


async def notify_admin_on_error(bot: Bot, config: Config, error_text: str):
    msg = f"🔴 <b>Ошибка в боте!</b>\n\n<pre>{error_text[:1000]}</pre>"
    for admin_id in config.admin_ids:
        try:
            await bot.send_message(admin_id, msg, parse_mode="HTML")
        except Exception:
            pass


# ─── Точка входа ────────────────────────────────────────────────────────────

async def main():
    logger.info("═" * 50)
    logger.info("🚀 Запуск бота BARBERSHOP (Беларусь)")

    config = load_config()
    if not config.bot_token:
        logger.critical("❌ BOT_TOKEN не задан. Завершение работы.")
        sys.exit(1)

    db = DatabaseManager(config.db_path)
    await db.connect()
    await init_db(config.db_path, config)

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    gs = GoogleSheetsClient(config)

    reminder = ReminderScheduler(bot, config, config.db_path)

    setup_user_module(config, gs, bot, reminder)
    setup_admin_module(config, gs, bot)

    bot.db_conn = db.connection  # type: ignore

    dp = Dispatcher()
    dp.include_router(admin_router)
    dp.include_router(user_router)

    await setup_bot_commands(bot)

    await reminder.schedule_all_future_reminders()

    reminder.start()

    await notify_admin_on_startup(bot, config)

    logger.info("✅ Бот готов к работе!")
    logger.info("═" * 50)

    try:
        await dp.start_polling(bot, handle_signals=False)
    except Exception as e:
        logger.critical("❌ Критическая ошибка: %s", e, exc_info=True)
        await notify_admin_on_error(bot, config, str(e))
    finally:
        await db.close()
        logger.info("👋 Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("👋 Бот остановлен пользователем (Ctrl+C)")
    except Exception as e:
        logger.critical("❌ Фатальная ошибка: %s", e, exc_info=True)
        sys.exit(1)
