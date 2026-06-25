"""
create_tables.py — Скрипт инициализации базы данных.
Запускается отдельно при первоначальной настройке или после очистки БД.

Использование:
    python create_tables.py

Создаёт файл bot_database.db с таблицами services, slots, clients, bookings
и заполняет таблицу services начальными данными.
"""

import asyncio
import logging
import sys

import aiosqlite

from config import load_config
from database import init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("init_db")


async def main():
    """Инициализирует базу данных и завершает работу."""
    config = load_config()
    logger.info("📦 Инициализация базы данных: %s", config.db_path)

    await init_db(config.db_path, config)

    # Проверяем, что всё создалось
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    tables = ["services", "slots", "clients", "bookings"]
    for table in tables:
        cursor = await conn.execute(f"SELECT COUNT(*) FROM {table}")
        count = (await cursor.fetchone())[0]
        logger.info("  📋 %s: %d записей", table, count)

    await conn.close()
    logger.info("✅ База данных готова к использованию!")


if __name__ == "__main__":
    asyncio.run(main())
