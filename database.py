"""
database.py — Асинхронная работа с SQLite через aiosqlite.
Все методы возвращают awaitable объекты, безопасны для конкурентного доступа.
Барбершоп, Беларусь.

Структура БД:
  - services:  список услуг (только барбер-услуги)
  - slots:     временные слоты (дата + время, привязаны к услуге)
  - clients:   профили клиентов Telegram (tg_id может быть NULL для оффлайн-записей)
  - bookings:  записи (клиент ↔ слот, статус)

Статусы записи:
  - booked      — подтверждена
  - cancelled   — отменена клиентом / админом
  - completed   — клиент пришёл
  - no_show     — клиент не пришёл
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Optional

import aiosqlite

from config import Config

logger = logging.getLogger(__name__)


# ─── Инициализация БД ────────────────────────────────────────────────────────

CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS services (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    duration_min INTEGER NOT NULL DEFAULT 60,
    price       INTEGER NOT NULL DEFAULT 0,
    is_active   INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS slots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id  INTEGER NOT NULL,
    date        TEXT    NOT NULL,   -- ISO-формат: YYYY-MM-DD
    time_start  TEXT    NOT NULL,   -- ISO-формат: HH:MM
    is_booked   INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (service_id) REFERENCES services(id),
    UNIQUE(service_id, date, time_start)
);

CREATE TABLE IF NOT EXISTS clients (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id       INTEGER UNIQUE,     -- NULL = оффлайн-клиент (создан админом)
    name        TEXT    NOT NULL DEFAULT '',
    phone       TEXT    NOT NULL DEFAULT '',
    total_visits INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bookings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id   INTEGER NOT NULL,
    slot_id     INTEGER NOT NULL UNIQUE,
    status      TEXT    NOT NULL DEFAULT 'booked',
    created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (client_id) REFERENCES clients(id),
    FOREIGN KEY (slot_id)   REFERENCES slots(id)
);
"""

# Начальные услуги барбершопа (если таблица пуста)
DEFAULT_SERVICES = [
    ("Мужская стрижка",           45, 40),
    ("Стрижка машинкой",          30, 25),
    ("Стрижка + борода",          60, 55),
    ("Оформление бороды",         30, 30),
    ("Детская стрижка",           30, 30),
    ("Королевское бритьё",         45, 45),
    ("Укладка",                   20, 20),
    ("Камуфляж седины",           45, 50),
]


async def _migrate_db(conn: aiosqlite.Connection):
    """
    Миграция схемы БД для существующих установок.
    Безопасно изменяет структуру, если таблицы были созданы старой версией.
    """
    # Проверяем, разрешает ли clients.tg_id значение NULL
    cursor = await conn.execute("PRAGMA table_info(clients)")
    columns = {row[1]: row for row in await cursor.fetchall()}
    tg_col = columns.get("tg_id")
    if tg_col and tg_col[3] == 1:  # notnull = 1 (старая схема)
        logger.info("🔄 Миграция: clients.tg_id → разрешаем NULL")
        # SQLite не умеет ALTER COLUMN, делаем через пересоздание
        await conn.execute("PRAGMA foreign_keys = OFF")
        await conn.executescript("""
            CREATE TABLE clients_new (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id       INTEGER UNIQUE,
                name        TEXT    NOT NULL DEFAULT '',
                phone       TEXT    NOT NULL DEFAULT '',
                total_visits INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO clients_new SELECT * FROM clients;
            DROP TABLE clients;
            ALTER TABLE clients_new RENAME TO clients;
        """)
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.commit()
        logger.info("✅ Миграция clients завершена")


async def init_db(db_path: str, config: Config) -> aiosqlite.Connection:
    """
    Инициализирует базу данных: создаёт таблицы, применяет миграции,
    заполняет начальными данными, генерирует слоты на 30 дней вперёд.
    """
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    # Включаем поддержку внешних ключей
    await conn.execute("PRAGMA foreign_keys = ON")
    await conn.executescript(CREATE_TABLES_SQL)
    await conn.commit()

    # Применяем миграции для старых БД
    await _migrate_db(conn)

    # Заполняем услуги, если таблица пуста
    cursor = await conn.execute("SELECT COUNT(*) FROM services")
    count = (await cursor.fetchone())[0]
    if count == 0:
        await conn.executemany(
            "INSERT INTO services (name, duration_min, price) VALUES (?, ?, ?)",
            DEFAULT_SERVICES,
        )
        await conn.commit()
        logger.info("📋 Добавлены начальные услуги: %d шт.", len(DEFAULT_SERVICES))

    # Генерируем слоты на ближайшие 30 дней для всех активных услуг
    await generate_slots(conn, config, days=30)

    logger.info("✅ База данных инициализирована: %s", db_path)
    return conn


