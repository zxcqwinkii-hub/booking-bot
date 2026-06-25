"""
admin.py — Административная панель бота барбершопа (Беларусь).
Доступ только для пользователей из ADMIN_IDS.

Возможности:
  - /admin — меню админа
  - Просмотр записей на сегодня / завтра / выбор даты
  - Отметка «пришёл» / «не пришёл» / «отменить»
  - /stats — статистика за неделю / месяц
  - ➕ Ручная запись оффлайн-клиента
"""

import asyncio
import logging
import re
from datetime import date, datetime, timedelta

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import Config
from database import (
    cancel_booking, create_booking, create_offline_client,
    get_active_services, get_available_dates, get_booking_by_id,
    get_bookings_by_date, get_free_slots, get_service_by_id,
    get_slot_by_id, get_stats, update_booking_status,
)
from google_sheets import GoogleSheetsClient, sheets_add_booking, sheets_update_status

logger = logging.getLogger(__name__)

admin_router = Router(name="admin")

config: Config = None  # type: ignore
gs_client: GoogleSheetsClient = None  # type: ignore
bot_ref: "Bot" = None  # type: ignore


def setup_admin_module(cfg: Config, gs: GoogleSheetsClient, bot):
    global config, gs_client, bot_ref
    config = cfg
    gs_client = gs
    bot_ref = bot


def is_admin(user_id: int) -> bool:
    return user_id in config.admin_ids


def format_date_display(iso_date: str) -> str:
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso_date


def fmt_price(price: int) -> str:
    return f"{price} {config.currency}"


# ─── Валидация телефона РБ (такая же, как в user.py) ──────────────────────

PHONE_CLEAN_RE = re.compile(r"[^\d+]")


def validate_phone_rb(phone: str) -> str:
    phone = phone.strip()
    digits_only = PHONE_CLEAN_RE.sub("", phone)
    if digits_only.startswith("+"):
        digits_only = digits_only[1:]
    if digits_only.startswith("80"):
        digits_only = "375" + digits_only[2:]
    elif digits_only.startswith("0") and len(digits_only) == 10:
        digits_only = "375" + digits_only[1:]
    if len(digits_only) == 9 and digits_only.startswith(("25", "29", "33", "44")):
        digits_only = "375" + digits_only
    if not re.match(r"^375(25|29|33|44)\d{7}$", digits_only):
        raise ValueError(
            "Некорректный номер РБ. Ожидается +375 (29/33/25/44) XXX-XX-XX"
        )
    return "+" + digits_only


# ─── Состояния FSM для ручной записи ───────────────────────────────────────

class AdminBookingForm(StatesGroup):
    choosing_service = State()
    choosing_date = State()
    choosing_slot = State()
    entering_name = State()
    entering_phone = State()
    confirming = State()


# ─── Клавиатуры ─────────────────────────────────────────────────────────────

def admin_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="📋 Записи на сегодня", callback_data="admin:today")
    builder.button(text="📅 Записи на завтра", callback_data="admin:tomorrow")
    builder.button(text="➕ Новая запись (оффлайн)", callback_data="admin:new_booking")
    builder.button(text="📊 Статистика", callback_data="admin:stats")
    builder.button(text="🔍 Выбрать дату", callback_data="admin:pick_date")
    builder.adjust(1)
    return builder.as_markup()


