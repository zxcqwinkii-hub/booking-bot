# 🤖 Telegram-бот записи на услуги

Асинхронный бот на **Python + aiogram 3.x** для парикмахерской, автосервиса или любой другой услуги. Поддерживает запись клиентов, админ-панель, уведомления и синхронизацию с Google Таблицами.

## 📁 Структура проекта

```
.
├── main.py              # Точка входа, запуск бота
├── config.py            # Загрузка конфигурации из .env
├── database.py          # Асинхронная работа с SQLite (aiosqlite)
├── user.py              # Клиентская часть (запись на услуги через FSM)
├── admin.py             # Админ-панель в Telegram
├── scheduler.py         # Планировщик напоминаний (APScheduler)
├── google_sheets.py     # Интеграция с Google Таблицами (gspread)
├── create_tables.py     # Скрипт инициализации БД
├── .env                 # Конфигурация (BOT_TOKEN, ADMIN_IDS, ...)
├── requirements.txt     # Зависимости Python
├── booking-bot.service  # systemd-сервис для автозапуска на VPS
└── README.md            # Этот файл
```

## 🚀 Быстрый старт

### 1. Клонируйте проект и создайте виртуальное окружение

```bash
cd /opt
git clone <repo-url> booking-bot
cd booking-bot
python3 -m venv venv
source venv/bin/activate  # Linux/Mac
# или: venv\Scripts\activate  # Windows
```

### 2. Установите зависимости

```bash
pip install -r requirements.txt
```

### 3. Настройте .env файл

Отредактируйте `.env`:

```env
BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrsTUVwxyz
ADMIN_IDS=123456789,987654321
SHEET_URL=https://docs.google.com/spreadsheets/d/YOUR_SHEET_ID
```

### 4. Создайте бота в Telegram