async def generate_slots(
    conn: aiosqlite.Connection, config: Config, days: int = 30
) -> int:
    """
    Генерирует временные слоты для всех активных услуг на N дней вперёд.
    Пропускает уже существующие слоты (защита от дублирования через UNIQUE).
    Возвращает количество созданных слотов.
    """
    today = date.today()
    created = 0

    # Получаем все активные услуги
    cursor = await conn.execute("SELECT id, duration_min FROM services WHERE is_active = 1")
    services = await cursor.fetchall()

    for d in range(days):
        slot_date = today + timedelta(days=d)
        date_str = slot_date.isoformat()

        for svc in services:
            svc_id = svc["id"]
            # Генерируем слоты в рабочие часы с интервалом в 1 час
            h = config.work_hours_start
            while h < config.work_hours_end:
                time_str = f"{h:02d}:00"
                # INSERT OR IGNORE — пропускает уже существующие слоты
                cursor = await conn.execute(
                    """INSERT OR IGNORE INTO slots (service_id, date, time_start)
                       VALUES (?, ?, ?)""",
                    (svc_id, date_str, time_str),
                )
                if cursor.rowcount > 0:
                    created += 1
                h += 1

    if created > 0:
        await conn.commit()
        logger.info("🕐 Сгенерировано новых слотов: %d (на %d дней)", created, days)
    return created


# ─── Услуги ───────────────────────────────────────────────────────────────────

async def get_active_services(conn: aiosqlite.Connection) -> list[aiosqlite.Row]:
    """Возвращает список активных услуг."""
    cursor = await conn.execute(
        "SELECT id, name, duration_min, price FROM services WHERE is_active = 1 ORDER BY id"
    )
    return await cursor.fetchall()


async def get_service_by_id(conn: aiosqlite.Connection, service_id: int) -> Optional[aiosqlite.Row]:
    """Возвращает услугу по ID или None."""
    cursor = await conn.execute("SELECT * FROM services WHERE id = ?", (service_id,))
    return await cursor.fetchone()


# ─── Слоты ────────────────────────────────────────────────────────────────────

async def get_available_dates(
    conn: aiosqlite.Connection, service_id: int, limit: int = 7
) -> list[str]:
    """
    Возвращает список дат, на которые есть хотя бы один свободный слот
    для указанной услуги. По умолчанию — ближайшие 7 дней.
    Для админа можно запросить 30 дней (limit=30).
    """
    today = date.today().isoformat()
    cursor = await conn.execute(
        """SELECT DISTINCT date FROM slots
           WHERE service_id = ? AND is_booked = 0 AND date >= ?
           ORDER BY date LIMIT ?""",
        (service_id, today, limit),
    )
    return [row["date"] for row in await cursor.fetchall()]


async def get_free_slots(
    conn: aiosqlite.Connection, service_id: int, date_str: str
) -> list[aiosqlite.Row]:
    """Возвращает свободные слоты на конкретную дату и услугу."""
    cursor = await conn.execute(
        """SELECT id, time_start FROM slots
           WHERE service_id = ? AND date = ? AND is_booked = 0
           ORDER BY time_start""",
        (service_id, date_str),
    )
    return await cursor.fetchall()


async def get_slot_by_id(conn: aiosqlite.Connection, slot_id: int) -> Optional[aiosqlite.Row]:
    """Возвращает слот по ID."""
    cursor = await conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,))
    return await cursor.fetchone()


async def book_slot(conn: aiosqlite.Connection, slot_id: int) -> bool:
    """
    Бронирует слот (ставит is_booked = 1). Возвращает True при успехе.
    Игнорирует, если слот уже занят (rowcount = 0).
    """
    cursor = await conn.execute(
        "UPDATE slots SET is_booked = 1 WHERE id = ? AND is_booked = 0",
        (slot_id,),
    )
    await conn.commit()
    return cursor.rowcount > 0