def booking_actions_keyboard(booking_id: int, current_status: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if current_status == "booked":
        builder.button(text="✅ Клиент пришёл", callback_data=f"adm_act:complete:{booking_id}")
        builder.button(text="🚫 Не пришёл", callback_data=f"adm_act:noshow:{booking_id}")
        builder.button(text="❌ Отменить", callback_data=f"adm_act:cancel:{booking_id}")
    elif current_status == "completed":
        builder.button(text="🚫 Перевести в «не пришёл»", callback_data=f"adm_act:noshow:{booking_id}")
    elif current_status == "no_show":
        builder.button(text="✅ Перевести в «пришёл»", callback_data=f"adm_act:complete:{booking_id}")
    builder.button(text="🔙 Назад", callback_data="admin:back")
    builder.adjust(1)
    return builder.as_markup()


def build_services_keyboard_admin(services: list, prefix: str = "adm_svc") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for svc in services:
        label = f"{svc['name']} — {fmt_price(svc['price'])} ({svc['duration_min']} мин)"
        builder.button(text=label, callback_data=f"{prefix}:{svc['id']}")
    builder.button(text="🔙 Отмена", callback_data="admin:cancel_manual")
    builder.adjust(1)
    return builder.as_markup()


def build_dates_keyboard_admin(dates: list[str], prefix: str = "adm_date") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    day_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    for d in dates:
        try:
            dt = datetime.strptime(d, "%Y-%m-%d")
            day_name = day_names[dt.weekday()]
            display = f"{dt.strftime('%d.%m')} ({day_name})"
        except ValueError:
            display = d
        builder.button(text=display, callback_data=f"{prefix}:{d}")
    builder.button(text="🔙 Назад", callback_data="admin:back_to_svc")
    builder.adjust(4, 4, 4, 4, 4, 4, 1)
    return builder.as_markup()


def build_slots_keyboard_admin(slots: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for slot in slots:
        builder.button(text=f"🕐 {slot['time_start']}", callback_data=f"adm_slot:{slot['id']}")
    builder.button(text="🔙 К датам", callback_data="admin:back_to_dates")
    builder.adjust(4, 4, 1)
    return builder.as_markup()


# ─── Меню админа ───────────────────────────────────────────────────────────

@admin_router.message(Command("admin"))
async def cmd_admin(message: types.Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        await message.answer("⛔ У вас нет доступа к админ-панели.")
        logger.warning("Попытка доступа к /admin от tg_id=%d", message.from_user.id)
        return

    await message.answer(
        "🔐 <b>Админ-панель BARBERSHOP</b>\n\nВыберите действие:",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data == "admin:back")
async def admin_back(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return
    await state.clear()
    await callback.message.edit_text(
        "🔐 <b>Админ-панель BARBERSHOP</b>\n\nВыберите действие:",
        reply_markup=admin_menu_keyboard(), parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data == "admin:today")
async def admin_today(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return
    await show_bookings_for_date(callback, date.today().isoformat(), "Сегодня")


@admin_router.callback_query(F.data == "admin:tomorrow")
async def admin_tomorrow(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return
    await show_bookings_for_date(callback, (date.today() + timedelta(days=1)).isoformat(), "Завтра")


async def show_bookings_for_date(callback: types.CallbackQuery, date_str: str, label: str):
    async with bot_ref.db_conn() as conn:  # type: ignore
        bookings = await get_bookings_by_date(conn, date_str)

    date_display = format_date_display(date_str)

    if not bookings:
        await callback.message.edit_text(
            f"📋 <b>{label} ({date_display})</b>\n\nЗаписей нет.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 Назад", callback_data="admin:back")]
            ]),
            parse_mode="HTML",
        )
        await callback.answer()
        return

    status_emoji = {"booked": "🟡", "completed": "🟢", "cancelled": "🔴", "no_show": "⚫"}

    lines = [f"📋 <b>{label} ({date_display})</b>\n"]
    for b in bookings:
        emoji = status_emoji.get(b["status"], "❓")
        offline = " 📴" if b["tg_id"] is None else ""
        lines.append(
            f"{emoji} <b>#{b['id']}</b> | {b['time_start']} | {b['service_name']}{offline}\n"
            f"    👤 {b['client_name']} | 📱 {b['phone']} | 💰 {fmt_price(b['price'])}\n"
            f"    Статус: {b['status']} | Визитов: {b['total_visits']}"
        )

    builder = InlineKeyboardBuilder()
    for b in bookings:
        emoji = status_emoji.get(b["status"], "")
        offline_tag = " 📴" if b["tg_id"] is None else ""
        builder.button(
            text=f"{emoji} #{b['id']} {b['time_start']} — {b['client_name']}{offline_tag}",
            callback_data=f"admin:booking:{b['id']}",
        )
    builder.button(text="🔙 Назад", callback_data="admin:back")
    builder.adjust(1)

    await callback.message.edit_text(
        "\n".join(lines), reply_markup=builder.as_markup(), parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("admin:booking:"))
async def admin_booking_detail(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    booking_id = int(callback.data.split(":")[2])

    async with bot_ref.db_conn() as conn:  # type: ignore
        booking = await get_booking_by_id(conn, booking_id)

    if not booking:
        await callback.answer("❌ Запись не найдена.", show_alert=True); return

    date_display = format_date_display(booking["date"])
    offline = "\n📴 <b>Оффлайн-запись</b>" if booking["tg_id"] is None else f"\n🆔 <code>{booking['tg_id']}</code>"

    text = (
        f"📋 <b>Запись #{booking['id']}</b>\n\n"
        f"💈 <b>Услуга:</b> {booking['service_name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {booking['time_start']}\n"
        f"💰 <b>Цена:</b> {fmt_price(booking['price'])}\n"
        f"👤 <b>Клиент:</b> {booking['client_name']}\n"
        f"📱 <b>Телефон:</b> {booking['client_phone']}\n"
        f"📌 <b>Статус:</b> {booking['status']}"
        f"{offline}\n"
        f"🕒 <b>Создан:</b> {booking['created_at']}"
    )

    await callback.message.edit_text(
        text, reply_markup=booking_actions_keyboard(booking_id, booking["status"]),
        parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_act:"))
async def admin_action(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    parts = callback.data.split(":")
    action = parts[1]
    booking_id = int(parts[2])

    async with bot_ref.db_conn() as conn:  # type: ignore
        booking = await get_booking_by_id(conn, booking_id)
        if not booking:
            await callback.answer("❌ Запись не найдена.", show_alert=True); return

        status_label = ""
        if action == "complete":
            await update_booking_status(conn, booking_id, "completed")
            status_label = "Пришёл ✅"
        elif action == "noshow":
            await update_booking_status(conn, booking_id, "no_show")
            status_label = "Не пришёл 🚫"
        elif action == "cancel":
            await cancel_booking(conn, booking_id)
            status_label = "Отменён ❌"
        else:
            await callback.answer("Неизвестное действие.", show_alert=True); return

    if gs_client.enabled:
        gs_status_map = {"complete": "Пришёл", "noshow": "Не пришёл", "cancel": "Отменён админом"}
        asyncio.create_task(
            sheets_update_status(gs_client, booking_id, gs_status_map.get(action, action))
        )

    async with bot_ref.db_conn() as conn:  # type: ignore
        booking = await get_booking_by_id(conn, booking_id)

    await callback.answer(f"✅ Статус изменён: {status_label}", show_alert=True)

    date_display = format_date_display(booking["date"])
    offline = "\n📴 Оффлайн-запись" if booking["tg_id"] is None else ""
    text = (
        f"📋 <b>Запись #{booking['id']}</b>\n\n"
        f"💈 <b>Услуга:</b> {booking['service_name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {booking['time_start']}\n"
        f"💰 <b>Цена:</b> {fmt_price(booking['price'])}\n"
        f"👤 <b>Клиент:</b> {booking['client_name']}\n"
        f"📱 <b>Телефон:</b> {booking['client_phone']}\n"
        f"📌 <b>Статус:</b> {booking['status']}{offline}"
    )
    await callback.message.edit_text(
        text, reply_markup=booking_actions_keyboard(booking_id, booking["status"]),
        parse_mode="HTML",
    )


# ─── Статистика ─────────────────────────────────────────────────────────────

@admin_router.callback_query(F.data == "admin:stats")
async def admin_stats(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    async with bot_ref.db_conn() as conn:  # type: ignore
        week = await get_stats(conn, 7)
        month = await get_stats(conn, 30)

    text = (
        "📊 <b>Статистика записей</b>\n\n"
        "<b>── За 7 дней ──</b>\n"
        f"📋 Всего: <b>{week['total']}</b>\n"
        f"🟢 Пришли: {week['completed']} | 🟡 Ожидают: {week['booked']}\n"
        f"🔴 Отмены: {week['cancelled']} | ⚫ Не пришли: {week['no_show']}\n"
        f"💰 Выручка: <b>{fmt_price(week['revenue'])}</b>\n\n"
        "<b>── За 30 дней ──</b>\n"
        f"📋 Всего: <b>{month['total']}</b>\n"
        f"🟢 Пришли: {month['completed']} | 🟡 Ожидают: {month['booked']}\n"
        f"🔴 Отмены: {month['cancelled']} | ⚫ Не пришли: {month['no_show']}\n"
        f"💰 Выручка: <b>{fmt_price(month['revenue'])}</b>"
    )

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Назад", callback_data="admin:back")]
        ]),
        parse_mode="HTML",
    )
    await callback.answer()


@admin_router.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администраторам.")
        return

    async with bot_ref.db_conn() as conn:  # type: ignore
        week = await get_stats(conn, 7)
        month = await get_stats(conn, 30)

    text = (
        "📊 <b>Статистика записей</b>\n\n"
        "<b>── За 7 дней ──</b>\n"
        f"📋 Всего: <b>{week['total']}</b>\n"
        f"🟢 Пришли: {week['completed']} | 🟡 Ожидают: {week['booked']}\n"
        f"🔴 Отмены: {week['cancelled']} | ⚫ Не пришли: {week['no_show']}\n"
        f"💰 Выручка: <b>{fmt_price(week['revenue'])}</b>\n\n"
        "<b>── За 30 дней ──</b>\n"
        f"📋 Всего: <b>{month['total']}</b>\n"
        f"🟢 Пришли: {month['completed']} | 🟡 Ожидают: {month['booked']}\n"
        f"🔴 Отмены: {month['cancelled']} | ⚫ Не пришли: {month['no_show']}\n"
        f"💰 Выручка: <b>{fmt_price(month['revenue'])}</b>"
    )
    await message.answer(text, parse_mode="HTML")


# ─── Выбор даты ─────────────────────────────────────────────────────────────

@admin_router.callback_query(F.data == "admin:pick_date")
async def admin_pick_date(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    builder = InlineKeyboardBuilder()
    day_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    for i in range(7):
        d = date.today() + timedelta(days=i)
        day_name = day_names[d.weekday()]
        builder.button(
            text=f"{d.strftime('%d.%m')} ({day_name})",
            callback_data=f"admin:date:{d.isoformat()}",
        )
    builder.button(text="🔙 Назад", callback_data="admin:back")
    builder.adjust(3, 3, 1)

    await callback.message.edit_text(
        "📅 <b>Выберите дату для просмотра записей:</b>",
        reply_markup=builder.as_markup(), parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("admin:date:"))
async def admin_show_date(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return
    date_str = callback.data.split(":", 2)[2]
    await show_bookings_for_date(callback, date_str, "Записи")


# ═══════════════════════════════════════════════════════════════════════════════
#  РУЧНАЯ ЗАПИСЬ АДМИНОМ (ОФФЛАЙН-КЛИЕНТЫ)
# ═══════════════════════════════════════════════════════════════════════════════

@admin_router.callback_query(F.data == "admin:new_booking")
async def admin_new_booking_start(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    await state.set_state(AdminBookingForm.choosing_service)

    async with bot_ref.db_conn() as conn:  # type: ignore
        services = await get_active_services(conn)

    if not services:
        await callback.message.edit_text(
            "😔 Нет активных услуг.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 Назад", callback_data="admin:back")]
            ]),
        )
        await callback.answer(); return

    await callback.message.edit_text(
        "➕ <b>Новая запись (оффлайн)</b>\n\nВыберите услугу:",
        reply_markup=build_services_keyboard_admin(services),
        parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data == "admin:cancel_manual")
async def admin_cancel_manual(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "🚫 Создание записи отменено.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 В админ-панель", callback_data="admin:back")]
        ]),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_svc:"))