1. Напишите [@BotFather](https://t.me/BotFather) в Telegram
2. Команда `/newbot` → задайте имя и username
3. Скопируйте токен в `.env`
4. Команда `/setprivacy` → Disable (чтобы бот видел все сообщения в группе)
5. Команда `/setcommands` → вставьте:
   ```
   start — 🏠 Главное меню / запись
   help — ❓ Помощь
   admin — 🔐 Админ-панель
   stats — 📊 Статистика
   ```

### 5. Настройте Google Таблицы (опционально)

1. Создайте проект в [Google Cloud Console](https://console.cloud.google.com)
2. Включите **Google Sheets API** и **Google Drive API**
3. Создайте сервисный аккаунт: **APIs & Services → Credentials → Create Service Account**
4. Скачайте JSON-ключ и сохраните как `credentials.json` в папке проекта
5. Создайте Google Таблицу и откройте доступ сервисному аккаунту (email из JSON)
6. Скопируйте URL таблицы в `.env` → `SHEET_URL`

### 6. Инициализируйте базу данных

```bash
python create_tables.py
```

### 7. Запустите бота

```bash
python main.py
```

## ⚙️ systemd-автозапуск (VPS Linux)

```bash
# Скопируйте сервис
sudo cp booking-bot.service /etc/systemd/system/

# Поправьте пути в файле под вашу установку
sudo nano /etc/systemd/system/booking-bot.service

# Включите и запустите
sudo systemctl daemon-reload
sudo systemctl enable booking-bot
sudo systemctl start booking-bot

# Проверьте статус
sudo systemctl status booking-bot
sudo journalctl -u booking-bot -f
```

## 📋 Функционал

### 👤 Клиентская часть
| Функция | Описание |
|---------|----------|
| `/start` | Главное меню, выбор услуги |
| Выбор даты | Inline-календарь на 7 дней |
| Выбор времени | Свободные слоты для выбранной даты |
| Ввод данных | Имя + телефон с валидацией |
| Подтверждение | Карточка записи перед сохранением |
| Отмена | Кнопка «Отменить» (доступна за 6 часов) |
| Напоминание | Уведомление за 2 часа до записи |

### 🔐 Админ-панель
| Функция | Описание |
|---------|----------|
| `/admin` | Главное меню (только ADMIN_IDS) |
| Записи на сегодня/завтра | Список с фильтром |
| Выбор даты | Просмотр любой даты (7 дней) |
| Статусы | «Пришёл» / «Не пришёл» / «Отменить» |
| `/stats` | Статистика за неделю/месяц (записи, выручка) |

### 📊 Google Таблицы
- Авто-добавление строки при создании записи
- Обновление статуса при отмене/изменении
- Колонки: Дата | Время | Услуга | Клиент | Телефон | Статус | Цена

## 🗄️ База данных

### Таблица `services`
| Поле | Тип | Описание |
|------|-----|----------|
| id | INTEGER PK | ID услуги |
| name | TEXT | Название |
| duration_min | INTEGER | Длительность в минутах |
| price | INTEGER | Цена в рублях |
| is_active | INTEGER | 1=активна, 0=скрыта |

### Таблица `slots`
| Поле | Тип | Описание |
|------|-----|----------|
| id | INTEGER PK | ID слота |
| service_id | INTEGER FK | Привязка к услуге |
| date | TEXT | Дата (YYYY-MM-DD) |
| time_start | TEXT | Время (HH:MM) |
| is_booked | INTEGER | 0=свободен, 1=занят |

### Таблица `clients`
| Поле | Тип | Описание |
|------|-----|----------|
| id | INTEGER PK | ID клиента |
| tg_id | INTEGER UNIQUE | Telegram ID |
| name | TEXT | Имя |
| phone | TEXT | Телефон |
| total_visits | INTEGER | Счётчик визитов |

### Таблица `bookings`
| Поле | Тип | Описание |
|------|-----|----------|
| id | INTEGER PK | ID брони |
| client_id | INTEGER FK | Клиент |
| slot_id | INTEGER FK UNIQUE | Слот |
| status | TEXT | booked/cancelled/completed/no_show |
| created_at | TEXT | Дата создания |

## 🔄 Переменные окружения (.env)

| Переменная | По умолчанию | Описание |
|------------|-------------|----------|
| `BOT_TOKEN` | *(обязательно)* | Токен бота от @BotFather |
| `ADMIN_IDS` | *(обязательно)* | ID админов через запятую |
| `SHEET_URL` | — | URL Google Таблицы |
| `DB_PATH` | `bot_database.db` | Путь к файлу БД |
| `WORK_HOURS_START` | `9` | Начало рабочего дня |
| `WORK_HOURS_END` | `20` | Конец рабочего дня |
| `SLOT_INTERVAL_MIN` | `60` | Интервал между слотами |
| `CANCEL_DEADLINE_HOURS` | `6` | За сколько часов можно отменить |
| `REMINDER_BEFORE_HOURS` | `2` | За сколько часов напоминать |
| `GOOGLE_CREDENTIALS_FILE` | `credentials.json` | Файл ключа сервисного аккаунта |

## 📝 Логирование

Все события пишутся в `bot.log` в формате:
```
2026-06-25 15:30:00,123 | INFO    | bot                  | ✅ Бот готов к работе!
2026-06-25 15:31:00,456 | INFO    | user                 | ✅ Новая запись #5: клиент Иван (tg=123456), ...
```

## 🛠 Зависимости

| Пакет | Версия | Назначение |
|-------|--------|------------|
| `aiogram` | ≥3.7,<4.0 | Фреймворк Telegram Bot API |
| `aiosqlite` | ≥0.20 | Асинхронный SQLite |
| `gspread` | ≥6.1 | Google Sheets API |
| `apscheduler` | ≥3.10 | Планировщик задач |
| `python-dotenv` | ≥1.0 | Загрузка .env |
| `oauth2client` | ≥4.1 | OAuth2 для Google API |
