"""
scheduler.py — Асинхронный планировщик напоминаний на базе APScheduler.
Каждые 5 минут проверяет записи, которые начинаются через 2 часа,
и отправляет клиентам напоминания в Telegram.

Также при запуске бота сканирует ВСЕ будущие брони и ставит
одноразовые задачи на точное время напоминания.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger
from aiogram import Bot
import aiosqlite

from config import Config
from database import get_today_booked_slots, generate_slots

logger = logging.getLogger(__name__)


class ReminderScheduler:
    """
    Планировщик напоминаний. Работает в двух режимах:
    1. При старте — ставит одноразовые задачи для всех будущих записей.
    2. Периодически (раз в 5 мин) — проверяет записи на сегодня.
    """

    def __init__(self, bot: Bot, config: Config, db_path: str):
        self.bot = bot
        self.config = config
        self.db_path = db_path
        self.scheduler = AsyncIOScheduler()
        self._sent_reminders: set[int] = set()  # ID броней, по которым уже отправлено

    async def _get_conn(self) -> aiosqlite.Connection:
        """Создаёт новое соединение с БД (требуется для APScheduler, т.к. он в другом потоке)."""
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        return conn

    async def send_reminder(self, booking_id: int):
        """
        Отправляет напоминание клиенту о скорой записи.
        Извлекает данные из БД по ID брони.
        """
        conn = await self._get_conn()
        try:
            cursor = await conn.execute(
                """SELECT b.id, s.date, s.time_start, sv.name as service_name,
                          c.tg_id, c.name as client_name
                   FROM bookings b
                   JOIN slots s ON b.slot_id = s.id
                   JOIN services sv ON s.service_id = sv.id
                   JOIN clients c ON b.client_id = c.id
                   WHERE b.id = ? AND b.status = 'booked'""",
                (booking_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return
            # Оффлайн-записи (tg_id=NULL) — пропускаем, некому отправлять
            if row["tg_id"] is None:
                return

            # Форматируем дату
            try:
                dt = datetime.strptime(row["date"], "%Y-%m-%d")
                date_display = dt.strftime("%d.%m.%Y")
            except ValueError:
                date_display = row["date"]

            text = (
                f"🔔 <b>Напоминание о записи!</b>\n\n"
                f"📅 <b>Дата:</b> {date_display}\n"
                f"⏰ <b>Время:</b> {row['time_start']}\n"
                f"💈 <b>Услуга:</b> {row['service_name']}\n\n"
                f"Ждём вас через 2 часа в нашем барбершопе!\n"
                f"Если не сможете прийти — отмените запись в боте."
            )
            await self.bot.send_message(row["tg_id"], text, parse_mode="HTML")
            self._sent_reminders.add(booking_id)
            logger.info("🔔 Напоминание отправлено: бронь #%d → tg_id=%d", booking_id, row["tg_id"])
        except Exception as e:
            logger.error("❌ Ошибка отправки напоминания для брони #%d: %s", booking_id, e)
        finally:
            await conn.close()

    async def check_upcoming_bookings(self):
        """
        Периодическая задача: ищет брони на сегодня, которые начинаются
        через 2 часа, и отправляет напоминания.
        """
        conn = await self._get_conn()
        try:
            now = datetime.now()
            target_start = (now + timedelta(hours=self.config.reminder_before_hours)).strftime("%H:%M")
            target_end = (now + timedelta(hours=self.config.reminder_before_hours, minutes=15)).strftime("%H:%M")
            today_str = now.strftime("%Y-%m-%d")

            cursor = await conn.execute(
                """SELECT b.id as booking_id
                   FROM bookings b
                   JOIN slots s ON b.slot_id = s.id
                   WHERE s.date = ? AND b.status = 'booked'
                         AND s.time_start BETWEEN ? AND ?""",
                (today_str, target_start, target_end),
            )
            rows = await cursor.fetchall()
            for row in rows:
                bid = row["booking_id"]
                if bid not in self._sent_reminders:
                    await self.send_reminder(bid)
        except Exception as e:
            logger.error("❌ Ошибка в check_upcoming_bookings: %s", e)
        finally:
            await conn.close()

    async def schedule_all_future_reminders(self):
        """
        При старте бота: находит все будущие подтверждённые брони и
        ставит для каждой одноразовое задание на отправку напоминания.
        """
        conn = await self._get_conn()
        try:
            now = datetime.now()
            cursor = await conn.execute(
                """SELECT b.id, s.date, s.time_start
                   FROM bookings b
                   JOIN slots s ON b.slot_id = s.id
                   WHERE b.status = 'booked'
                   ORDER BY s.date, s.time_start""",
            )
            rows = await cursor.fetchall()
            scheduled = 0
            for row in rows:
                try:
                    slot_dt = datetime.strptime(
                        f"{row['date']} {row['time_start']}", "%Y-%m-%d %H:%M"
                    )
                    remind_at = slot_dt - timedelta(hours=self.config.reminder_before_hours)
                    if remind_at > now:
                        self.scheduler.add_job(
                            self.send_reminder,
                            trigger=DateTrigger(run_date=remind_at),
                            args=[row["id"]],
                            id=f"remind_{row['id']}",
                            replace_existing=True,
                            misfire_grace_time=300,
                        )
                        scheduled += 1
                except ValueError:
                    continue
            logger.info("📅 Запланировано напоминаний при старте: %d", scheduled)
        except Exception as e:
            logger.error("❌ Ошибка в schedule_all_future_reminders: %s", e)
        finally:
            await conn.close()

    async def generate_daily_slots(self):
        """
        Ежедневная задача: добавляет слоты на 31-й день от сегодня,
        поддерживая скользящее окно в 31 день. INSERT OR IGNORE
        гарантирует, что существующие слоты не дублируются.
        """
        conn = await self._get_conn()
        try:
            created = await generate_slots(conn, self.config, days=31)
            if created > 0:
                logger.info("🔄 Догенерация слотов: +%d новых", created)
        except Exception as e:
            logger.error("❌ Ошибка догенерации слотов: %s", e)
        finally:
            await conn.close()

    def start(self):
        """Запускает планировщик."""
        # Периодическая проверка напоминаний каждые 5 минут
        self.scheduler.add_job(
            self.check_upcoming_bookings,
            trigger=IntervalTrigger(minutes=5),
            id="check_upcoming",
            replace_existing=True,
            misfire_grace_time=60,
        )
        # Ежедневная догенерация слотов (в 1 час ночи)
        from apscheduler.triggers.cron import CronTrigger
        self.scheduler.add_job(
            self.generate_daily_slots,
            trigger=CronTrigger(hour=1, minute=7),
            id="generate_slots_daily",
            replace_existing=True,
            misfire_grace_time=3600,
        )
        self.scheduler.start()
        logger.info("⏰ Планировщик напоминаний запущен")

    async def schedule_single_reminder(self, booking_id: int, slot_date: str, slot_time: str):
        """
        Планирует напоминание для одной новой записи.
        Вызывается сразу после создания брони.
        """
        try:
            slot_dt = datetime.strptime(f"{slot_date} {slot_time}", "%Y-%m-%d %H:%M")
            remind_at = slot_dt - timedelta(hours=self.config.reminder_before_hours)
            if remind_at > datetime.now():
                self.scheduler.add_job(
                    self.send_reminder,
                    trigger=DateTrigger(run_date=remind_at),
                    args=[booking_id],
                    id=f"remind_{booking_id}",
                    replace_existing=True,
                    misfire_grace_time=300,
                )
                logger.info("🔔 Напоминание для брони #%d запланировано на %s", booking_id, remind_at)
        except Exception as e:
            logger.error("❌ Ошибка планирования напоминания #%d: %s", booking_id, e)