async def admin_choose_service(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    service_id = int(callback.data.split(":")[1])
    await state.update_data(service_id=service_id)
    await state.set_state(AdminBookingForm.choosing_date)

    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, service_id)
        dates = await get_available_dates(conn, service_id, limit=30)

    if not dates:
        await callback.message.edit_text(
            "😔 На ближайшие 30 дней нет свободных записей.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 Назад", callback_data="admin:new_booking")]
            ]),
        )
        await callback.answer(); return

    text = (
        f"➕ <b>Оффлайн-запись</b>\n"
        f"💈 Услуга: <b>{service['name']}</b> ({fmt_price(service['price'])})\n\n"
        f"📅 Выберите дату:"
    )
    await callback.message.edit_text(
        text, reply_markup=build_dates_keyboard_admin(dates), parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data == "admin:back_to_svc")
async def admin_back_to_svc(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    await state.set_state(AdminBookingForm.choosing_service)

    async with bot_ref.db_conn() as conn:  # type: ignore
        services = await get_active_services(conn)

    await callback.message.edit_text(
        "➕ <b>Новая запись (оффлайн)</b>\n\nВыберите услугу:",
        reply_markup=build_services_keyboard_admin(services),
        parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_date:"))
async def admin_choose_date(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    chosen_date = callback.data.split(":", 1)[1]
    data = await state.get_data()
    service_id = data["service_id"]

    await state.update_data(chosen_date=chosen_date)
    await state.set_state(AdminBookingForm.choosing_slot)

    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, service_id)
        slots = await get_free_slots(conn, service_id, chosen_date)

    date_display = format_date_display(chosen_date)

    if not slots:
        await callback.message.edit_text(
            f"😔 На {date_display} все места заняты.\nВыберите другую дату.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 К датам", callback_data="admin:back_to_dates")]
            ]),
        )
        await callback.answer(); return

    text = (
        f"➕ <b>Оффлайн-запись</b>\n"
        f"💈 {service['name']} | 📅 {date_display}\n\n"
        f"🕐 Выберите время:"
    )
    await callback.message.edit_text(
        text, reply_markup=build_slots_keyboard_admin(slots), parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data == "admin:back_to_dates")
