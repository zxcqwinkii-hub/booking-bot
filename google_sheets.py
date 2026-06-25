"""
google_sheets.py — Интеграция с Google Таблицами через gspread.
При создании/отмене записи автоматически обновляет таблицу.
Использует сервисный аккаунт Google (файл credentials.json).

Формат таблицы (колонки):
  ID брони | Дата | Время | Услуга | Клиент | Телефон | Статус | Цена (BYN) | Источник
"""

import logging
from datetime import datetime
from typing import Optional

import gspread
from oauth2client.service_account import ServiceAccountCredentials

from config import Config

logger = logging.getLogger(__name__)

# Scopes для Google Sheets API
SCOPES = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive",
]

# Заголовки колонок (единый источник истины)
HEADERS = ["ID брони", "Дата", "Время", "Услуга", "Клиент", "Телефон", "Статус", "Цена (BYN)", "Источник"]
COL_BOOKING_ID = 0   # Колонка A — ID брони (для точного поиска)
COL_DATE       = 1   # Колонка B — Дата (DD.MM.YYYY)
COL_TIME       = 2   # Колонка C — Время (HH:MM)
COL_SERVICE    = 3   # Колонка D — Услуга
COL_CLIENT     = 4   # Колонка E — Клиент
COL_PHONE      = 5   # Колонка F — Телефон
COL_STATUS     = 6   # Колонка G — Статус
COL_PRICE      = 7   # Колонка H — Цена
COL_SOURCE     = 8   # Колонка I — Источник (Telegram / Оффлайн)


class GoogleSheetsClient:
    """
    Обёртка над gspread с асинхронной поддержкой.
    Все сетевые вызовы выполняются в пуле потоков (run_in_executor).
    """

    def __init__(self, config: Config):
        self.config = config
        self._client: Optional[gspread.Client] = None
        self._sheet: Optional[gspread.Worksheet] = None
        self._enabled = bool(config.sheet_url and config.sheet_url != "YOUR_SHEET_ID")
        self._headers_written = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _connect(self):
        """Устанавливает соединение с Google Sheets (синхронно)."""
        if self._client is not None:
            return
        try:
            credentials = ServiceAccountCredentials.from_json_keyfile_name(
                self.config.google_credentials_file, SCOPES
            )
            self._client = gspread.authorize(credentials)
            self._sheet = self._client.open_by_url(self.config.sheet_url).sheet1
            self._ensure_headers()
            logger.info("📊 Подключено к Google Таблице: %s", self.config.sheet_url)
        except FileNotFoundError:
            logger.error("❌ Файл %s не найден! Интеграция с Google Sheets отключена.",
                         self.config.google_credentials_file)
            self._enabled = False
        except Exception as e:
            logger.error("❌ Ошибка подключения к Google Sheets: %s", e)
            self._enabled = False

    def _ensure_headers(self):
        """Проверяет наличие заголовков и дописывает их при необходимости."""
        if not self._sheet:
            return
        existing = self._sheet.get_all_values()
        if not existing or not existing[0]:
            # Таблица пустая — записываем заголовки
            self._sheet.append_row(HEADERS)
            logger.info("📝 Заголовки записаны в Google Таблицу")
        elif existing[0][0] != HEADERS[0]:
            # Первая строка не является заголовком — вставляем сверху
            self._sheet.insert_row(HEADERS, index=1)
            logger.info("📝 Заголовки вставлены в начало таблицы")
        self._headers_written = True

    def _find_row_by_booking_id(self, booking_id: int) -> Optional[int]:
        """
        Ищет строку в таблице по ID брони (колонка A).
        Возвращает номер строки (1-based) или None.
        Это самый надёжный способ поиска — ID уникален.
        """
        if not self._sheet:
            return None
        try:
            # Ищем точное совпадение в колонке A
            cell = self._sheet.find(str(booking_id), in_column=1)
            if cell:
                return cell.row
        except Exception:
            pass
        return None

    def add_booking_row(self, booking_id: int, date_str: str, time_str: str,
                        service: str, client: str, phone: str, price: int,
                        source: str = "Telegram") -> bool:
        """
        Добавляет строку в таблицу о новой записи.
        ВАЖНО: теперь первым параметром идёт booking_id для точной идентификации.
        """
        if not self._enabled:
            return False
        try:
            self._connect()
            if not self._sheet:
                return False

            # Форматируем дату для отображения (единообразно — DD.MM.YYYY)
            display_date = date_str
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d")
                display_date = dt.strftime("%d.%m.%Y")
            except ValueError:
                pass

            row = [
                str(booking_id),   # A: ID брони
                display_date,      # B: Дата
                time_str,          # C: Время
                service,           # D: Услуга
                client,            # E: Клиент
                phone,             # F: Телефон
                "Записан",         # G: Статус
                price,             # H: Цена
                source,            # I: Источник
            ]
            self._sheet.append_row(row)
            logger.info("📝 Google Таблица: +строка #%d — %s %s %s",
                        booking_id, display_date, time_str, client)
            return True
        except Exception as e:
            logger.error("❌ Ошибка добавления в Google Таблицу: %s", e)
            return False

    def update_booking_status(self, booking_id: int, new_status: str) -> bool:
        """
        Обновляет статус записи в таблице по ID брони.
        Ищет строку по колонке A (ID брони) → обновляет колонку G (Статус).
        """
        if not self._enabled:
            return False
        try:
            self._connect()
            if not self._sheet:
                return False
            row = self._find_row_by_booking_id(booking_id)
            if row:
                self._sheet.update_cell(row, COL_STATUS + 1, new_status)
                logger.info("📝 Google Таблица: статус #%d → «%s» (строка %d)",
                            booking_id, new_status, row)
                return True
            logger.warning("⚠️ Запись #%d не найдена в Google Таблице (возможно, "
                           "таблица была очищена или это старая запись)", booking_id)
            return False
        except Exception as e:
            logger.error("❌ Ошибка обновления Google Таблицы (#%d): %s", booking_id, e)
            return False


# ─── Асинхронные обёртки (вызов из основного event loop через пул потоков) ────

async def sheets_add_booking(
    gs: GoogleSheetsClient,
    booking_id: int,
    date_str: str,
    time_str: str,
    service: str,
    client: str,
    phone: str,
    price: int,
    source: str = "Telegram",
) -> bool:
    """Асинхронно добавляет запись в Google Таблицу."""
    import asyncio
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, gs.add_booking_row,
        booking_id, date_str, time_str, service, client, phone, price, source,
    )


async def sheets_update_status(
    gs: GoogleSheetsClient, booking_id: int, new_status: str,
) -> bool:
    """Асинхронно обновляет статус в Google Таблице по ID брони."""
    import asyncio
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, gs.update_booking_status, booking_id, new_status,
    )