async def release_slot(conn: aiosqlite.Connection, slot_id: int) -> bool:
    """Освобождает слот (is_booked = 0)."""
    cursor = await conn.execute(
        "UPDATE slots SET is_booked = 0 WHERE id = ?", (slot_id,)
    )
    await conn.commit()
    return cursor.rowcount > 0


# ─── Клиенты ──────────────────────────────────────────────────────────────────

async def get_or_create_client(
    conn: aiosqlite.Connection, tg_id: int, name: str = "", phone: str = ""
) -> aiosqlite.Row:
    """
    Возвращает существующего клиента по tg_id или создаёт нового.
    Если клиент уже есть и переданы name/phone — обновляет их.
    """
    cursor = await conn.execute("SELECT * FROM clients WHERE tg_id = ?", (tg_id,))
    client = await cursor.fetchone()
    if client:
        # Обновляем данные, если они изменились
        if name and name != client["name"]:
            await conn.execute("UPDATE clients SET name = ? WHERE tg_id = ?", (name, tg_id))
        if phone and phone != client["phone"]:
            await conn.execute("UPDATE clients SET phone = ? WHERE tg_id = ?", (phone, tg_id))
        await conn.commit()
        cursor = await conn.execute("SELECT * FROM clients WHERE tg_id = ?", (tg_id,))
        return await cursor.fetchone()
    else:
        cursor = await conn.execute(
            "INSERT INTO clients (tg_id, name, phone) VALUES (?, ?, ?)",
            (tg_id, name, phone),
        )
        await conn.commit()
        cursor = await conn.execute("SELECT * FROM clients WHERE tg_id = ?", (tg_id,))
        return await cursor.fetchone()


async def create_offline_client(
    conn: aiosqlite.Connection, name: str, phone: str
) -> aiosqlite.Row:
    """
    Создаёт оффлайн-клиента (tg_id = NULL).
    Используется админом для ручной записи людей «с улицы».
    Каждый раз создаётся НОВЫЙ клиент (можно иметь несколько записей
    с одинаковыми именем/телефоном — это нормально для оффлайна).
    """
    cursor = await conn.execute(
        "INSERT INTO clients (tg_id, name, phone) VALUES (NULL, ?, ?)",
        (name, phone),
    )
    await conn.commit()
    cursor = await conn.execute(
        "SELECT * FROM clients WHERE id = ?", (cursor.lastrowid,)
    )
    return await cursor.fetchone()


async def increment_visits(conn: aiosqlite.Connection, client_id: int):
    """Увеличивает счётчик посещений клиента."""
    await conn.execute(
        "UPDATE clients SET total_visits = total_visits + 1 WHERE id = ?",
        (client_id,),
    )
    await conn.commit()


# ─── Записи (bookings) ────────────────────────────────────────────────────────

async def create_booking(
    conn: aiosqlite.Connection, client_id: int, slot_id: int
) -> Optional[int]:
    """
    Создаёт запись в таблице bookings. Предварительно бронирует слот.
    Возвращает ID бронирования или None при ошибке.
    """
    if not await book_slot(conn, slot_id):
        logger.warning("Не удалось забронировать слот %d", slot_id)
        return None
    try:
        cursor = await conn.execute(
            "INSERT INTO bookings (client_id, slot_id, status) VALUES (?, ?, 'booked')",
            (client_id, slot_id),
        )
        await conn.commit()
        booking_id = cursor.lastrowid
        logger.info("✅ Бронь #%d: клиент %d, слот %d", booking_id, client_id, slot_id)
        return booking_id
    except Exception:
        await release_slot(conn, slot_id)
        raise


async def get_booking_by_id(conn: aiosqlite.Connection, booking_id: int) -> Optional[aiosqlite.Row]:
    """Возвращает бронь по ID с JOIN-данными слота, услуги и клиента."""
    cursor = await conn.execute(
        """SELECT b.*, s.date, s.time_start, s.service_id, sv.name as service_name,
                  sv.price, c.name as client_name, c.phone as client_phone, c.tg_id
           FROM bookings b
           JOIN slots s ON b.slot_id = s.id
           JOIN services sv ON s.service_id = sv.id
           JOIN clients c ON b.client_id = c.id
           WHERE b.id = ?""",
        (booking_id,),
    )
    return await cursor.fetchone()