async def admin_back_to_dates(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    data = await state.get_data()
    service_id = data["service_id"]
    await state.set_state(AdminBookingForm.choosing_date)

    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, service_id)
        dates = await get_available_dates(conn, service_id, limit=30)

    await callback.message.edit_text(
        f"💈 Услуга: <b>{service['name']}</b>\n\n📅 Выберите дату:",
        reply_markup=build_dates_keyboard_admin(dates), parse_mode="HTML",
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_slot:"))
async def admin_choose_slot(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    slot_id = int(callback.data.split(":")[1])
    await state.update_data(chosen_slot_id=slot_id)
    await state.set_state(AdminBookingForm.entering_name)

    data = await state.get_data()
    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, data["service_id"])
        slot = await get_slot_by_id(conn, slot_id)

        if slot["is_booked"]:
            await callback.message.edit_text(
                "😔 Это время уже занято. Выберите другое.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔙 К датам", callback_data="admin:back_to_dates")]
                ]),
            )
            await callback.answer(); return

    date_display = format_date_display(slot["date"])
    await callback.message.edit_text(
        f"➕ <b>Оффлайн-запись</b>\n"
        f"💈 {service['name']} | 📅 {date_display} | 🕐 {slot['time_start']}\n\n"
        f"✏️ Введите <b>имя клиента</b>:",
        parse_mode="HTML",
    )
    await callback.answer()

    await state.update_data(admin_msg_id=callback.message.message_id)


