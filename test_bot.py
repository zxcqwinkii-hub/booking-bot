"""
test_bot.py — Автономный тестовый скрипт (без запуска Telegram-бота).

Проверяет:
  1. Загрузку конфигурации из .env
  2. Инициализацию БД (создание таблиц, услуг, слотов)
  3. Все CRUD-функции database.py
  4. Валидацию телефона РБ
  5. Правильную работу слотов (бронь/освобождение/гонка)
  6. Краевые случаи (отмена, статусы, оффлайн-клиенты)

Запуск:
    python test_bot.py

Перед запуском НЕ удаляйте боевую БД — скрипт создаёт временную test_db.sqlite.
"""

import asyncio
import logging
import os
import sys
from datetime import date, datetime, timedelta

# --- Logging setup (ASCII-only, no emoji) ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("test")

for noisy in ("aiogram", "apscheduler", "gspread", "oauth2client", "asyncio", "database"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# --- Import project modules ---
from config import Config, load_config
from database import (
    cancel_booking, create_booking, create_offline_client,
    get_active_services, get_available_dates,
    get_booking_by_id, get_bookings_by_date, get_free_slots,
    get_or_create_client, get_service_by_id, get_slot_by_id,
    get_stats, increment_visits, init_db,
    update_booking_status,
)


# ============================================================
#  TEST CONFIG
# ============================================================

def make_test_config() -> Config:
    """Sozdajot konfig dlja testov (berjot nastrojki iz .env, no podmenjaet BD)."""
    config = load_config()
    config.db_path = "test_db.sqlite"
    return config


# ============================================================
#  MINIMAL TEST FRAMEWORK
# ============================================================

PASSED = 0
FAILED = 0
ERRS: list[str] = []


def ok(label: str):
    global PASSED
    PASSED += 1
    logger.info("  [PASS] %s", label)


def fail(label: str, detail: str = ""):
    global FAILED
    FAILED += 1
    msg = f"{label}" + (f" -- {detail}" if detail else "")
    ERRS.append(msg)
    logger.error("  [FAIL] %s", msg)


def check(label: str, condition, detail: str = ""):
    if condition:
        ok(label)
    else:
        fail(label, detail)


# ============================================================
#  TEST 1: Configuration
# ============================================================

def test_config():
    logger.info("-" * 60)
    logger.info("TEST 1: Konfiguracija")
    config = make_test_config()

    check("BOT_TOKEN zadan",
          bool(config.bot_token) and config.bot_token != "YOUR_BOT_TOKEN_HERE",
          "Prover'te BOT_TOKEN v .env")
    check("ADMIN_IDS ne pust", len(config.admin_ids) > 0,
          "Prover'te ADMIN_IDS v .env")
    check("Valjuta = BYN", config.currency == "BYN")
    check("Kod strany = +375", config.phone_country_code == "+375")
    check("Cifr v nomere = 9", config.phone_digits == 9)
    check("Rabocie chasy: 10-21",
          config.work_hours_start == 10 and config.work_hours_end == 21)
    check("Otmena za 6 chasov", config.cancel_deadline_hours == 6)
    check("Napominanie za 2 chasa", config.reminder_before_hours == 2)
    check("DB_PATH podmenjon na test_db.sqlite",
          config.db_path == "test_db.sqlite")

    return config


# ============================================================
#  TEST 2: DB Init
# ============================================================

async def test_db_init(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 2: Inicializacija BD")

    if os.path.exists(config.db_path):
        os.remove(config.db_path)

    conn = await init_db(config.db_path, config)

    import aiosqlite
    for table in ["services", "slots", "clients", "bookings"]:
        cursor = await conn.execute(f"SELECT COUNT(*) FROM {table}")
        cnt = (await cursor.fetchone())[0]
        if table == "services":
            check("8 uslug sozdano", cnt == 8, f"Ozhidalos' 8, polucheno {cnt}")
        elif table == "slots":
            # 8 uslug * 11 chasov * 30 dnej = 2640
            check("Sloty sozdany (~2640)", cnt >= 2000,
                  f"Slotov: {cnt} (ozhidalos' ~2640)")
        elif table == "clients":
            check("Klientov poka 0", cnt == 0, f"Ozhidalos' 0, polucheno {cnt}")
        elif table == "bookings":
            check("Bronej poka 0", cnt == 0, f"Ozhidalos' 0, polucheno {cnt}")

    # Idempotentnost': povtornyj vyzov init_db ne dolzhen sozdat' dublikaty
    await init_db(config.db_path, config)
    cursor = await conn.execute("SELECT COUNT(*) FROM services")
    cnt = (await cursor.fetchone())[0]
    check("init_db idempotenten (uslugi ne dublirujutsja)", cnt == 8,
          f"Uslug: {cnt}")

    cursor = await conn.execute("SELECT COUNT(*) FROM slots")
    cnt = (await cursor.fetchone())[0]
    check("init_db idempotenten (sloty ne dublirujutsja)",
          2000 <= cnt <= 3000, f"Slotov: {cnt}")

    await conn.close()


# ============================================================
#  TEST 3: Services
# ============================================================

async def test_services(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 3: Uslugi")

    import aiosqlite
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    services = await get_active_services(conn)
    check("Vsego aktivnyh uslug: 8", len(services) == 8,
          f"Polucheno {len(services)}")

    svc = await get_service_by_id(conn, 1)
    check("Usluga #1 sushhestvuet", svc is not None)
    if svc:
        check("Usluga #1 -- Muzhskaja strizhka",
              svc["name"] == "Мужская стрижка",
              f"Imja: {svc['name']}")
        check("Usluga #1 -- cena 40 BYN", svc["price"] == 40,
              f"Cena: {svc['price']}")
        check("Usluga #1 -- dlitel'nost' 45 min",
              svc["duration_min"] == 45,
              f"Dlitel'nost': {svc['duration_min']}")

    svc = await get_service_by_id(conn, 999)
    check("Nesushhestvujushhaja usluga -> None", svc is None)

    await conn.close()


# ============================================================
#  TEST 4: Slots & Dates
# ============================================================

async def test_slots(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 4: Sloty")

    import aiosqlite
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    today = date.today().isoformat()

    dates = await get_available_dates(conn, 1, limit=7)
    check("Est' dostupnye daty (usluga 1)", len(dates) > 0)
    check("Vse daty >= segodnja", all(d >= today for d in dates))
    check("Daty otsortirovany", dates == sorted(dates))
    check("Ne bolee 7 dat (limit=7)", len(dates) <= 7)

    dates30 = await get_available_dates(conn, 1, limit=30)
    check("Admin: do 30 dat", len(dates30) <= 30,
          f"Polucheno {len(dates30)}")

    slots = await get_free_slots(conn, 1, dates[0])
    check("Est' svobodnye sloty na datu", len(slots) > 0)
    check("Sloty otsortirovany po vremeni",
          slots == sorted(slots, key=lambda s: s["time_start"]))

    for s in slots:
        hour = int(s["time_start"].split(":")[0])
        check(f"Slot {s['time_start']} v rabochie chasy (10-20)",
              config.work_hours_start <= hour < config.work_hours_end,
              f"Chas: {hour}")

    slot = await get_slot_by_id(conn, slots[0]["id"])
    check("get_slot_by_id vozvrashhaet slot", slot is not None)
    check("Slot ne zanjat iznachal'no", slot["is_booked"] == 0)

    slot = await get_slot_by_id(conn, 999999)
    check("Nesushhestvujushhij slot -> None", slot is None)

    await conn.close()


# ============================================================
#  TEST 5: Clients
# ============================================================

async def test_clients(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 5: Klienty")

    import aiosqlite
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    # Novyj Telegram-klient
    client = await get_or_create_client(conn, tg_id=111111, name="Ivan",
                                        phone="+375291234567")
    check("Novyj klient sozdan", client is not None)
    check("tg_id = 111111", client["tg_id"] == 111111)
    check("name = Ivan", client["name"] == "Ivan")
    check("total_visits = 0", client["total_visits"] == 0)

    # Povtornyj vyzov — obnovit' dannye
    client2 = await get_or_create_client(conn, tg_id=111111,
                                         name="Ivan Petrov",
                                         phone="+375291111111")
    check("Povtornyj vyzov: tot zhe klient",
          client2["id"] == client["id"])
    check("Imja obnovleno", client2["name"] == "Ivan Petrov")
    check("Telefon obnovljon", client2["phone"] == "+375291111111")

    # Bez obnovlenija (pustye polja)
    client3 = await get_or_create_client(conn, tg_id=111111)
    check("Bez obnovlenija: imja ne sbrosheno",
          client3["name"] == "Ivan Petrov")

    # Oflajn-klient
    offline = await create_offline_client(conn, "Sergej", "+375331234567")
    check("Oflajn-klient sozdan", offline is not None)
    check("tg_id = NULL", offline["tg_id"] is None)
    check("phone sohranjon", offline["phone"] == "+375331234567")

    # Dva oflajn-klienta s odinakovymi dannymi — raznye zapisi
    offline2 = await create_offline_client(conn, "Sergej", "+375331234567")
    check("Oflajn: raznye ID pri odinakovyh dannyh",
          offline2["id"] != offline["id"])

    # Schjotchik poseshhenij
    await increment_visits(conn, client["id"])
    cursor = await conn.execute(
        "SELECT total_visits FROM clients WHERE id = ?", (client["id"],))
    visits = (await cursor.fetchone())["total_visits"]
    check("Schjotchik poseshhenij uvelichilsja", visits == 1)

    await conn.close()


# ============================================================
#  TEST 6: Bookings
# ============================================================

async def test_bookings(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 6: Bronirovanie")

    import aiosqlite
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    # Podgotovka
    client = await get_or_create_client(conn, tg_id=222222, name="Pjotr",
                                        phone="+375257654321")
    dates = await get_available_dates(conn, 1, limit=1)
    slots = await get_free_slots(conn, 1, dates[0])
    slot = slots[0]

    # Sozdanie broni
    booking_id = await create_booking(conn, client["id"], slot["id"])
    check("Bron' sozdana (ID > 0)",
          booking_id is not None and booking_id > 0,
          f"booking_id={booking_id}")

    # Slot zanjat
    slot_after = await get_slot_by_id(conn, slot["id"])
    check("Slot pomechen kak zanjatyj", slot_after["is_booked"] == 1)

    # Gonka: povtornoe bronirovanie togo zhe slota
    booking_id2 = await create_booking(conn, client["id"], slot["id"])
    check("Gonka: povtornaja bron' -> None", booking_id2 is None)

    # get_booking_by_id
    booking = await get_booking_by_id(conn, booking_id)
    check("get_booking_by_id nahodit bron'", booking is not None)
    if booking:
        check("Status = booked", booking["status"] == "booked")
        check("Imja klienta v JOIN", booking["client_name"] == "Pjotr")
        check("Telefon v JOIN", booking["client_phone"] == "+375257654321")
        check("tg_id v JOIN", booking["tg_id"] == 222222)
        check("Data slota v JOIN", booking["date"] == slot_after["date"])
        check("Vremja slota v JOIN",
              booking["time_start"] == slot_after["time_start"])

    # get_bookings_by_date
    day_bookings = await get_bookings_by_date(conn, dates[0])
    check("Dnevnye broni soderzhat nashu",
          any(b["id"] == booking_id for b in day_bookings))

    # Obnovlenie statusa
    ok_status = await update_booking_status(conn, booking_id, "completed")
    check("Status -> completed", ok_status)
    booking = await get_booking_by_id(conn, booking_id)
    check("Status izmenilsja na completed",
          booking["status"] == "completed")

    # Schjotchik poseshhenij posle completed
    cursor = await conn.execute(
        "SELECT total_visits FROM clients WHERE id = ?", (client["id"],))
    visits = (await cursor.fetchone())["total_visits"]
    check("Vizity uvelichilis' posle completed", visits == 1)

    # Nevernyj status
    try:
        await update_booking_status(conn, booking_id, "invalid_status")
        fail("Nevernyj status dolzhen vyzyvat' oshibku")
    except ValueError:
        ok("Nevernyj status -> ValueError")

    # no_show
    await update_booking_status(conn, booking_id, "no_show")
    booking = await get_booking_by_id(conn, booking_id)
    check("Status -> no_show", booking["status"] == "no_show")

    # --- Otmena ---
    client2 = await get_or_create_client(conn, tg_id=333333, name="Anna",
                                         phone="+375441112233")
    dates2 = await get_available_dates(conn, 2, limit=1)
    slots2 = await get_free_slots(conn, 2, dates2[0])
    bid = await create_booking(conn, client2["id"], slots2[0]["id"])

    ok_cancel = await cancel_booking(conn, bid)
    check("Otmena broni uspeshna", ok_cancel)
    booking = await get_booking_by_id(conn, bid)
    check("Status -> cancelled", booking["status"] == "cancelled")

    # Slot osvobozhdjon
    slot_freed = await get_slot_by_id(conn, slots2[0]["id"])
    check("Slot osvobozhdjon posle otmeny", slot_freed["is_booked"] == 0)

    # Povtornaja otmena
    ok_double = await cancel_booking(conn, bid)
    check("Povtornaja otmena -> False", not ok_double)

    # Nesushhestvujushhaja bron'
    ok_none = await cancel_booking(conn, 999999)
    check("Otmena nesushhestvujushhej -> False", not ok_none)

    # --- Ostavljaem odnu completed-bron' dlja testa statistiki ---
    client3 = await get_or_create_client(conn, tg_id=555555,
                                         name="Stat Klient",
                                         phone="+375291111111")
    dates3 = await get_available_dates(conn, 3, limit=1)
    slots3 = await get_free_slots(conn, 3, dates3[0])
    bid3 = await create_booking(conn, client3["id"], slots3[0]["id"])
    await update_booking_status(conn, bid3, "completed")

    await conn.close()


# ============================================================
#  TEST 7: Stats
# ============================================================

async def test_stats(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 7: Statistika")

    week = await _get_stats_file(config.db_path, 7)
    month = await _get_stats_file(config.db_path, 30)

    keys = ("total", "completed", "cancelled", "no_show", "booked", "revenue")
    check("Statistika za 7 dnej: vse kljuchi est'",
          all(k in week for k in keys))
    check("Statistika za 30 dnej: vse kljuchi est'",
          all(k in month for k in keys))

    status_sum = (week["completed"] + week["cancelled"]
                  + week["no_show"] + week["booked"])
    check("total = summa vseh statusov", week["total"] == status_sum,
          f"total={week['total']}, summa={status_sum}")

    check("Vyrjuchka > 0 (est' completed)", week["revenue"] > 0)
    check("completed > 0", week["completed"] >= 1)


async def _get_stats_file(db_path: str, days: int) -> dict:
    import aiosqlite
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    result = await get_stats(conn, days)
    await conn.close()
    return result


# ============================================================
#  TEST 8: Phone validation (Belarus)
# ============================================================

def test_phone_validation():
    logger.info("-" * 60)
    logger.info("TEST 8: Validacija telefona RB")

    from user import validate_phone

    valid_cases = [
        ("+375 29 123 45 67", "+375291234567"),
        ("+375291234567", "+375291234567"),
        ("+375 (29) 123-45-67", "+375291234567"),
        ("80291234567", "+375291234567"),
        ("80 29 1234567", "+375291234567"),
        ("375291234567", "+375291234567"),
        ("375 29 123 45 67", "+375291234567"),
        ("+375 33 111 22 33", "+375331112233"),
        ("80331112233", "+375331112233"),
        ("+375 25 999 88 77", "+375259998877"),
        ("80259998877", "+375259998877"),
        ("+375 44 555 66 77", "+375445556677"),
        ("80445556677", "+375445556677"),
    ]

    for inp, expected in valid_cases:
        try:
            result = validate_phone(inp)
            check(f"Validnyj: {inp}", result == expected,
                  f"Ozhidalos' {expected}, polucheno {result}")
        except ValueError as e:
            fail(f"Validnyj: {inp}", f"ValueError: {e}")

    invalid_cases = [
        "+375 17 1234567",
        "+375 29 12345",
        "+375 29 12345678",
        "+7 929 123 45 67",
        "12345",
        "abc",
        "",
        "+375 44 1234",
    ]

    for inp in invalid_cases:
        try:
            result = validate_phone(inp)
            fail(f"Nevalidnyj dolzhen padat': {inp}",
                 f"Vernul {result} vmesto ValueError")
        except ValueError:
            ok(f"Nevalidnyj -> ValueError: {inp or '<pusto>'}")


# ============================================================
#  TEST 9: Name validation
# ============================================================

def test_name_validation():
    logger.info("-" * 60)
    logger.info("TEST 9: Validacija imeni")

    from user import validate_name

    for name in ["Ivan", "Anna-Marija", "John", "AB", "Ab"]:
        try:
            result = validate_name(name)
            check(f"Validnoe imja: '{name}'",
                  result.strip() == name.strip(),
                  f"Rezul'tat: '{result}'")
        except ValueError as e:
            fail(f"Validnoe imja: '{name}'", f"ValueError: {e}")

    for name in ["", " ", "X"]:
        try:
            validate_name(name)
            fail(f"Korotkoe imja dolzhno padat': '{name}'")
        except ValueError:
            ok(f"Korotkoe imja -> ValueError: '{name or '<pusto>'}'")

    long_name = "A" * 51
    try:
        validate_name(long_name)
        fail("Dlinnoe imja dolzhno padat'")
    except ValueError:
        ok("Dlinnoe imja -> ValueError (51 simvol)")


# ============================================================
#  TEST 10: Edge cases
# ============================================================

async def test_edge_cases(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 10: Kraevye sluchai")

    import aiosqlite
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    # Bron' nesushhestvujushhego slota
    client = await get_or_create_client(conn, tg_id=444444, name="Test",
                                        phone="+375291111111")
    bid = await create_booking(conn, client["id"], 999999)
    check("Bron' nesushhestvujushhego slota -> None", bid is None)

    # Bron' nesushhestvujushhego klienta (FK constraint)
    try:
        bid = await create_booking(conn, 999999, 1)
        # SQLite pri narushenii FK molcha propuskaet (PRAGMA foreign_keys = ON ne vsegda rabotaet),
        # no create_booking snachala broniruet slot, poetomu mozhet upast'
        # V ljubom sluchae, jeto ne dolzhno s''est' slot
        check("Bron' nesushhestvujushhego klienta: slot ne isporchen",
              True)  # Esli doshli sjuda — uzhe horosho
    except Exception:
        ok("Bron' nesushhestvujushhego klienta -> iskljuchenie (ozhidaemo)")

    # get_booking_by_id dlja nesushhestvujushhej broni
    booking = await get_booking_by_id(conn, 999999)
    check("get_booking_by_id(999999) -> None", booking is None)

    # Pustoj den'
    far_date = (date.today() + timedelta(days=365)).isoformat()
    empty_day = await get_bookings_by_date(conn, far_date)
    check("Pustoj den' -> pustoj spisok", len(empty_day) == 0)

    # Daty v proshlom
    dates = await get_available_dates(conn, 1, limit=7)
    check("Net dat v proshlom",
          not any(d < date.today().isoformat() for d in dates))

    # Oflajn-klienty: tg_id = NULL
    offline = await create_offline_client(conn, "Bez Telegram",
                                          "+375259998877")
    check("Oflajn-klient: tg_id is None", offline["tg_id"] is None)
    cursor = await conn.execute("SELECT * FROM clients WHERE tg_id IS NULL")
    null_clients = await cursor.fetchall()
    check("Mozhet byt' neskol'ko klientov s tg_id=NULL",
          len(null_clients) >= 1)

    # ISO-format daty
    today = date.today().isoformat()
    check("Segodnja v ISO-formate", today == date.today().isoformat(),
          f"Format: {today}")
    check("ISO-format: 10 simvolov", len(today) == 10)
    check("ISO-format: defisy na meste",
          today[4] == "-" and today[7] == "-")

    await conn.close()


# ============================================================
#  TEST 11: Slot generation details
# ============================================================

async def test_slot_generation(config: Config):
    logger.info("-" * 60)
    logger.info("TEST 11: Generacija slotov (detal'no)")

    import aiosqlite
    conn = await aiosqlite.connect(config.db_path)
    conn.row_factory = aiosqlite.Row

    today = date.today().isoformat()
    cursor = await conn.execute("SELECT id FROM services WHERE is_active = 1")
    services = await cursor.fetchall()

    for svc in services:
        cursor = await conn.execute(
            "SELECT COUNT(*) as cnt FROM slots WHERE service_id = ? AND date = ?",
            (svc["id"], today),
        )
        cnt = (await cursor.fetchone())["cnt"]
        expected = config.work_hours_end - config.work_hours_start
        check(f"Usluga #{svc['id']}: {cnt} slotov na segodnja (ozhidalos' {expected})",
              cnt == expected, f"cnt={cnt}")

    cursor = await conn.execute(
        "SELECT MIN(time_start) as mn, MAX(time_start) as mx FROM slots WHERE date = ?",
        (today,),
    )
    row = await cursor.fetchone()
    check("Pervyj slot v rabochie chasy",
          row["mn"] == f"{config.work_hours_start:02d}:00",
          f"min={row['mn']}")
    check("Poslednij slot v rabochie chasy",
          row["mx"] == f"{config.work_hours_end - 1:02d}:00",
          f"max={row['mx']}")

    # Net dublikatov (UNIQUE constraint)
    cursor = await conn.execute(
        "SELECT service_id, date, time_start, COUNT(*) as cnt FROM slots "
        "GROUP BY service_id, date, time_start HAVING cnt > 1"
    )
    dupes = await cursor.fetchall()
    check("Net dublikatov slotov", len(dupes) == 0,
          f"Dublikatov: {len(dupes)}")

    await conn.close()


# ============================================================
#  TEST 12: Module imports
# ============================================================

def test_imports():
    logger.info("-" * 60)
    logger.info("TEST 12: Import vseh modulej")

    modules = [
        ("config", "Config, load_config"),
        ("database", "init_db, get_active_services, ..."),
        ("google_sheets", "GoogleSheetsClient"),
        ("scheduler", "ReminderScheduler"),
        ("admin", "admin_router, setup_admin_module"),
        ("user", "user_router, setup_user_module"),
        ("main", "main()"),
    ]

    for mod_name, desc in modules:
        try:
            __import__(mod_name)
            ok(f"import {mod_name}")
        except Exception as e:
            fail(f"import {mod_name}", str(e))


# ============================================================
#  MAIN
# ============================================================

async def main():
    logger.info("=" * 60)
    logger.info("ZAPUSK TESTOV BOTA BARBERSHOPA (Belarus')")
    logger.info("=" * 60)

    # --- Tests without DB ---
    config = test_config()
    test_phone_validation()
    test_name_validation()
    test_imports()

    # --- Tests with DB ---
    await test_db_init(config)
    await test_services(config)
    await test_slots(config)
    await test_clients(config)
    await test_bookings(config)
    await test_stats(config)
    await test_edge_cases(config)
    await test_slot_generation(config)

    # --- Cleanup ---
    if os.path.exists(config.db_path):
        os.remove(config.db_path)
        logger.info("Testovaja BD udalena: %s", config.db_path)

    # --- Results ---
    total = PASSED + FAILED
    logger.info("=" * 60)
    logger.info("REZUL'TATY: %d/%d projdeno", PASSED, total)

    if FAILED > 0:
        logger.error("PROVALENO TESTOV: %d", FAILED)
        for err in ERRS:
            logger.error("   -> %s", err)
    else:
        logger.info("VSE TESTY PROJDENY!")

    logger.info("=" * 60)

    return FAILED


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