async def cancel_booking(conn: aiosqlite.Connection, booking_id: int) -> bool:
    """
    Отменяет бронь: статус → 'cancelled', слот освобождается.
    """
    cursor = await conn.execute(
        "SELECT slot_id, status FROM bookings WHERE id = ?", (booking_id,)
    )
    booking = await cursor.fetchone()
    if not booking:
        return False
    if booking["status"] == "cancelled":
        return False

    await conn.execute(
        "UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,)
    )
    await release_slot(conn, booking["slot_id"])
    await conn.commit()
    logger.info("❌ Бронь #%d отменена", booking_id)
    return True


async def update_booking_status(
    conn: aiosqlite.Connection, booking_id: int, status: str
) -> bool:
    """
    Обновляет статус брони: 'completed' (пришёл) или 'no_show' (не пришёл).
    Если completed — увеличивает счётчик посещений клиента.
    """
    valid = {"completed", "no_show"}
    if status not in valid:
        raise ValueError(f"Недопустимый статус: {status}")

    cursor = await conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,))
    booking = await cursor.fetchone()
    if not booking:
        return False

    await conn.execute(
        "UPDATE bookings SET status = ? WHERE id = ?", (status, booking_id)
    )
    await conn.commit()

    if status == "completed":
        await increment_visits(conn, booking["client_id"])

    logger.info("📌 Бронь #%d → статус %s", booking_id, status)
    return True


# ─── Запросы для админки ─────────────────────────────────────────────────────

async def get_bookings_by_date(
    conn: aiosqlite.Connection, date_str: str
) -> list[aiosqlite.Row]:
    """Все брони на указанную дату с полными данными клиента и услуги."""
    cursor = await conn.execute(
        """SELECT b.id, b.status, b.created_at,
                  s.date, s.time_start,
                  sv.name as service_name, sv.price,
                  c.name as client_name, c.phone, c.total_visits, c.tg_id
           FROM bookings b
           JOIN slots s ON b.slot_id = s.id
           JOIN services sv ON s.service_id = sv.id
           JOIN clients c ON b.client_id = c.id
           WHERE s.date = ?
           ORDER BY s.time_start""",
        (date_str,),
    )
    return await cursor.fetchall()


async def get_stats(conn: aiosqlite.Connection, days: int) -> dict:
    """
    Статистика записей за последние N дней:
    - total, completed, cancelled, no_show, booked: количество
    - revenue: сумма завершённых записей
    """
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    cursor = await conn.execute(
        """SELECT b.status, COUNT(*) as cnt, COALESCE(SUM(sv.price), 0) as revenue
           FROM bookings b
           JOIN slots s ON b.slot_id = s.id
           JOIN services sv ON s.service_id = sv.id
           WHERE s.date >= ?
           GROUP BY b.status""",
        (since,),
    )
    rows = await cursor.fetchall()
    result = {"total": 0, "completed": 0, "cancelled": 0, "no_show": 0, "booked": 0, "revenue": 0}
    for r in rows:
        result[r["status"]] = r["cnt"]
        result["total"] += r["cnt"]
        if r["status"] == "completed":
            result["revenue"] = r["revenue"]
    return result


async def get_today_booked_slots(
    conn: aiosqlite.Connection,
) -> list[aiosqlite.Row]:
    """
    Возвращает забронированные слоты на сегодня для отправки напоминаний.
    Фильтрует по времени: ±15 минут от «через 2 часа».
    """
    now = datetime.now()
    target_time = (now + timedelta(hours=2)).strftime("%H:%M")
    today_str = now.strftime("%Y-%m-%d")

    cursor = await conn.execute(
        """SELECT b.id as booking_id, b.client_id, s.time_start,
                  sv.name as service_name, sv.price,
                  c.tg_id, c.name as client_name
           FROM bookings b
           JOIN slots s ON b.slot_id = s.id
           JOIN services sv ON s.service_id = sv.id
           JOIN clients c ON b.client_id = c.id
           WHERE s.date = ? AND b.status = 'booked'
                 AND s.time_start BETWEEN ? AND ?""",
        (today_str, target_time, (now + timedelta(hours=2, minutes=15)).strftime("%H:%M")),
    )
    return await cursor.fetchall()