@admin_router.message(AdminBookingForm.entering_name)
async def admin_process_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return

    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("❌ Имя должно содержать минимум 2 символа. Введите ещё раз:")
        return
    if len(name) > 50:
        await message.answer("❌ Имя слишком длинное. Введите ещё раз:")
        return

    await state.update_data(client_name=name)
    await state.set_state(AdminBookingForm.entering_phone)

    await message.answer(
        "📱 Введите <b>номер телефона</b> клиента (РБ):\n"
        "<i>Например: +375 29 123-45-67 или 80291234567</i>",
        parse_mode="HTML",
    )


@admin_router.message(AdminBookingForm.entering_phone)
async def admin_process_phone(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return

    try:
        phone = validate_phone_rb(message.text or "")
    except ValueError as e:
        await message.answer(f"❌ {e}\nВведите корректный номер РБ:")
        return

    await state.update_data(client_phone=phone)
    await state.set_state(AdminBookingForm.confirming)

    data = await state.get_data()
    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, data["service_id"])
        slot = await get_slot_by_id(conn, data["chosen_slot_id"])

    date_display = format_date_display(slot["date"])
    text = (
        f"📋 <b>Подтвердите оффлайн-запись:</b>\n\n"
        f"💈 <b>Услуга:</b> {service['name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {slot['time_start']}\n"
        f"💰 <b>Цена:</b> {fmt_price(service['price'])}\n"
        f"👤 <b>Клиент:</b> {data['client_name']}\n"
        f"📱 <b>Телефон:</b> {phone}\n"
        f"📴 <b>Тип:</b> Оффлайн (создана админом)\n\n"
        f"Всё верно?"
    )

    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Создать запись", callback_data="adm_confirm_booking")
    builder.button(text="❌ Отмена", callback_data="admin:cancel_manual")
    builder.adjust(1)

    await message.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")


