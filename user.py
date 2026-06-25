"""
user.py — Клиентская часть бота барбершопа (Беларусь).
FSM: выбор услуги → дата → слот → имя → телефон → подтверждение.

Валидация телефонов РБ: +375 XX XXX-XX-XX (код + 9 цифр).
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
    cancel_booking, create_booking, get_active_services, get_available_dates,
    get_booking_by_id, get_free_slots, get_or_create_client, get_service_by_id,
    get_slot_by_id,
)
from google_sheets import GoogleSheetsClient, sheets_add_booking, sheets_update_status

logger = logging.getLogger(__name__)

user_router = Router(name="user")

config: Config = None  # type: ignore
gs_client: GoogleSheetsClient = None  # type: ignore
bot_ref: "Bot" = None  # type: ignore
reminder_scheduler = None  # type: ignore


def setup_user_module(cfg: Config, gs: GoogleSheetsClient, bot, sched):
    global config, gs_client, bot_ref, reminder_scheduler
    config = cfg
    gs_client = gs
    bot_ref = bot
    reminder_scheduler = sched


# ─── Состояния FSM ──────────────────────────────────────────────────────────

class BookingForm(StatesGroup):
    choosing_service = State()
    choosing_date = State()
    choosing_slot = State()
    entering_name = State()
    entering_phone = State()
    confirming = State()


# ─── Валидация телефона Беларуси ────────────────────────────────────────────

PHONE_CLEAN_RE = re.compile(r"[^\d+]")


def validate_phone(phone: str) -> str:
    """
    Валидация и нормализация номера телефона РБ → +375XXXXXXXXX.
    Принимает форматы:
      +375 29 123 45 67, +375 (29) 123-45-67
      80 29 1234567, 80291234567
      375 29 123 45 67, 375291234567
    """
    phone = phone.strip()
    digits_only = PHONE_CLEAN_RE.sub("", phone)

    if digits_only.startswith("+"):
        digits_only = digits_only[1:]

    # 8029... → 37529...
    if digits_only.startswith("80"):
        digits_only = "375" + digits_only[2:]
    # 029... (без кода) → 37529...
    elif digits_only.startswith("0") and len(digits_only) == 10:
        digits_only = "375" + digits_only[1:]

    # Если ровно 9 цифр — добавляем код 375
    if len(digits_only) == 9 and digits_only.startswith(("25", "29", "33", "44")):
        digits_only = "375" + digits_only

    # Итоговая проверка: +375 + 9 цифр
    if not re.match(r"^375(25|29|33|44)\d{7}$", digits_only):
        raise ValueError(
            "Некорректный номер телефона РБ.\n"
            "Ожидается 12 цифр: +375 (29/33/25/44) XXX-XX-XX\n"
            "Например: +375 29 123-45-67 или 80291234567"
        )

    return "+" + digits_only


def validate_name(name: str) -> str:
    name = name.strip()
    if len(name) < 2:
        raise ValueError("Имя слишком короткое (минимум 2 символа).")
    if len(name) > 50:
        raise ValueError("Имя слишком длинное (максимум 50 символов).")
    return name


def format_date_display(iso_date: str) -> str:
    """2026-06-26 → 26.06.2026"""
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso_date


def fmt_price(price: int) -> str:
    """Форматирует цену с валютой."""
    return f"{price} {config.currency}"


# ─── Клавиатуры ─────────────────────────────────────────────────────────────

def build_services_keyboard(services: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for svc in services:
        label = f"{svc['name']} — {fmt_price(svc['price'])} ({svc['duration_min']} мин)"
        builder.button(text=label, callback_data=f"svc:{svc['id']}")
    builder.adjust(1)
    return builder.as_markup()


def build_dates_keyboard(dates: list[str]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    day_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    for d in dates:
        try:
            dt = datetime.strptime(d, "%Y-%m-%d")
            day_name = day_names[dt.weekday()]
            display = f"{dt.strftime('%d.%m')} ({day_name})"
        except ValueError:
            display = d
        builder.button(text=display, callback_data=f"date:{d}")
    builder.button(text="🔙 Назад к услугам", callback_data="back_to_services")
    builder.adjust(3, 3, 1)
    return builder.as_markup()


def build_slots_keyboard(slots: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for slot in slots:
        builder.button(text=f"🕐 {slot['time_start']}", callback_data=f"slot:{slot['id']}")
    builder.button(text="🔙 Назад к датам", callback_data="back_to_dates")
    builder.adjust(3, 3, 1)
    return builder.as_markup()


def build_confirm_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Подтвердить", callback_data="confirm_booking")
    builder.button(text="❌ Отмена", callback_data="cancel_booking_flow")
    builder.adjust(2)
    return builder.as_markup()


# ─── Уведомление админов ────────────────────────────────────────────────────

async def notify_admins_new_booking(
    booking_id: int, client_name: str, client_phone: str, tg_id: int,
    service_name: str, slot_date: str, slot_time: str, price: int, source: str = "Telegram",
):
    date_display = format_date_display(slot_date)
    text = (
        f"🆕 <b>Новая запись #{booking_id}!</b>\n\n"
        f"💈 <b>Услуга:</b> {service_name}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {slot_time}\n"
        f"💰 <b>Цена:</b> {fmt_price(price)}\n"
        f"👤 <b>Клиент:</b> {client_name}\n"
        f"📱 <b>Телефон:</b> {client_phone}\n"
        f"📲 <b>Источник:</b> {source}\n"
    )
    if tg_id:
        text += f"🆔 <b>Telegram ID:</b> <code>{tg_id}</code>"

    for admin_id in config.admin_ids:
        try:
            await bot_ref.send_message(admin_id, text, parse_mode="HTML")
        except Exception as e:
            logger.warning("Не удалось уведомить админа %d о брони #%d: %s",
                           admin_id, booking_id, e)


# ─── Обработчики ────────────────────────────────────────────────────────────

@user_router.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    welcome = (
        "👋 <b>Добро пожаловать в BARBERSHOP!</b>\n\n"
        "Здесь вы можете записаться на стрижку, оформление бороды "
        "или другую услугу к нашему мастеру.\n\n"
        "Выберите услугу из списка ниже:"
    )
    await message.answer(welcome, parse_mode="HTML")
    await show_services(message)


async def show_services(message: types.Message):
    async with bot_ref.db_conn() as conn:  # type: ignore
        services = await get_active_services(conn)
    if not services:
        await message.answer("😔 К сожалению, сейчас нет доступных услуг. Попробуйте позже.")
        return
    keyboard = build_services_keyboard(services)
    await message.answer("📋 <b>Доступные услуги:</b>", reply_markup=keyboard, parse_mode="HTML")


@user_router.callback_query(F.data == "back_to_services")
async def back_to_services(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(service_id=None, chosen_date=None, chosen_slot_id=None)
    await callback.message.edit_text("📋 <b>Доступные услуги:</b>", parse_mode="HTML")
    async with bot_ref.db_conn() as conn:  # type: ignore
        services = await get_active_services(conn)
    keyboard = build_services_keyboard(services)
    await callback.message.edit_reply_markup(reply_markup=keyboard)
    await callback.answer()


@user_router.callback_query(F.data.startswith("svc:"))
async def choose_service(callback: types.CallbackQuery, state: FSMContext):
    service_id = int(callback.data.split(":")[1])
    await state.update_data(service_id=service_id)
    await state.set_state(BookingForm.choosing_date)

    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, service_id)
        dates = await get_available_dates(conn, service_id, limit=7)

    if not dates:
        await callback.message.edit_text(
            "😔 На ближайшие 7 дней нет свободных слотов для этой услуги.\n"
            "Попробуйте выбрать другую услугу.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 К услугам", callback_data="back_to_services")]
            ]),
        )
        await callback.answer()
        return

    text = (
        f"📋 <b>Услуга:</b> {service['name']}\n"
        f"💰 <b>Цена:</b> {fmt_price(service['price'])}\n"
        f"⏱ <b>Длительность:</b> {service['duration_min']} мин\n\n"
        f"📅 Выберите дату:"
    )
    keyboard = build_dates_keyboard(dates)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()


@user_router.callback_query(F.data.startswith("date:"))
async def choose_date(callback: types.CallbackQuery, state: FSMContext):
    chosen_date = callback.data.split(":", 1)[1]
    data = await state.get_data()
    service_id = data["service_id"]

    await state.update_data(chosen_date=chosen_date)
    await state.set_state(BookingForm.choosing_slot)

    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, service_id)
        slots = await get_free_slots(conn, service_id, chosen_date)

    date_display = format_date_display(chosen_date)

    if not slots:
        await callback.message.edit_text(
            f"😔 На {date_display} все слоты заняты.\nВыберите другую дату:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 К датам", callback_data="back_to_dates")]
            ]),
        )
        await callback.answer()
        return

    text = (
        f"📋 <b>Услуга:</b> {service['name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n\n"
        f"🕐 Выберите удобное время:"
    )
    keyboard = build_slots_keyboard(slots)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()


@user_router.callback_query(F.data == "back_to_dates")
async def back_to_dates(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    service_id = data["service_id"]
    await state.set_state(BookingForm.choosing_date)

    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, service_id)
        dates = await get_available_dates(conn, service_id, limit=7)

    text = (
        f"📋 <b>Услуга:</b> {service['name']}\n"
        f"📅 Выберите дату:"
    )
    keyboard = build_dates_keyboard(dates)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()


@user_router.callback_query(F.data.startswith("slot:"))
async def choose_slot(callback: types.CallbackQuery, state: FSMContext):
    slot_id = int(callback.data.split(":")[1])
    await state.update_data(chosen_slot_id=slot_id)
    await state.set_state(BookingForm.entering_name)

    data = await state.get_data()
    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, data["service_id"])
        slot = await get_slot_by_id(conn, slot_id)
        if slot["is_booked"]:
            await callback.message.edit_text(
                "😔 Этот слот только что заняли. Пожалуйста, выберите другой.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔙 К выбору даты", callback_data="back_to_dates")]
                ]),
            )
            await callback.answer()
            return

    date_display = format_date_display(slot["date"])
    text = (
        f"📋 <b>Услуга:</b> {service['name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {slot['time_start']}\n\n"
        f"✏️ Введите ваше <b>имя</b>:"
    )
    await callback.message.edit_text(text, parse_mode="HTML")
    await callback.answer()


@user_router.message(BookingForm.entering_name)
async def process_name(message: types.Message, state: FSMContext):
    try:
        name = validate_name(message.text or "")
    except ValueError as e:
        await message.answer(f"❌ {e}\nПожалуйста, введите корректное имя:")
        return

    await state.update_data(client_name=name)
    await state.set_state(BookingForm.entering_phone)

    await message.answer(
        "📱 Введите ваш <b>номер телефона</b>:\n"
        "<i>Например: +375 29 123-45-67 или 80291234567</i>",
        parse_mode="HTML",
    )


@user_router.message(BookingForm.entering_phone)
async def process_phone(message: types.Message, state: FSMContext):
    try:
        phone = validate_phone(message.text or "")
    except ValueError as e:
        await message.answer(
            f"❌ {e}\n"
            "Введите номер в формате <b>+375 XX XXX-XX-XX</b>:",
            parse_mode="HTML",
        )
        return

    await state.update_data(client_phone=phone)
    await state.set_state(BookingForm.confirming)

    data = await state.get_data()
    async with bot_ref.db_conn() as conn:  # type: ignore
        service = await get_service_by_id(conn, data["service_id"])
        slot = await get_slot_by_id(conn, data["chosen_slot_id"])

    date_display = format_date_display(slot["date"])

    text = (
        f"📋 <b>Проверьте данные записи:</b>\n\n"
        f"💈 <b>Услуга:</b> {service['name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {slot['time_start']}\n"
        f"💰 <b>Цена:</b> {fmt_price(service['price'])}\n"
        f"👤 <b>Имя:</b> {data['client_name']}\n"
        f"📱 <b>Телефон:</b> {phone}\n\n"
        f"Всё верно?"
    )
    await message.answer(text, reply_markup=build_confirm_keyboard(), parse_mode="HTML")


@user_router.callback_query(F.data == "confirm_booking")
async def confirm_booking(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data:
        await callback.message.edit_text("❌ Данные утеряны. Начните заново: /start")
        await callback.answer()
        return

    tg_id = callback.from_user.id
    service_id = data["service_id"]
    slot_id = data["chosen_slot_id"]
    client_name = data["client_name"]
    client_phone = data["client_phone"]

    async with bot_ref.db_conn() as conn:  # type: ignore
        slot = await get_slot_by_id(conn, slot_id)
        if slot["is_booked"]:
            await callback.message.edit_text(
                "😔 К сожалению, этот слот только что заняли. Начните заново: /start"
            )
            await callback.answer()
            return

        client = await get_or_create_client(conn, tg_id, client_name, client_phone)
        service = await get_service_by_id(conn, service_id)

        booking_id = await create_booking(conn, client["id"], slot_id)
        if not booking_id:
            await callback.message.edit_text(
                "❌ Не удалось создать запись. Попробуйте позже или начните заново: /start"
            )
            await callback.answer()
            return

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
                source="Telegram",
            )
        )

    if reminder_scheduler:
        await reminder_scheduler.schedule_single_reminder(
            booking_id, slot["date"], slot["time_start"]
        )

    asyncio.create_task(
        notify_admins_new_booking(
            booking_id=booking_id,
            client_name=client_name,
            client_phone=client_phone,
            tg_id=tg_id,
            service_name=service["name"],
            slot_date=slot["date"],
            slot_time=slot["time_start"],
            price=service["price"],
            source="Telegram",
        )
    )

    date_display = format_date_display(slot["date"])
    success_text = (
        f"✅ <b>Запись подтверждена!</b>\n\n"
        f"🔢 <b>Номер брони:</b> #{booking_id}\n"
        f"💈 <b>Услуга:</b> {service['name']}\n"
        f"📅 <b>Дата:</b> {date_display}\n"
        f"🕐 <b>Время:</b> {slot['time_start']}\n"
        f"💰 <b>Цена:</b> {fmt_price(service['price'])}\n\n"
        f"🔔 Напомним за 2 часа до записи.\n"
        f"❌ Отменить можно не позднее чем за {config.cancel_deadline_hours} часов."
    )
    cancel_button = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отменить запись", callback_data=f"cancel_booking:{booking_id}")]
    ])
    await callback.message.edit_text(success_text, reply_markup=cancel_button, parse_mode="HTML")
    await state.clear()
    await callback.answer()

    logger.info(
        "✅ Новая запись #%d: клиент %s (tg=%d), услуга '%s', %s %s",
        booking_id, client_name, tg_id, service["name"], slot["date"], slot["time_start"],
    )


@user_router.callback_query(F.data == "cancel_booking_flow")
async def cancel_flow(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("🚫 Запись отменена.\nНачните заново: /start")
    await callback.answer()


@user_router.callback_query(F.data.startswith("cancel_booking:"))
async def handle_cancel_booking(callback: types.CallbackQuery):
    booking_id = int(callback.data.split(":")[1])

    async with bot_ref.db_conn() as conn:  # type: ignore
        booking = await get_booking_by_id(conn, booking_id)

        if not booking:
            await callback.answer("❌ Запись не найдена.", show_alert=True)
            return

        if booking["tg_id"] != callback.from_user.id:
            await callback.answer("❌ Вы можете отменить только свою запись.", show_alert=True)
            return

        if booking["status"] == "cancelled":
            await callback.answer("ℹ️ Запись уже отменена.", show_alert=True)
            return

        try:
            slot_dt = datetime.strptime(
                f"{booking['date']} {booking['time_start']}", "%Y-%m-%d %H:%M"
            )
            hours_left = (slot_dt - datetime.now()).total_seconds() / 3600
            if hours_left < config.cancel_deadline_hours:
                await callback.answer(
                    f"❌ Отмена возможна не позднее чем за {config.cancel_deadline_hours} часов.\n"
                    f"Осталось: {hours_left:.1f} ч.",
                    show_alert=True,
                )
                return
        except ValueError:
            pass

        success = await cancel_booking(conn, booking_id)
        if not success:
            await callback.answer("❌ Не удалось отменить запись.", show_alert=True)
            return

    if gs_client.enabled:
        asyncio.create_task(
            sheets_update_status(gs_client, booking_id, "Отменён клиентом")
        )

    await callback.message.edit_text(
        f"❌ <b>Запись #{booking_id} отменена.</b>\n\n"
        f"Вы можете записаться заново: /start",
        parse_mode="HTML",
    )
    await callback.answer("✅ Запись отменена.", show_alert=True)
    logger.info("❌ Запись #%d отменена клиентом tg=%d", booking_id, callback.from_user.id)


@user_router.message(Command("help"))
async def cmd_help(message: types.Message):
    text = (
        "💈 <b>Бот записи в барбершоп</b>\n\n"
        "<b>Команды:</b>\n"
        "/start — начать запись\n"
        "/help — справка\n"
        "/stats — статистика (для админов)\n"
        "/admin — панель администратора\n\n"
        "<b>Как записаться:</b>\n"
        "1. Нажмите /start\n"
        "2. Выберите услугу\n"
        "3. Выберите дату и время\n"
        "4. Введите имя и телефон\n"
        "5. Подтвердите запись\n\n"
        "🔔 Напомним за 2 часа до записи!\n"
        f"❌ Отменить можно за {config.cancel_deadline_hours} часов."
    )
    await message.answer(text, parse_mode="HTML")