@admin_router.callback_query(F.data == "adm_confirm_booking")
async def admin_confirm_booking(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True); return

    data = await state.get_data()
    if not data:
        await callback.message.edit_text("❌ Данные утеряны.")
        await callback.answer(); return

    service_id = data["service_id"]
    slot_id = data["chosen_slot_id"]
    client_name = data["client_name"]
    client_phone = data["client_phone"]

    async with bot_ref.db_conn() as conn:  # type: ignore
        slot = await get_slot_by_id(conn, slot_id)
        if slot["is_booked"]:
            await callback.message.edit_text(
                "😔 Время уже занято. Начните заново: /admin",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔙 В админ-панель", callback_data="admin:back")]
                ]),
            )
            await callback.answer(); return

        service = await get_service_by_id(conn, service_id)

        client = await create_offline_client(conn, client_name, client_phone)

        booking_id = await create_booking(conn, client["id"], slot_id)
        if not booking_id:
            await callback.message.edit_text("❌ Не удалось создать запись.")
            await callback.answer(); return

    if gs_client.enabled:
        asyncio.create_task(
            sheets_add_booking(
                gs_client,
                booking_id=booking_id,
                date_str=slot["date"],
                time_str=slot["time_start"],
                service=service["name"],
                client=client_name,
                phone=client_phone,
                price=service["price"],
                source="Оффлайн",
            )
        )

    date_display = format_date_display(slot["date"])
    success_text = (
        f"✅ <b>Оффлайн-запись создана!</b>\n\n"
        f"🔢 <b>Номер записи:</b> #{booking_id}\n"
        f"💈 <b>Услуга:</b> {service['name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {slot['time_start']}\n"
        f"💰 <b>Цена:</b> {fmt_price(service['price'])}\n"
        f"👤 <b>Клиент:</b> {client_name}\n"
        f"📱 <b>Телефон:</b> {client_phone}\n"
        f"📴 <b>Тип:</b> Оффлайн"
    )

    builder = InlineKeyboardBuilder()
    builder.button(text="🔍 К деталям записи", callback_data=f"admin:booking:{booking_id}")
    builder.button(text="➕ Ещё одна запись", callback_data="admin:new_booking")
    builder.button(text="🔙 В админ-панель", callback_data="admin:back")
    builder.adjust(1)

    await callback.message.edit_text(success_text, reply_markup=builder.as_markup(), parse_mode="HTML")
    await state.clear()
    await callback.answer("✅ Запись создана!")

    logger.info(
        "📴 Оффлайн-запись #%d: клиент %s, тел %s, услуга '%s', %s %s (создал админ tg=%d)",
        booking_id, client_name, client_phone, service["name"],
        slot["date"], slot["time_start"], callback.from_user.id,
    )
