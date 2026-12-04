import asyncio
import csv
import logging
import json
import os
import sqlite3
from pathlib import Path
import fcntl
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, FSInputFile, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

BOT_TOKEN = os.getenv("BOT_TOKEN")
BASE_DIR = Path(__file__).resolve().parent
# На Railway база должна лежать на подключённом Volume, смонтированном в /data.
# Переменная DB_PATH может переопределить путь; локальный fallback оставлен для разработки.
DB_PATH = os.getenv("DB_PATH", "/data/tea_shop.db")
# Если Volume ещё не подключён или каталог в нём отсутствует,
# используем catalog.csv рядом с bot.py (как в предыдущей версии).
CATALOG_PATH = os.getenv("CATALOG_PATH", str(BASE_DIR / "catalog.csv"))

def catalog_file_path():
    configured = Path(CATALOG_PATH)
    if configured.exists():
        return configured
    fallback = BASE_DIR / "catalog.csv"
    if fallback.exists():
        logging.warning("Каталог %s не найден; используем %s", configured, fallback)
        return fallback
    return configured
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "30838531").strip()

# Единые параметры SQLite для всех операций: таймаут снижает риск ошибок
# при одновременном чтении корзины и записи заказа.
def db_connect():
    db_file = Path(DB_PATH)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_file), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()

# Пороговые уровни можно менять здесь. Персональная скидка заменяет уровень,
# а бонусные рубли не суммируются со скидкой (списание бонусов пока отключено).
LOYALTY_LEVELS = [
    (0, "🌱 Новичок", 0),
    (5000, "🍃 Знаток", 5),
    (15000, "🍵 Ценитель", 7),
    (30000, "🏆 Мастер", 10),
]

# Кнопки категорий сопоставлены с названиями категорий в общем каталоге.
CATEGORY_ALIASES = {
    "Шу пуэр": ["шу пуэр", "шу", "pu_er_shu"],
    "Шэн пуэр": ["шэн пуэр", "шен пуэр", "шэн", "шен", "sheng", "pu_er_sheng"],
    "Улуны": ["улун", "улуны", "oolong"],
    "Красный чай": ["красный чай", "red"],
    "Габа": ["габа", "gaba"],
    "Белый чай": ["белый чай", "white"],
    "Наборы": ["набор", "sets", "set"],
    "Порционный чай": ["порционный чай", "portion"],
    "Зелёный чай": ["зелёный чай", "зеленый чай", "green"],
    "Посуда": ["посуда", "tableware", "teaware", "dishes"],
}

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🍃 Выбрать чай"), KeyboardButton(text="🔎 Поиск чая")],
        [KeyboardButton(text="🛒 Корзина"), KeyboardButton(text="👤 Профиль")],
        [KeyboardButton(text="❤️ Избранное"), KeyboardButton(text="📦 Мои заказы")],
        [KeyboardButton(text="🎁 Бонусы"), KeyboardButton(text="🏷 Промокод")],
        [KeyboardButton(text="🍵 Мероприятия")],
        [KeyboardButton(text="💬 Поддержка")],
    ],
    resize_keyboard=True,
)

def norm(value):
    return " ".join(str(value or "").strip().lower().replace("ё", "е").split())

MENU_TEXTS = {norm(x) for x in ["🍃 Выбрать чай", "🔎 Поиск чая", "🛒 Корзина", "👤 Профиль", "❤️ Избранное", "📦 Мои заказы", "🎁 Бонусы", "🏷 Промокод", "🍵 Мероприятия", "💬 Поддержка"]}
def is_menu_text(message):
    return bool(message and message.text and norm(message.text) in MENU_TEXTS)

def get_col(row, *names):
    normalized = {norm(k): v for k, v in row.items() if k is not None}
    for name in names:
        if norm(name) in normalized:
            return (normalized[norm(name)] or "").strip()
    return ""

def load_catalog():
    path = catalog_file_path()
    if not path.exists():
        logging.warning("Каталог не найден: %s", path.resolve())
        return []

    # Excel CSV обычно сохраняется либо в UTF-8, либо в UTF-8 с BOM.
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            with path.open("r", encoding=encoding, newline="") as f:
                sample = f.read(4096)
                f.seek(0)
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\\t")
                except csv.Error:
                    dialect = csv.excel
                reader = csv.DictReader(f, dialect=dialect)
                products = []
                for index, row in enumerate(reader, start=1):
                    name = get_col(row, "name", "Название", "Наименование")
                    if not name:
                        continue
                    category = get_col(row, "category", "Категория")
                    price_raw = get_col(row, "price", "Цена ₽", "Цена", "Стоимость")
                    weight = get_col(row, "weight", "Вес", "Фасовка")
                    available_raw = get_col(row, "available", "Наличие", "В наличии")
                    show_raw = get_col(row, "show", "Показывать в боте", "Показывать")
                    description = get_col(row, "description", "Описание")
                    photo = get_col(row, "photo", "Фото", "image", "image_url")
                    product_id = get_col(row, "id", "ID", "Артикул") or str(index)

                    try:
                        price = int(float(price_raw.replace("₽", "").replace(" ", "").replace(",", ".")))
                    except (ValueError, AttributeError):
                        price = 0

                    available = norm(available_raw) in {"есть", "да", "1", "true", "в наличии", "yes", "available"}
                    show = norm(show_raw) in {"да", "есть", "1", "true", "yes", "показывать"}
                    # Если в файле нет столбца показа, товар показываем по умолчанию.
                    if not show_raw:
                        show = True

                    if show and price > 0:
                        products.append({
                            "id": product_id,
                            "category": category,
                            "name": name,
                            "price": price,
                            "weight": weight,
                            "available": available,
                            "description": description,
                            "photo": photo,
                        })
                logging.info("Загружено товаров из каталога: %s", len(products))
                return products
        except UnicodeDecodeError:
            continue
        except Exception:
            logging.exception("Не удалось прочитать каталог %s", path.resolve())
            return []
    logging.error("Не удалось определить кодировку catalog.csv")
    return []

def init_db():
    with db_connect() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS product_overrides (
                product_id TEXT PRIMARY KEY, available INTEGER, show_product INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cart (
                user_id INTEGER NOT NULL,
                product_id TEXT NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (user_id, product_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cart_reminders (
                user_id INTEGER PRIMARY KEY,
                changed_at REAL NOT NULL,
                reminded INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                total_spent INTEGER NOT NULL DEFAULT 0,
                personal_discount INTEGER NOT NULL DEFAULT 0,
                bonus_balance INTEGER NOT NULL DEFAULT 0,
                active_promo TEXT NOT NULL DEFAULT '', promo_waiting INTEGER NOT NULL DEFAULT 0,
                marketing_opt_in INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY, percent INTEGER NOT NULL, max_uses INTEGER NOT NULL DEFAULT 0,
                uses INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
                expires_at TEXT DEFAULT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS promo_redemptions (
                code TEXT NOT NULL, user_id INTEGER NOT NULL, order_id INTEGER,
                PRIMARY KEY(code, user_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER NOT NULL,
                product_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, product_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                order_id INTEGER NOT NULL,
                review_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, order_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS review_sessions (
                user_id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS checkout_sessions (
                user_id INTEGER PRIMARY KEY, step TEXT NOT NULL, name TEXT DEFAULT '',
                phone TEXT DEFAULT '', delivery TEXT DEFAULT '', address TEXT DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS search_sessions (
                user_id INTEGER PRIMARY KEY, query TEXT NOT NULL DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                event_date TEXT NOT NULL, location TEXT NOT NULL, price TEXT NOT NULL DEFAULT 'Бесплатно',
                capacity INTEGER NOT NULL DEFAULT 0, description TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS event_bookings (
                event_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                username TEXT, first_name TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(event_id, user_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                name TEXT, phone TEXT, delivery TEXT, address TEXT, items_json TEXT,
                total INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'Новый',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                subtotal INTEGER NOT NULL DEFAULT 0,
                discount_percent INTEGER NOT NULL DEFAULT 0,
                discount_amount INTEGER NOT NULL DEFAULT 0,
                loyalty_credited INTEGER NOT NULL DEFAULT 0, promo_code TEXT NOT NULL DEFAULT ''
            )
        """)
        # Мягкая миграция: добавляет новые поля в уже существующую базу без потери заказов.
        for table, column, definition in [
            ("users", "total_spent", "INTEGER NOT NULL DEFAULT 0"),
            ("users", "personal_discount", "INTEGER NOT NULL DEFAULT 0"),
            ("users", "bonus_balance", "INTEGER NOT NULL DEFAULT 0"),
            ("users", "active_promo", "TEXT NOT NULL DEFAULT ''"),
            ("users", "promo_waiting", "INTEGER NOT NULL DEFAULT 0"),
            ("users", "marketing_opt_in", "INTEGER NOT NULL DEFAULT 0"),
            ("orders", "subtotal", "INTEGER NOT NULL DEFAULT 0"),
            ("orders", "discount_percent", "INTEGER NOT NULL DEFAULT 0"),
            ("orders", "discount_amount", "INTEGER NOT NULL DEFAULT 0"),
            ("orders", "loyalty_credited", "INTEGER NOT NULL DEFAULT 0"),
            ("orders", "promo_code", "TEXT NOT NULL DEFAULT ''"),
        ]:
            existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

def loyalty_info(user_id):
    with db_connect() as con:
        row = con.execute(
            "SELECT total_spent, personal_discount, bonus_balance FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return {"spent": 0, "personal": 0, "bonus": 0, "level": LOYALTY_LEVELS[0][1], "level_discount": 0, "discount": 0, "next_threshold": LOYALTY_LEVELS[1][0]}
    spent, personal, bonus = row
    level_name, level_discount, next_threshold = LOYALTY_LEVELS[0][1], LOYALTY_LEVELS[0][2], None
    for i, (threshold, name, discount) in enumerate(LOYALTY_LEVELS):
        if spent >= threshold:
            level_name, level_discount = name, discount
            next_threshold = LOYALTY_LEVELS[i + 1][0] if i + 1 < len(LOYALTY_LEVELS) else None
    return {
        "spent": spent, "personal": personal, "bonus": bonus, "level": level_name,
        "level_discount": level_discount, "discount": personal if personal > 0 else level_discount,
        "next_threshold": next_threshold,
    }

def price_with_discount(user_id, subtotal):
    info = loyalty_info(user_id)
    percent = info["discount"]
    with db_connect() as con:
        row = con.execute("SELECT active_promo FROM users WHERE user_id=?", (user_id,)).fetchone()
        code = row[0] if row else ""
        promo = con.execute("SELECT percent, max_uses, uses, active, expires_at FROM promo_codes WHERE code=?", (code,)).fetchone() if code else None
        if promo and promo[3] and (not promo[1] or promo[2] < promo[1]):
            if not promo[4] or promo[4] >= __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
                # Скидки не складываются: применяется большая из доступных.
                percent = max(percent, int(promo[0]))
            else:
                con.execute("UPDATE users SET active_promo='' WHERE user_id=?", (user_id,))
                code = ""
        elif code:
            con.execute("UPDATE users SET active_promo='' WHERE user_id=?", (user_id,))
            code = ""
    amount = round(subtotal * percent / 100)
    return subtotal - amount, percent, amount

def products_for_category(category):
    products = all_visible_products()
    aliases = CATEGORY_ALIASES.get(category, [norm(category)])
    return [
        p for p in products
        if any(alias in norm(p["category"]) for alias in aliases)
    ]

def category_keyboard():
    builder = InlineKeyboardBuilder()
    for category in CATEGORY_ALIASES:
        builder.button(text=category, callback_data=f"cat:{category}")
    builder.adjust(2)
    return builder.as_markup()

def product_keyboard(product):
    builder = InlineKeyboardBuilder()
    if product["available"]:
        builder.button(text="🛒 В корзину", callback_data=f"add:{product['id']}")
    else:
        builder.button(text="Нет в наличии", callback_data="unavailable")
    builder.button(text="❤️ В избранное", callback_data=f"fav:add:{product['id']}")
    # Администратор видит кнопку редактирования прямо в карточке товара.
    if ADMIN_CHAT_ID and str(ADMIN_CHAT_ID).isdigit():
        # Проверка пользователя выполняется повторно в callback-обработчике.
        builder.button(text="✏️ Редактировать товар", callback_data=f"adminproduct:edit:{product['id']}")
    builder.button(text="⬅️ К категориям", callback_data="categories")
    builder.adjust(1)
    return builder.as_markup()

def format_product(product):
    text = f"<b>{escape(product['name'])}</b>\n"
    if product["weight"]:
        text += f"Вес: {escape(product['weight'])}\n"
    text += f"Цена: <b>{product['price']} ₽</b>\n"
    text += "Наличие: " + ("есть" if product["available"] else "нет") 
    if product["description"]:
        text += f"\n\n{escape(product['description'])}"
    return text

def all_visible_products():
    products = load_catalog()
    try:
        with db_connect() as con:
            overrides = {row[0]: row[1:] for row in con.execute(
                "SELECT product_id, available, show_product FROM product_overrides"
            )}
        result = []
        for product in products:
            override = overrides.get(str(product["id"]))
            if override:
                available, show_product = override
                if available is not None:
                    product["available"] = bool(available)
                if show_product == 0:
                    continue
            result.append(product)
        return result
    except sqlite3.Error:
        logging.exception("Не удалось применить настройки наличия товаров")
        return products

def find_product(product_id):
    for p in all_visible_products():
        if str(p["id"]) == str(product_id):
            return p
    return None

def marketing_consent_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Подписаться на новости и акции", callback_data="marketing:yes")
    builder.button(text="Не подписываться", callback_data="marketing:no")
    builder.adjust(1)
    return builder.as_markup()


@dp.callback_query(F.data.startswith("marketing:"))
async def marketing_consent(callback: CallbackQuery):
    if not callback.from_user:
        await callback.answer()
        return
    enabled = callback.data.endswith(":yes")
    with db_connect() as con:
        con.execute(
            "INSERT INTO users(user_id, username, first_name, marketing_opt_in) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name, marketing_opt_in=excluded.marketing_opt_in",
            (callback.from_user.id, callback.from_user.username, callback.from_user.first_name, 1 if enabled else 0),
        )
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("✅ Вы подписались на новости и акции." if enabled else "Хорошо, рекламные сообщения отправляться не будут.")
    await callback.answer()


@dp.message(Command("subscribe"))
async def marketing_subscribe(message: Message):
    await message.answer("Хотите получать новости, новинки и акции чайной лавки?", reply_markup=marketing_consent_keyboard())


@dp.message(Command("unsubscribe"))
async def marketing_unsubscribe(message: Message):
    if message.from_user:
        with db_connect() as con:
            con.execute("UPDATE users SET marketing_opt_in=0 WHERE user_id=?", (message.from_user.id,))
    await message.answer("Вы отписаны от новостей и акций. Вернуться можно командой /subscribe.")


@dp.message(CommandStart())
async def start(message: Message):
    with db_connect() as con:
        con.execute(
            "INSERT INTO users(user_id, username, first_name) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
            (message.from_user.id, message.from_user.username, message.from_user.first_name),
        )
    await message.answer(
        "🍵 <b>Чайная лавка дяди Лёши</b>\n"
        "Китайский чай без лишнего пафоса.\n"
        "Выбирай чай, собирай корзину и оформляй заказ прямо здесь.",
        reply_markup=MAIN_MENU,
        parse_mode="HTML",
    )
    await message.answer(
        "Хотите получать новости, новые поступления и специальные предложения? "
        "Отписаться в любой момент можно командой /unsubscribe.",
        reply_markup=marketing_consent_keyboard(),
    )

@dp.message(F.text == "🍃 Выбрать чай")
async def choose_tea(message: Message):
    await message.answer("Выбери категорию:", reply_markup=category_keyboard())

@dp.callback_query(F.data == "categories")
async def back_to_categories(callback: CallbackQuery):
    await callback.message.edit_text("Выбери категорию:", reply_markup=category_keyboard())
    await callback.answer()

def product_list_keyboard(products, page, total_pages, prefix, back_callback):
    builder = InlineKeyboardBuilder()
    for product in products:
        status = "" if product["available"] else " · нет в наличии"
        builder.button(
            text=f"{product['name']} · {product['price']} ₽{status}"[:64],
            callback_data=f"product:{product['id']}",
        )
    nav = []
    if page > 0:
        nav.append(("◀️", f"{prefix}:{page-1}"))
    if page + 1 < total_pages:
        nav.append(("▶️", f"{prefix}:{page+1}"))
    for label, data in nav:
        builder.button(text=label, callback_data=data)
    builder.button(text="⬅️ Назад", callback_data=back_callback)
    builder.adjust(1)
    return builder.as_markup()

@dp.callback_query(F.data.startswith("cat:"))
async def show_category(callback: CallbackQuery):
    category = callback.data.split(":", 1)[1]
    products = products_for_category(category)
    if not products:
        await callback.message.edit_text(
            f"В категории «{escape(category)}» пока нет товаров в каталоге.",
            reply_markup=category_keyboard(),
            parse_mode="HTML",
        )
        await callback.answer()
        return
    page_size = 8
    page = 0
    total_pages = max(1, (len(products) + page_size - 1) // page_size)
    shown = products[page * page_size:(page + 1) * page_size]
    markup = product_list_keyboard(shown, page, total_pages, f"catpage:{category}", "categories")
    await callback.message.edit_text(
        f"<b>{escape(category)}</b> · {len(products)} товаров\nВыбери товар (страница {page+1}/{total_pages}):",
        reply_markup=markup,
        parse_mode="HTML",
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("catpage:"))
async def show_category_page(callback: CallbackQuery):
    try:
        _, category, page_raw = callback.data.split(":", 2)
        page = max(0, int(page_raw))
    except (ValueError, TypeError):
        await callback.answer("Не удалось открыть страницу", show_alert=True)
        return
    products = products_for_category(category)
    page_size = 8
    total_pages = max(1, (len(products) + page_size - 1) // page_size)
    page = min(page, total_pages - 1)
    shown = products[page * page_size:(page + 1) * page_size]
    markup = product_list_keyboard(shown, page, total_pages, f"catpage:{category}", "categories")
    await callback.message.edit_text(
        f"<b>{escape(category)}</b> · {len(products)} товаров\nВыбери товар (страница {page+1}/{total_pages}):",
        reply_markup=markup,
        parse_mode="HTML",
    )
    await callback.answer()

@dp.message(F.text == "🔎 Поиск чая")
async def search_start(message: Message):
    with db_connect() as con:
        con.execute("INSERT INTO search_sessions(user_id, query) VALUES (?, '') ON CONFLICT(user_id) DO UPDATE SET query=''", (message.from_user.id,))
    await message.answer("Напиши название чая или часть названия. Например: габа, Ворон, Да Хун Пао.")

@dp.message(lambda message: bool(message.from_user) and not is_menu_text(message) and search_is_waiting(message.from_user.id))
async def search_receive(message: Message):
    query = (message.text or "").strip()
    if not query:
        await message.answer("Напиши название чая текстом.")
        return
    with db_connect() as con:
        con.execute("UPDATE search_sessions SET query=? WHERE user_id=?", (query, message.from_user.id))
    await send_search_results(message, query, 0)

async def send_search_results(message_or_callback, query, page):
    matches = [p for p in all_visible_products() if norm(query) in norm(p["name"]) or norm(query) in norm(p["category"]) or norm(query) in norm(p["description"])]
    if not matches:
        if isinstance(message_or_callback, CallbackQuery):
            await message_or_callback.message.edit_text("Ничего не найдено. Попробуй другое название.", reply_markup=category_keyboard())
            await message_or_callback.answer()
        else:
            await message_or_callback.answer("Ничего не найдено. Попробуй другое название.")
        return
    page_size = 8
    total_pages = max(1, (len(matches) + page_size - 1) // page_size)
    page = min(max(0, page), total_pages - 1)
    shown = matches[page * page_size:(page + 1) * page_size]
    builder = InlineKeyboardBuilder()
    for product in shown:
        status = "" if product["available"] else " · нет в наличии"
        builder.button(text=f"{product['name']} · {product['price']} ₽{status}"[:64], callback_data=f"product:{product['id']}")
    if page > 0:
        builder.button(text="◀️ Назад", callback_data=f"searchpage:{page-1}")
    if page + 1 < total_pages:
        builder.button(text="Вперёд ▶️", callback_data=f"searchpage:{page+1}")
    builder.button(text="🔎 Искать снова", callback_data="search:again")
    builder.button(text="❤️ В избранное", callback_data=f"fav:add:{product['id']}")
    builder.button(text="⬅️ К категориям", callback_data="categories")
    builder.adjust(1)
    text = f"🔎 <b>Результаты поиска: {escape(query)}</b>\nНайдено: {len(matches)} · страница {page+1}/{total_pages}"
    if isinstance(message_or_callback, CallbackQuery):
        await message_or_callback.message.edit_text(text, reply_markup=builder.as_markup(), parse_mode="HTML")
        await message_or_callback.answer()
    else:
        await message_or_callback.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")

def search_is_waiting(user_id):
    try:
        with db_connect() as con:
            row = con.execute("SELECT query FROM search_sessions WHERE user_id=?", (user_id,)).fetchone()
        return row is not None and row[0] == ""
    except sqlite3.Error:
        return False

@dp.callback_query(F.data.startswith("searchpage:"))
async def search_page(callback: CallbackQuery):
    with db_connect() as con:
        row = con.execute("SELECT query FROM search_sessions WHERE user_id=?", (callback.from_user.id,)).fetchone()
    if not row or not row[0]:
        await callback.answer("Начни поиск заново", show_alert=True)
        return
    await send_search_results(callback, row[0], int(callback.data.split(":", 1)[1]))

@dp.callback_query(F.data == "search:again")
async def search_again(callback: CallbackQuery):
    with db_connect() as con:
        con.execute("UPDATE search_sessions SET query='' WHERE user_id=?", (callback.from_user.id,))
    await callback.message.answer("Напиши название чая или часть названия.")
    await callback.answer()

@dp.callback_query(F.data.startswith("product:"))
async def show_product(callback: CallbackQuery):
    product_id = callback.data.split(":", 1)[1]
    product = find_product(product_id)
    if not product:
        await callback.answer("Товар не найден в каталоге. Обнови список.", show_alert=True)
        return

    caption = format_product(product)

    # Если фото нет — превращаем сообщение со списком в полную карточку,
    # вместо отправки второго сообщения.
    if not product["photo"]:
        try:
            await callback.message.edit_text(
                caption,
                reply_markup=product_keyboard(product),
                parse_mode="HTML",
            )
        except Exception:
            logging.exception("Не удалось заменить список карточкой товара %s", product["id"])
            await callback.message.answer(
                caption,
                reply_markup=product_keyboard(product),
                parse_mode="HTML",
            )
        await callback.answer()
        return

    # Telegram не позволяет превратить обычное текстовое сообщение со списком
    # в фото-сообщение, поэтому фото-карточка отправляется один раз.
    try:
        photo_value = product["photo"].strip()
        photo_path = Path(photo_value)
        candidates = []
        if photo_path.is_absolute():
            candidates.append(photo_path)
        else:
            candidates.extend([
                BASE_DIR / photo_path,
                BASE_DIR / "photos" / photo_path,
                Path.cwd() / photo_path,
                Path.cwd() / "photos" / photo_path,
            ])
        resolved_photo = next((candidate.resolve() for candidate in candidates if candidate.is_file()), None)
        photo_source = FSInputFile(str(resolved_photo)) if resolved_photo else photo_value
        if not resolved_photo:
            logging.warning(
                "Фото не найдено локально: product_id=%s, value=%r, tried=%s",
                product["id"], photo_value, [str(p) for p in candidates]
            )
        await callback.message.answer_photo(
            photo=photo_source,
            caption=caption,
            reply_markup=product_keyboard(product),
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось отправить фото товара %s (photo=%r)", product["id"], product["photo"])
        await callback.message.answer(
            caption,
            reply_markup=product_keyboard(product),
            parse_mode="HTML",
        )
    await callback.answer()

@dp.callback_query(F.data == "unavailable")
async def unavailable(callback: CallbackQuery):
    await callback.answer("Этого товара сейчас нет в наличии.", show_alert=True)

@dp.callback_query(F.data.startswith("add:"))
async def add_to_cart(callback: CallbackQuery):
    product_id = callback.data.split(":", 1)[1]
    product = find_product(product_id)
    if not product or not product["available"]:
        await callback.answer("Товара сейчас нет в наличии.", show_alert=True)
        return
    with db_connect() as con:
        con.execute("""
            INSERT INTO cart(user_id, product_id, quantity) VALUES (?, ?, 1)
            ON CONFLICT(user_id, product_id) DO UPDATE SET quantity = quantity + 1
        """, (callback.from_user.id, product_id))
        con.execute("""INSERT INTO cart_reminders(user_id, changed_at, reminded) VALUES (?, ?, 0)
            ON CONFLICT(user_id) DO UPDATE SET changed_at=excluded.changed_at, reminded=0""",
            (callback.from_user.id, __import__('time').time()))
    with db_connect() as con:
        cart_count = con.execute("SELECT COALESCE(SUM(quantity), 0) FROM cart WHERE user_id=?", (callback.from_user.id,)).fetchone()[0]
    logging.info("CART_ADD user_id=%s product_id=%s total_quantity=%s db=%s", callback.from_user.id, product_id, cart_count, DB_PATH)
    open_cart = InlineKeyboardBuilder()
    open_cart.button(text="🛒 Открыть корзину", callback_data="cart:open")
    await callback.message.answer("Добавлено в корзину 🛒", reply_markup=open_cart.as_markup())
    await callback.answer("Добавлено")

async def send_cart_view(target, user_id):
    with db_connect() as con:
        rows = con.execute("SELECT product_id, quantity FROM cart WHERE user_id = ?", (user_id,)).fetchall()
    if not rows:
        logging.warning("CART_EMPTY user_id=%s db=%s", user_id, DB_PATH)
        await target.answer("Корзина пока пуста. Нажми «🍃 Выбрать чай», чтобы добавить товары.")
        return
    catalog = {str(p["id"]): p for p in all_visible_products()}
    lines, subtotal_total = [], 0
    builder = InlineKeyboardBuilder()
    for product_id, quantity in rows:
        p = catalog.get(str(product_id))
        if not p:
            continue
        subtotal = p["price"] * quantity
        subtotal_total += subtotal
        lines.append(f"• {escape(p['name'])} × {quantity} — {subtotal} ₽")
        builder.button(text=f"Убрать: {p['name']}"[:64], callback_data=f"remove:{product_id}")
    if not lines:
        await target.answer("В корзине больше нет доступных позиций. Вернись в каталог и добавь чай заново.")
        return
    builder.button(text="✅ Оформить заказ", callback_data="checkout:begin")
    builder.adjust(1)
    total, discount_percent, discount_amount = price_with_discount(user_id, subtotal_total)
    if discount_percent:
        lines.append(f"\nСкидка клиента ({discount_percent}%): −{discount_amount} ₽")
    lines.append(f"\n<b>Итого: {total} ₽</b>")
    await target.answer("\n".join(lines), reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.message(lambda message: bool(message.from_user) and message.text and "корзина" in norm(message.text))
async def show_cart(message: Message):
    await send_cart_view(message, message.from_user.id)

@dp.callback_query(F.data == "cart:open")
async def open_cart_callback(callback: CallbackQuery):
    await send_cart_view(callback.message, callback.from_user.id)
    await callback.answer()

@dp.callback_query(F.data.startswith("remove:"))
async def remove_from_cart(callback: CallbackQuery):
    product_id = callback.data.split(":", 1)[1]
    with db_connect() as con:
        con.execute(
            "DELETE FROM cart WHERE user_id = ? AND product_id = ?",
            (callback.from_user.id, product_id),
        )
        remaining = con.execute("SELECT COUNT(*) FROM cart WHERE user_id=?", (callback.from_user.id,)).fetchone()[0]
        if remaining:
            con.execute("UPDATE cart_reminders SET changed_at=?, reminded=0 WHERE user_id=?", (__import__('time').time(), callback.from_user.id))
        else:
            con.execute("DELETE FROM cart_reminders WHERE user_id=?", (callback.from_user.id,))
    await callback.answer("Убрано из корзины")
    await callback.message.answer("Позиция удалена. Открой «🛒 Корзина», чтобы увидеть итог.")

@dp.callback_query(F.data == "checkout:begin")
async def checkout_begin(callback: CallbackQuery):
    with db_connect() as con:
        rows = con.execute("SELECT product_id, quantity FROM cart WHERE user_id = ?", (callback.from_user.id,)).fetchall()
    catalog = {str(p["id"]): p for p in all_visible_products()}
    if not rows or not any(str(pid) in catalog for pid, _ in rows):
        await callback.answer("Корзина пуста", show_alert=True)
        return
    with db_connect() as con:
        con.execute("INSERT OR REPLACE INTO checkout_sessions(user_id, step, name, phone, delivery, address) VALUES (?, 'details', ?, '', 'Уточнить по сообщению', '')", (callback.from_user.id, callback.from_user.full_name or callback.from_user.first_name or 'Покупатель'))
    await callback.message.answer("🧾 <b>Оформление заказа</b>\n\nНапишите <b>одним сообщением</b> ваш телефон и данные доставки: город, адрес или пункт выдачи. Способ доставки тоже укажите, если уже знаете.\n\nИмя и Telegram мы добавим автоматически. Пример: +7 900 123-45-67, СДЭК, пункт выдачи в Москве — адрес уточню.", parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data.startswith("delivery:"))
async def checkout_delivery(callback: CallbackQuery):
    delivery = callback.data.split(":", 1)[1]
    with db_connect() as con:
        row = con.execute("SELECT step FROM checkout_sessions WHERE user_id = ?", (callback.from_user.id,)).fetchone()
        if not row or row[0] != "delivery":
            await callback.answer("Начните оформление из корзины", show_alert=True)
            return
        con.execute("UPDATE checkout_sessions SET delivery = ?, step = 'address' WHERE user_id = ?", (delivery, callback.from_user.id))
    await callback.message.answer(f"Способ доставки: {escape(delivery)}.\n\nНапишите город, адрес или пункт выдачи. Если доставку нужно согласовать, напишите «Согласуем».", parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data == "checkout:confirm")
async def checkout_confirm(callback: CallbackQuery):
    user_id = callback.from_user.id
    with db_connect() as con:
        session = con.execute("SELECT name, phone, delivery, address, step FROM checkout_sessions WHERE user_id = ?", (user_id,)).fetchone()
        cart_rows = con.execute("SELECT product_id, quantity FROM cart WHERE user_id = ?", (user_id,)).fetchall()
    if not session or session[4] != "confirm":
        await callback.answer("Начните оформление заново из корзины", show_alert=True)
        return
    name, phone, delivery, address, _ = session
    catalog = {str(p["id"]): p for p in all_visible_products()}
    items, subtotal_total = [], 0
    for pid, qty in cart_rows:
        product = catalog.get(str(pid))
        if product and product["available"]:
            subtotal = product["price"] * qty
            subtotal_total += subtotal
            items.append({"id": str(pid), "name": product["name"], "quantity": qty, "price": product["price"], "subtotal": subtotal, "weight": product["weight"]})
    total, discount_percent, discount_amount = price_with_discount(user_id, subtotal_total)
    with db_connect() as con:
        promo_row = con.execute("SELECT active_promo FROM users WHERE user_id=?", (user_id,)).fetchone()
        promo_code = promo_row[0] if promo_row else ""
    if not items:
        await callback.answer("В корзине нет доступных товаров", show_alert=True)
        return
    with db_connect() as con:
        cur = con.execute(
            "INSERT INTO orders(user_id, name, phone, delivery, address, items_json, total, subtotal, discount_percent, discount_amount, promo_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, name, phone, delivery, address, json.dumps(items, ensure_ascii=False), total, subtotal_total, discount_percent, discount_amount, promo_code),
        )
        order_id = cur.lastrowid
        if promo_code:
            con.execute("INSERT OR IGNORE INTO promo_redemptions(code,user_id,order_id) VALUES (?,?,?)", (promo_code,user_id,order_id))
            con.execute("UPDATE promo_codes SET uses=uses+1 WHERE code=?", (promo_code,))
            con.execute("UPDATE users SET active_promo='' WHERE user_id=?", (user_id,))
        con.execute("DELETE FROM cart WHERE user_id = ?", (user_id,))
        con.execute("DELETE FROM cart_reminders WHERE user_id = ?", (user_id,))
        con.execute("DELETE FROM checkout_sessions WHERE user_id = ?", (user_id,))
    item_lines = "\n".join(f"• {escape(item['name'])} × {item['quantity']} — {item['subtotal']} ₽" for item in items)
    discount_line = f"\nСкидка клиента ({discount_percent}%): −{discount_amount} ₽" if discount_percent else ""
    await callback.message.answer(f"✅ <b>Заказ №{order_id} принят!</b>\n\n{item_lines}{discount_line}\n\n<b>Итого: {total} ₽</b>\nИмя: {escape(name)}\nТелефон: {escape(phone)}\nДоставка: {escape(delivery)}\nАдрес/пункт выдачи: {escape(address)}\n\nМы свяжемся с вами для подтверждения.", parse_mode="HTML", reply_markup=MAIN_MENU)
    if ADMIN_CHAT_ID:
        try:
            username = callback.from_user.username
            if username:
                telegram_link = f"<a href=\"https://t.me/{escape(username)}\">@{escape(username)}</a>"
                contact_url = f"https://t.me/{username}"
            else:
                telegram_link = f"<a href=\"tg://user?id={user_id}\">Открыть профиль покупателя</a>"
                contact_url = f"tg://user?id={user_id}"
            admin_keyboard = InlineKeyboardBuilder()
            admin_keyboard.button(text="✅ Подтвердить заказ", callback_data=f"admin_order:confirm:{order_id}")
            admin_keyboard.button(text="✉️ Написать покупателю", url=contact_url)
            admin_keyboard.adjust(1)
            logging.info("ORDER_NOTIFY_ATTEMPT order_id=%s admin_chat_id=%s", order_id, ADMIN_CHAT_ID)
            await callback.bot.send_message(
                int(ADMIN_CHAT_ID),
                f"🛎 <b>Новый заказ №{order_id}</b>\n\n{item_lines}{discount_line}\n\n<b>Итого: {total} ₽</b>\n\n"
                f"<b>Покупатель</b>\nИмя: {escape(name)}\nТелефон: {escape(phone)}\n"
                f"Telegram: {telegram_link}\nID: <code>{user_id}</code>\n\n"
                f"<b>Доставка</b>\nСпособ: {escape(delivery)}\nАдрес / пункт выдачи: {escape(address)}",
                parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=admin_keyboard.as_markup()
            )
        except Exception:
            logging.exception("Не удалось отправить заказ владельцу: order_id=%s admin_chat_id=%s", order_id, ADMIN_CHAT_ID)
    await callback.answer("Заказ оформлен")

@dp.callback_query(F.data.startswith("admin_order:confirm:"))
async def admin_confirm_order(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return
    with db_connect() as con:
        row = con.execute("SELECT user_id, status FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        user_id, status = row
        if status != "Новый":
            await callback.answer(f"Статус заказа: {status}", show_alert=True)
            return
        con.execute("UPDATE orders SET status='Подтверждён' WHERE id=?", (order_id,))
    try:
        await callback.bot.send_message(user_id, f"✅ Ваш заказ №{order_id} подтверждён! Скоро свяжемся с вами для согласования деталей.")
    except Exception:
        logging.exception("Не удалось уведомить клиента о подтверждении заказа №%s", order_id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Заказ подтверждён")
    await callback.message.answer(f"✅ Заказ №{order_id} подтверждён. Клиенту отправлено уведомление.")

@dp.message(lambda message: bool(message.from_user) and not is_menu_text(message) and checkout_step(message.from_user.id) is not None)
async def checkout_text_step(message: Message):
    user_id = message.from_user.id
    text = (message.text or "").strip()
    if not text:
        await message.answer("Пожалуйста, отправьте данные текстом одним сообщением.")
        return
    with db_connect() as con:
        row = con.execute("SELECT step, name, phone, delivery, address FROM checkout_sessions WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        logging.error("CHECKOUT_SESSION_MISSING user_id=%s db=%s", user_id, DB_PATH)
        await message.answer("Не удалось продолжить оформление: сессия заказа не найдена. Откройте корзину и нажмите «Оформить заказ» ещё раз.", reply_markup=MAIN_MENU)
        return
    step, name, phone, delivery, address = row
    if step != "details":
        await message.answer("Оформление уже начато. Отправьте телефон и данные доставки одним сообщением или нажмите «Отменить».")
        return

    # Сохраняем весь ответ покупателя одним полем, чтобы ничего не потерять.
    import re
    phone_match = re.search(r"(?:\+?\d[\d()\-\s]{7,}\d)", text)
    phone = phone_match.group(0).strip() if phone_match else "Не указан отдельно"
    # Убираем телефон из исходного сообщения, чтобы он не дублировался в адресе.
    details_without_phone = text
    if phone_match:
        details_without_phone = text[:phone_match.start()] + " " + text[phone_match.end():]
    details_without_phone = re.sub(r"[;,|]+", " ", details_without_phone)
    details_without_phone = " ".join(details_without_phone.split()).strip(" .,-")
    lowered = text.lower()
    if "сдэк" in lowered or "cdek" in lowered:
        delivery = "СДЭК"
    elif "ozon" in lowered or "озон" in lowered:
        delivery = "Ozon"
    elif "курьер" in lowered:
        delivery = "Курьер"
    elif "самовывоз" in lowered:
        delivery = "Самовывоз"
    else:
        delivery = "Уточнить по сообщению"
    address = (details_without_phone or "Адрес уточнить")[:1000]
    with db_connect() as con:
        con.execute("UPDATE checkout_sessions SET phone = ?, delivery = ?, address = ?, step = 'confirm' WHERE user_id = ?", (phone[:100], delivery, address, user_id))
        cart_rows = con.execute("SELECT product_id, quantity FROM cart WHERE user_id = ?", (user_id,)).fetchall()
    catalog = {str(p["id"]): p for p in all_visible_products()}
    items, subtotal_total = [], 0
    for pid, qty in cart_rows:
        product = catalog.get(str(pid))
        if product and product["available"]:
            subtotal = product["price"] * qty
            subtotal_total += subtotal
            items.append(f"• {escape(product['name'])} × {qty} — {subtotal} ₽")
    total, discount_percent, discount_amount = price_with_discount(user_id, subtotal_total)
    with db_connect() as con:
        promo_row = con.execute("SELECT active_promo FROM users WHERE user_id=?", (user_id,)).fetchone()
        promo_code = promo_row[0] if promo_row else ""
    if not items:
        await message.answer("В корзине нет доступных товаров. Вернитесь в каталог и выберите товары заново.")
        return
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Подтвердить заказ", callback_data="checkout:confirm")
    builder.button(text="❌ Отменить", callback_data="checkout:cancel")
    builder.adjust(1)
    await message.answer(
        "<b>Проверьте заказ</b>\n\n" + "\n".join(items) +
        (f"\n\nСкидка клиента ({discount_percent}%): −{discount_amount} ₽" if discount_percent else "") +
        f"\n\n<b>Итого: {total} ₽</b>\nИмя: {escape(name)}\nТелефон: {escape(phone)}\n" +
        f"Данные доставки: {escape(address)}\n\nTelegram-профиль будет прикреплён к заказу.",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )

@dp.callback_query(F.data == "checkout:cancel")
async def checkout_cancel(callback: CallbackQuery):
    with db_connect() as con:
        con.execute("DELETE FROM checkout_sessions WHERE user_id = ?", (callback.from_user.id,))
    await callback.message.answer("Оформление отменено. Товары остались в корзине.", reply_markup=MAIN_MENU)
    await callback.answer()

def checkout_step(user_id):
    try:
        with db_connect() as con:
            row = con.execute("SELECT step FROM checkout_sessions WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None

@dp.message(F.text == "🏷 Промокод")
async def promo_prompt(message: Message):
    with db_connect() as con:
        con.execute("UPDATE users SET promo_waiting=1 WHERE user_id=?", (message.from_user.id,))
    await message.answer("Отправь промокод одним сообщением. Чтобы убрать действующий промокод, напиши СБРОС.")

@dp.message(lambda message: bool(message.from_user) and not is_menu_text(message) and promo_is_waiting(message.from_user.id))
async def promo_apply(message: Message):
    user_id = message.from_user.id
    code = (message.text or "").strip().upper()
    with db_connect() as con:
        con.execute("UPDATE users SET promo_waiting=0 WHERE user_id=?", (user_id,))
        if code in {"СБРОС", "СБРОСИТЬ", "ОТМЕНА"}:
            con.execute("UPDATE users SET active_promo='' WHERE user_id=?", (user_id,))
            await message.answer("Промокод отключён.", reply_markup=MAIN_MENU)
            return
        promo = con.execute("SELECT percent,max_uses,uses,active,expires_at FROM promo_codes WHERE code=?", (code,)).fetchone()
        already = con.execute("SELECT 1 FROM promo_redemptions WHERE code=? AND user_id=?", (code,user_id)).fetchone()
    if not promo or not promo[3]:
        await message.answer("Такого действующего промокода нет. Проверь написание.", reply_markup=MAIN_MENU)
        return
    from datetime import datetime
    if promo[1] and promo[2] >= promo[1]:
        await message.answer("У этого промокода закончились использования.", reply_markup=MAIN_MENU); return
    if promo[4] and promo[4] < datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
        await message.answer("Срок действия промокода закончился.", reply_markup=MAIN_MENU); return
    if already:
        await message.answer("Ты уже использовал этот промокод.", reply_markup=MAIN_MENU); return
    with db_connect() as con:
        con.execute("UPDATE users SET active_promo=? WHERE user_id=?", (code,user_id))
    await message.answer(f"✅ Промокод {escape(code)} применён: скидка {promo[0]}%. Она не суммируется с персональной скидкой и уровнем лояльности — применяется большая.", reply_markup=MAIN_MENU, parse_mode="HTML")

def promo_is_waiting(user_id):
    with db_connect() as con:
        row = con.execute("SELECT promo_waiting FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row[0])

@dp.message(F.text == "❤️ Избранное")
async def favorites(message: Message):
    user_id = message.from_user.id
    with db_connect() as con:
        rows = con.execute("SELECT product_id FROM favorites WHERE user_id=? ORDER BY created_at DESC", (user_id,)).fetchall()
    products = [find_product(row[0]) for row in rows]
    products = [p for p in products if p]
    if not products:
        await message.answer("❤️ Избранное пока пустое. Открой чай в каталоге и нажми «❤️ В избранное».", reply_markup=MAIN_MENU)
        return
    builder = InlineKeyboardBuilder()
    for product in products:
        status = "" if product["available"] else " · нет в наличии"
        builder.button(text=f"{product['name']} · {product['price']} ₽{status}"[:64], callback_data=f"product:{product['id']}")
        builder.button(text=f"Убрать: {product['name']}"[:60], callback_data=f"fav:remove:{product['id']}")
    builder.adjust(1)
    await message.answer("❤️ <b>Избранное</b>\nВыбери товар, чтобы открыть карточку, или убери его из списка.", reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.callback_query(F.data.startswith("fav:add:"))
async def favorite_add(callback: CallbackQuery):
    product_id = callback.data.split(":", 2)[2]
    if not find_product(product_id):
        await callback.answer("Товар не найден в каталоге.", show_alert=True)
        return
    with db_connect() as con:
        con.execute("INSERT OR IGNORE INTO favorites(user_id, product_id) VALUES (?,?)", (callback.from_user.id, product_id))
    await callback.answer("Добавлено в избранное ❤️")

@dp.callback_query(F.data.startswith("fav:remove:"))
async def favorite_remove(callback: CallbackQuery):
    product_id = callback.data.split(":", 2)[2]
    with db_connect() as con:
        con.execute("DELETE FROM favorites WHERE user_id=? AND product_id=?", (callback.from_user.id, product_id))
    await callback.answer("Убрано из избранного")
    # Обновляем список избранного в том же сообщении.
    with db_connect() as con:
        rows = con.execute("SELECT product_id FROM favorites WHERE user_id=? ORDER BY created_at DESC", (callback.from_user.id,)).fetchall()
    products = [find_product(row[0]) for row in rows]
    products = [p for p in products if p]
    if not products:
        await callback.message.edit_text("❤️ Избранное пусто.")
        return
    builder = InlineKeyboardBuilder()
    for product in products:
        status = "" if product["available"] else " · нет в наличии"
        builder.button(text=f"{product['name']} · {product['price']} ₽{status}"[:64], callback_data=f"product:{product['id']}")
        builder.button(text=f"Убрать: {product['name']}"[:60], callback_data=f"fav:remove:{product['id']}")
    builder.adjust(1)
    await callback.message.edit_reply_markup(reply_markup=builder.as_markup())

@dp.message(F.text == "👤 Профиль")
async def profile(message: Message):
    info = loyalty_info(message.from_user.id)
    discount_source = f"Персональная скидка: {info['personal']}%" if info["personal"] else f"Скидка по уровню: {info['level_discount']}%"
    next_line = f"До следующего уровня: ещё {max(0, info['next_threshold'] - info['spent'])} ₽\n" if info["next_threshold"] is not None else "У вас максимальный уровень!\n"
    await message.answer(
        f"👤 <b>Ваш профиль</b>\n\nИмя: {escape(message.from_user.full_name or message.from_user.first_name or 'Покупатель')}\n"
        f"Telegram: @{escape(message.from_user.username) if message.from_user.username else 'не указан'}\n"
        f"Telegram ID: <code>{message.from_user.id}</code>\n\n"
        f"🏷 Уровень: <b>{escape(info['level'])}</b>\n{discount_source}\n"
        f"Потрачено на выполненные заказы: {info['spent']} ₽\n{next_line}"
        f"🎁 Бонусный баланс: {info['bonus']} ₽\n\n"
        "Персональную скидку может назначить владелец магазина. Бонусные рубли пока не списываются вместе со скидкой.",
        parse_mode="HTML",
    )

@dp.message(F.text == "📦 Мои заказы")
async def orders(message: Message):
    with db_connect() as con:
        rows = con.execute("SELECT id, total, status, created_at FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 10", (message.from_user.id,)).fetchall()
    if not rows:
        await message.answer("Пока у вас нет оформленных заказов.")
        return
    builder = InlineKeyboardBuilder()
    lines = []
    for oid, total, status, created in rows:
        lines.append(f"Заказ №{oid} — {total} ₽\nСтатус: {escape(status)}\nДата: {escape(created or '')}")
        builder.button(text=f"🔁 Повторить заказ №{oid}", callback_data=f"order:repeat:{oid}")
    builder.adjust(1)
    await message.answer("📦 <b>Ваши заказы</b>\n\n" + "\n\n".join(lines), parse_mode="HTML", reply_markup=builder.as_markup())

@dp.callback_query(F.data.startswith("order:repeat:"))
async def repeat_order(callback: CallbackQuery):
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Не удалось определить заказ", show_alert=True)
        return
    with db_connect() as con:
        row = con.execute("SELECT items_json FROM orders WHERE id=? AND user_id=?", (order_id, callback.from_user.id)).fetchone()
    if not row:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    try:
        old_items = json.loads(row[0] or "[]")
    except (TypeError, json.JSONDecodeError):
        old_items = []
    catalog = {str(p["id"]): p for p in all_visible_products()}
    added, unavailable = [], []
    with db_connect() as con:
        for item in old_items:
            pid = str(item.get("id", ""))
            product = catalog.get(pid)
            if not product or not product.get("available"):
                unavailable.append(str(item.get("name", pid)))
                continue
            try:
                qty = max(1, int(item.get("quantity", 1)))
            except (TypeError, ValueError):
                qty = 1
            con.execute("""INSERT INTO cart(user_id, product_id, quantity) VALUES (?, ?, ?)
                ON CONFLICT(user_id, product_id) DO UPDATE SET quantity=quantity+excluded.quantity""",
                (callback.from_user.id, pid, qty))
            con.execute("""INSERT INTO cart_reminders(user_id, changed_at, reminded) VALUES (?, ?, 0)
                ON CONFLICT(user_id) DO UPDATE SET changed_at=excluded.changed_at, reminded=0""",
                (callback.from_user.id, __import__('time').time()))
            added.append(f"• {escape(product['name'])} × {qty} — по текущей цене {product['price']} ₽")
    if not added:
        await callback.answer("Товары из заказа сейчас недоступны", show_alert=True)
        return
    text = "🔁 <b>Товары добавлены в корзину</b>\n\n" + "\n".join(added)
    if unavailable:
        text += "\n\n⚠️ Нет в наличии:\n" + "\n".join(f"• {escape(name)}" for name in unavailable)
    text += "\n\nЦены актуальные. Проверь корзину перед оформлением."
    await callback.message.answer(text, parse_mode="HTML", reply_markup=MAIN_MENU)
    await callback.answer("Заказ повторён")

@dp.message(F.text == "🎁 Бонусы")
async def bonuses(message: Message):
    info = loyalty_info(message.from_user.id)
    await message.answer(
        f"🎁 <b>Ваша программа лояльности</b>\n\nУровень: {escape(info['level'])}\n"
        f"Скидка сейчас: {info['discount']}%\nНакоплено покупок: {info['spent']} ₽\n"
        f"Бонусный баланс: {info['bonus']} ₽\n\n"
        "Скидка и бонусы не суммируются. Списание бонусных рублей подключим отдельно.",
        parse_mode="HTML",
    )

@dp.message(F.text == "💬 Поддержка")
async def support(message: Message):
    await message.answer("Напиши сюда свой вопрос — сообщение увидим в этом чате. Для быстрого заказа можно также написать в Telegram-магазин.")

# Пошаговое добавление товара владельцем прямо в Telegram.
ADMIN_ADD_STATES = {}


def save_new_product_to_csv(product):
    path = catalog_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["id", "category", "name", "price", "weight", "available", "show", "description", "photo"]
    rows = []
    if path.exists():
        for encoding in ("utf-8-sig", "cp1251"):
            try:
                with path.open("r", encoding=encoding, newline="") as f:
                    sample = f.read(4096)
                    f.seek(0)
                    try:
                        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
                    except csv.Error:
                        dialect = csv.excel
                    reader = csv.DictReader(f, dialect=dialect)
                    old_fields = reader.fieldnames or fields
                    rows = list(reader)
                fields = old_fields
                break
            except UnicodeDecodeError:
                continue
    if any(str(row.get("id", "")) == str(product["id"]) for row in rows):
        raise ValueError("Товар с таким ID уже существует")
    rows.append(product)
    # Перезаписываем целиком атомарно, сохраняя все прежние позиции.
    import tempfile
    fd, temp_name = tempfile.mkstemp(prefix="catalog_", suffix=".csv", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def update_catalog_product(product_id, field, value):
    """Обновляет одно поле товара в CSV, не затрагивая остальные позиции."""
    path = catalog_file_path()
    if not path.exists():
        raise FileNotFoundError(f"Каталог не найден: {path}")
    rows = []
    found = False
    fields = None
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            with path.open("r", encoding=encoding, newline="") as f:
                sample = f.read(4096)
                f.seek(0)
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
                except csv.Error:
                    dialect = csv.excel
                reader = csv.DictReader(f, dialect=dialect)
                fields = reader.fieldnames or ["id", "category", "name", "price", "weight", "available", "show", "description", "photo"]
                rows = list(reader)
            break
        except UnicodeDecodeError:
            continue
    if fields is None:
        raise ValueError("Не удалось прочитать каталог")
    for row in rows:
        if str(row.get("id", "")) == str(product_id):
            row[field] = value
            found = True
            break
    if not found:
        raise ValueError("Товар не найден в каталоге")
    import tempfile
    fd, temp_name = tempfile.mkstemp(prefix="catalog_", suffix=".csv", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)



def all_catalog_products():
    """Все позиции каталога для админского редактирования, включая скрытые и без цены."""
    path = catalog_file_path()
    if not path.exists():
        return []
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            with path.open("r", encoding=encoding, newline="") as f:
                sample = f.read(4096)
                f.seek(0)
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\\t")
                except csv.Error:
                    dialect = csv.excel
                reader = csv.DictReader(f, dialect=dialect)
                products = []
                for index, row in enumerate(reader, start=1):
                    name = get_col(row, "name", "Название", "Наименование")
                    if not name:
                        continue
                    price_raw = get_col(row, "price", "Цена ₽", "Цена", "Стоимость")
                    try:
                        price = int(float(price_raw.replace("₽", "").replace(" ", "").replace(",", ".")))
                    except (ValueError, AttributeError):
                        price = 0
                    products.append({
                        "id": get_col(row, "id", "ID", "Артикул") or str(index),
                        "name": name,
                        "price": price,
                        "weight": get_col(row, "weight", "Вес", "Фасовка"),
                    })
                return products
        except UnicodeDecodeError:
            continue
        except Exception:
            logging.exception("Не удалось прочитать все товары для редактирования")
            return []
    return []

ADMIN_EDIT_STATES = {}
EDITABLE_PRODUCT_FIELDS = {
    "name": ("Название", "name"),
    "price": ("Цена", "price"),
    "weight": ("Вес / фасовка", "weight"),
    "description": ("Описание", "description"),
    "photo": ("Фотография", "photo"),
}


EDIT_PRODUCTS_PER_PAGE = 20


async def send_edit_products_page(message, page=0):
    products = all_catalog_products()
    if not products:
        await message.answer("В каталоге пока нет товаров для редактирования.")
        return
    total_pages = (len(products) + EDIT_PRODUCTS_PER_PAGE - 1) // EDIT_PRODUCTS_PER_PAGE
    page = max(0, min(int(page), total_pages - 1))
    start = page * EDIT_PRODUCTS_PER_PAGE
    builder = InlineKeyboardBuilder()
    for index in range(start, min(start + EDIT_PRODUCTS_PER_PAGE, len(products))):
        product = products[index]
        builder.button(text=product["name"][:60], callback_data=f"edit:pick:{index}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"edit:page:{page-1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"edit:page:{page+1}"))
    builder.adjust(1)
    if nav:
        builder.row(*nav)
    await message.answer(
        f"✏️ Выбери товар для редактирования (страница {page+1}/{total_pages}, всего {len(products)}):",
        reply_markup=builder.as_markup()
    )


@dp.callback_query(F.data == "admin:edit_product")
async def admin_edit_product_start(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await send_edit_products_page(callback.message, 0)
    await callback.answer()


@dp.callback_query(F.data.startswith("edit:page:"))
async def admin_edit_product_page(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        page = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректная страница", show_alert=True)
        return
    await send_edit_products_page(callback.message, page)
    await callback.answer()


@dp.callback_query(F.data.startswith("edit:pick:"))
async def admin_edit_product_pick(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        index = int(callback.data.rsplit(":", 1)[1])
        products = all_catalog_products()
        product = products[index]
    except (ValueError, IndexError):
        await callback.answer("Список товаров обновился. Открой редактирование заново.", show_alert=True)
        return
    ADMIN_ADD_STATES.pop(callback.from_user.id, None)
    ADMIN_EDIT_STATES[callback.from_user.id] = {"product_id": str(product["id"])}
    builder = InlineKeyboardBuilder()
    for field, (label, _) in EDITABLE_PRODUCT_FIELDS.items():
        builder.button(text=label, callback_data=f"edit:field:{field}")
    builder.adjust(1)
    await callback.message.answer(
        f"Товар: <b>{escape(product['name'])}</b>\nЦена: {product['price']} ₽\nВес: {escape(product['weight'])}\n\nЧто изменить?",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("adminproduct:edit:"))
async def admin_edit_from_product_card(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    product_id = callback.data.rsplit(":", 1)[1]
    product = next((p for p in all_catalog_products() if str(p["id"]) == product_id), None)
    if not product:
        await callback.answer("Товар не найден в каталоге.", show_alert=True)
        return
    ADMIN_ADD_STATES.pop(callback.from_user.id, None)
    ADMIN_EDIT_STATES[callback.from_user.id] = {"product_id": product_id}
    builder = InlineKeyboardBuilder()
    for field, (label, _) in EDITABLE_PRODUCT_FIELDS.items():
        builder.button(text=label, callback_data=f"edit:field:{field}")
    builder.adjust(1)
    await callback.message.answer(
        f"✏️ Редактирование товара: <b>{escape(product['name'])}</b>\\nЧто изменить?",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("edit:field:"))
async def admin_edit_product_field(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    state = ADMIN_EDIT_STATES.get(callback.from_user.id)
    field = callback.data.rsplit(":", 1)[1]
    if not state or field not in EDITABLE_PRODUCT_FIELDS:
        await callback.answer("Сначала выбери товар заново.", show_alert=True)
        return
    state["field"] = field
    prompts = {
        "name": "Пришли новое название товара:",
        "price": "Пришли новую цену в рублях (только число):",
        "weight": "Пришли новый вес / фасовку:",
        "description": "Пришли новое описание:",
        "photo": "Пришли новую фотографию товара одним сообщением.",
    }
    await callback.message.answer(prompts[field] + "\nДля отмены напиши /cancel.")
    await callback.answer()


@dp.message(lambda m: bool(m.from_user and m.from_user.id in ADMIN_EDIT_STATES))
async def admin_edit_product_value(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    state = ADMIN_EDIT_STATES.get(message.from_user.id, {})
    if (message.text or "").strip().casefold() in {"/cancel", "отмена", "сброс"}:
        ADMIN_EDIT_STATES.pop(message.from_user.id, None)
        await message.answer("Редактирование отменено.")
        return
    field = state.get("field")
    if not field:
        await message.answer("Выбери поле для изменения в меню редактирования.")
        return
    if field == "photo":
        if not message.photo:
            await message.answer("Нужно отправить фотографию одним сообщением.")
            return
        value = message.photo[-1].file_id
    else:
        value = (message.text or "").strip()
        if not value:
            await message.answer("Пришли новое значение текстом.")
            return
        if field == "price":
            try:
                value = int(float(value.replace(" ", "").replace(",", ".")))
                if value <= 0:
                    raise ValueError
            except ValueError:
                await message.answer("Цена должна быть положительным числом, например 1250.")
                return
    try:
        update_catalog_product(state["product_id"], field, value)
    except Exception as exc:
        logging.exception("Не удалось обновить товар")
        await message.answer(f"Не удалось сохранить изменение: {escape(str(exc))}")
        return
    ADMIN_EDIT_STATES.pop(message.from_user.id, None)
    await message.answer("✅ Изменение сохранено в каталоге. Чтобы изменить ещё одно поле, снова открой /admin → Редактировать товар.")


@dp.callback_query(F.data == "admin:add_product")
async def admin_add_product_start(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ADMIN_EDIT_STATES.pop(callback.from_user.id, None)
    ADMIN_ADD_STATES[callback.from_user.id] = {"step": "name"}
    await callback.message.answer("➕ Добавление товара\n\n1/6. Напиши название товара:")
    await callback.answer()


@dp.message(lambda m: bool(m.from_user and m.from_user.id in ADMIN_ADD_STATES))
async def admin_add_product_step(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    state = ADMIN_ADD_STATES.get(message.from_user.id)
    if not state:
        return
    step = state["step"]
    cancel_text = (message.text or "").strip().casefold()
    if cancel_text in {"отмена", "/cancel", "сброс", "/reset", "/admin"}:
        ADMIN_ADD_STATES.pop(message.from_user.id, None)
        await message.answer("Добавление товара отменено.")
        if cancel_text == "/admin":
            builder = InlineKeyboardBuilder()
            builder.button(text="➕ Добавить товар", callback_data="admin:add_product")
            builder.button(text="✏️ Редактировать товар", callback_data="admin:edit_product")
            builder.button(text="📦 Управление наличием", callback_data="admin:stock")
            builder.button(text="🎟 Промокоды", callback_data="admin:promos")
            builder.button(text="ℹ️ Все команды", callback_data="admin:help")
            builder.adjust(1)
            await message.answer("🔐 <b>Панель администратора</b>\nВыбери раздел:", reply_markup=builder.as_markup(), parse_mode="HTML")
        return
    if step == "photo":
        if message.text and message.text.strip().lower() == "пропустить":
            state["photo"] = ""
            state["step"] = "finish"
        elif message.photo:
            state["photo"] = message.photo[-1].file_id
            state["step"] = "finish"
        else:
            await message.answer("Пришли фотографию товара одним сообщением или напиши «пропустить».")
            return
    else:
        value = (message.text or "").strip()
        if not value:
            await message.answer("Отправь текстом, пожалуйста.")
            return
        if step == "name":
            state["name"] = value
            state["step"] = "category"
            await message.answer("2/6. Категория (например: Габа, Улуны, Шу пуэр):")
            return
        if step == "category":
            state["category"] = value
            state["step"] = "price"
            await message.answer("3/6. Цена в рублях (только число):")
            return
        if step == "price":
            try:
                price = int(float(value.replace(" ", "").replace(",", ".")))
                if price <= 0:
                    raise ValueError
            except ValueError:
                await message.answer("Нужна положительная цена числом, например 1250.")
                return
            state["price"] = price
            state["step"] = "weight"
            await message.answer("4/6. Вес / фасовка (например: 50 г):")
            return
        if step == "weight":
            state["weight"] = value
            state["step"] = "description"
            await message.answer("5/6. Описание товара:")
            return
        if step == "description":
            state["description"] = value
            state["step"] = "photo"
            await message.answer("6/6. Пришли фотографию товара (или напиши «пропустить»):")
            return
    if state.get("step") == "finish":
        import re
        base = re.sub(r"[^a-z0-9]+", "_", state["name"].lower()).strip("_")
        product_id = (base[:32] or "product")
        product_id = f"{product_id}_{__import__('time').strftime('%y%m%d%H%M%S')}"
        product = {
            "id": product_id, "category": state["category"], "name": state["name"],
            "price": state["price"], "weight": state["weight"], "available": "yes",
            "show": "yes", "description": state["description"], "photo": state.get("photo", ""),
        }
        try:
            save_new_product_to_csv(product)
        except Exception as exc:
            logging.exception("Не удалось добавить товар в каталог")
            await message.answer(f"Не удалось сохранить товар: {escape(str(exc))}. Попробуй ещё раз или напиши /cancel.")
            return
        ADMIN_ADD_STATES.pop(message.from_user.id, None)
        await message.answer(
            f"✅ Товар добавлен в каталог!\n\n<b>{escape(product['name'])}</b>\n"
            f"Категория: {escape(product['category'])}\nЦена: {product['price']} ₽\n"
            f"Вес: {escape(product['weight'])}\nФото: {'добавлено' if product['photo'] else 'нет'}\n\n"
            "Каталог сохранён на диске сервера. Для сохранения после перезапуска Railway каталог должен находиться на постоянном Volume.",
            parse_mode="HTML"
        )


BROADCAST_WAITING = set()


@dp.message(Command("broadcast"))
async def admin_broadcast_start(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    BROADCAST_WAITING.add(message.from_user.id)
    await message.answer("✉️ Пришли одним сообщением текст или фотографию с подписью для рассылки подписчикам. Для отмены напиши /cancel.")


@dp.message(lambda m: bool(m.from_user and m.from_user.id in BROADCAST_WAITING))
async def admin_broadcast_send(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    if (message.text or "").strip().lower() in {"/cancel", "отмена", "сброс"}:
        BROADCAST_WAITING.discard(message.from_user.id)
        await message.answer("Рассылка отменена.")
        return
    if not message.text and not message.photo:
        await message.answer("Отправь текст или фотографию с подписью; для отмены /cancel.")
        return
    BROADCAST_WAITING.discard(message.from_user.id)
    with db_connect() as con:
        recipients = [row[0] for row in con.execute("SELECT user_id FROM users WHERE marketing_opt_in=1").fetchall()]
    sent = failed = 0
    for user_id in recipients:
        try:
            await message.bot.copy_message(chat_id=user_id, from_chat_id=message.chat.id, message_id=message.message_id)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception as exc:
            failed += 1
            logging.info("Broadcast failed user_id=%s error=%s", user_id, exc)
    await message.answer(f"Рассылка завершена. Отправлено: {sent}; не доставлено: {failed}; подписчиков: {len(recipients)}.")


@dp.message(Command("admin"))
async def admin_panel(message: Message):
    # Команда доступна только владельцу, остальные пользователи её не видят.
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Добавить товар", callback_data="admin:add_product")
    builder.button(text="✏️ Редактировать товар", callback_data="admin:edit_product")
    builder.button(text="🍵 Создать мероприятие", callback_data="admin:create_event")
    builder.button(text="📦 Управление наличием", callback_data="admin:stock")
    builder.button(text="🎟 Промокоды", callback_data="admin:promos")
    builder.button(text="✉️ Рассылка", callback_data="admin:broadcast")
    builder.button(text="👥 Подписчики рассылки", callback_data="admin:subscribers")
    builder.button(text="ℹ️ Все команды", callback_data="admin:help")
    builder.adjust(1)
    await message.answer(
        "🔐 <b>Панель администратора</b>\nВыбери раздел:",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )

@dp.callback_query(F.data.startswith("admin:"))
async def admin_panel_action(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    if action == "create_event":
        EVENT_CREATE_STATES[callback.from_user.id] = {"step":"title"}
        await callback.message.answer("Создание мероприятия.\n1/6. Название:")
    elif action == "add_product":
        ADMIN_EDIT_STATES.pop(callback.from_user.id, None)
        ADMIN_ADD_STATES[callback.from_user.id] = {"step": "name"}
        await callback.message.answer("➕ Добавление товара\n\n1/6. Напиши название товара:")
    elif action == "stock":
        products = all_visible_products()
        if not products:
            await callback.message.answer("Каталог пуст.")
        else:
            await callback.message.answer("📦 <b>Управление наличием</b>\nНажми на товар, чтобы изменить статус:", parse_mode="HTML")
            for product in products:
                status = "✅ В наличии" if product["available"] else "❌ Нет в наличии"
                kb = InlineKeyboardBuilder()
                kb.button(text=f"{status} · {product['name']}"[:64], callback_data=f"stock:toggle:{product['id']}")
                await callback.message.answer(f"<b>{escape(product['name'])}</b> · {product['price']} ₽", parse_mode="HTML", reply_markup=kb.as_markup())
    elif action == "broadcast":
        with db_connect() as con:
            count = con.execute("SELECT COUNT(*) FROM users WHERE marketing_opt_in=1").fetchone()[0]
        await callback.message.answer(f"✉️ Подписчиков на новости и акции: {count}\nДля отправки: /broadcast")
    elif action == "subscribers":
        with db_connect() as con:
            rows = con.execute(
                "SELECT user_id, username, first_name FROM users "
                "WHERE marketing_opt_in=1 ORDER BY first_name COLLATE NOCASE, user_id"
            ).fetchall()
        if not rows:
            await callback.message.answer("Пока нет подписчиков на рассылку.")
        else:
            await callback.message.answer(f"👥 Подписчиков на рассылку: {len(rows)}")
            lines = []
            for user_id, username, first_name in rows:
                name = escape(first_name or "Без имени")
                handle = f" · @{escape(username)}" if username else ""
                lines.append(f"• {name}{handle} — <code>{user_id}</code>")
            # Telegram ограничивает длину сообщения; отправляем список частями.
            chunk = ""
            for line in lines:
                if len(chunk) + len(line) + 1 > 3500:
                    await callback.message.answer(chunk, parse_mode="HTML")
                    chunk = ""
                chunk += line + "\n"
            if chunk:
                await callback.message.answer(chunk, parse_mode="HTML")
    elif action == "promos":
        await callback.message.answer(
            "🎟 <b>Промокоды</b>\nСоздать: /promo_create КОД ПРОЦЕНТ [ЛИМИТ]\n"
            "Список: /promo_list\nОтключить: /promo_off КОД", parse_mode="HTML"
        )
    elif action == "help":
        await callback.message.answer(
            "Команды администратора:\n/stock — наличие товаров\n/client TELEGRAM_ID — карточка клиента\n"
            "/discount TELEGRAM_ID ПРОЦЕНТ — скидка (0 снимает)\n"
            "/promo_create КОД ПРОЦЕНТ [ЛИМИТ] — создать промокод\n"
            "/promo_list — список промокодов\n/promo_off КОД — отключить промокод\n"
            "/order_done НОМЕР — завершить заказ и начислить покупку"
        )
    await callback.answer()

@dp.message(Command("stock"))
async def admin_stock(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    products = all_visible_products()
    if not products:
        await message.answer("Каталог пуст.")
        return
    await message.answer("📦 <b>Управление наличием</b>\nНажми на товар, чтобы изменить статус:", parse_mode="HTML")
    for product in products:
        status = "✅ В наличии" if product["available"] else "❌ Нет в наличии"
        builder = InlineKeyboardBuilder()
        builder.button(
            text=f"{status} · {product['name']}"[:64],
            callback_data=f"stock:toggle:{product['id']}",
        )
        await message.answer(
            f"<b>{escape(product['name'])}</b> · {product['price']} ₽",
            parse_mode="HTML", reply_markup=builder.as_markup()
        )

@dp.callback_query(F.data.startswith("stock:toggle:"))
async def admin_stock_toggle(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    product_id = callback.data.split(":", 2)[2]
    product = next((p for p in all_visible_products() if str(p["id"]) == product_id), None)
    if not product:
        await callback.answer("Товар не найден", show_alert=True)
        return
    new_status = not product["available"]
    with db_connect() as con:
        con.execute(
            "INSERT INTO product_overrides(product_id, available, show_product) VALUES (?, ?, NULL) "
            "ON CONFLICT(product_id) DO UPDATE SET available=excluded.available",
            (product_id, int(new_status)),
        )
    status = "✅ В наличии" if new_status else "❌ Нет в наличии"
    builder = InlineKeyboardBuilder()
    builder.button(text=f"{status} · {product['name']}"[:64], callback_data=f"stock:toggle:{product_id}")
    try:
        await callback.message.edit_reply_markup(reply_markup=builder.as_markup())
    except Exception:
        pass
    await callback.answer(f"Статус изменён: {status}")

@dp.message(Command("client"))
async def admin_client(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /client TELEGRAM_ID")
        return
    user_id = int(parts[1])
    with db_connect() as con:
        user = con.execute("SELECT username, first_name, total_spent, personal_discount, bonus_balance FROM users WHERE user_id=?", (user_id,)).fetchone()
        orders_count = con.execute("SELECT COUNT(*) FROM orders WHERE user_id=?", (user_id,)).fetchone()[0]
    if not user:
        # Участник мог записаться на мероприятие до появления общей карточки клиента.
        with db_connect() as con:
            booking_user = con.execute(
                "SELECT username, first_name FROM event_bookings WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if booking_user:
                con.execute(
                    "INSERT INTO users(user_id, username, first_name) VALUES (?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
                    (user_id, booking_user[0], booking_user[1]),
                )
                user = con.execute(
                    "SELECT username, first_name, total_spent, personal_discount, bonus_balance FROM users WHERE user_id=?",
                    (user_id,),
                ).fetchone()
    if not user:
        await message.answer("Клиент ещё не запускал бота и не записывался на мероприятия.")
        return
    username, first_name, spent, personal, bonus = user
    info = loyalty_info(user_id)
    username_text = f'<a href="https://t.me/{escape(username)}">@{escape(username)}</a>' if username else "не указан"
    await message.answer(
        f"👤 <b>Клиент</b>\nИмя: {escape(first_name or '—')}\nTelegram: {username_text}\nID: <code>{user_id}</code>\n"
        f"Заказов: {orders_count}\nВыполненные покупки: {spent} ₽\nУровень: {escape(info['level'])}\n"
        f"Скидка по уровню: {info['level_discount']}%\nПерсональная скидка: {personal}%\nБонусы: {bonus} ₽\n\n"
        f"Назначить скидку: <code>/discount {user_id} 15</code>\nСнять персональную скидку: <code>/discount {user_id} 0</code>\n"
        f"Написать через бота: <code>/message {user_id} Привет!</code>",
        parse_mode="HTML",
    )

@dp.message(Command("message"))
async def admin_message_user(message: Message):
    """Send a private bot message to a known customer by Telegram ID."""
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Использование: /message TELEGRAM_ID текст сообщения")
        return
    user_id = int(parts[1])
    text_to_send = parts[2].strip()
    if not text_to_send:
        await message.answer("Напиши текст сообщения после ID.")
        return
    with db_connect() as con:
        exists = con.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone()
    if not exists:
        await message.answer("Этого пользователя нет в базе. Он ещё не запускал бота через /start.")
        return
    try:
        await message.bot.send_message(user_id, text_to_send)
        await message.answer("✅ Сообщение отправлено через бота.")
    except Exception as exc:
        logging.exception("Не удалось отправить личное сообщение user_id=%s", user_id)
        await message.answer("Не удалось доставить сообщение. Возможно, пользователь заблокировал бота или ещё не запускал его.")


@dp.message(Command("discount"))
async def admin_discount(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return

    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[2].isdigit():
        await message.answer(
            "Использование:\n"
            "/discount @username 30\n"
            "/discount https://t.me/username 30\n"
            "/discount TELEGRAM_ID 30\n"
            "0 — снять персональную скидку."
        )
        return

    target, percent_text = parts[1], parts[2]
    percent = int(percent_text)
    if percent > 50:
        await message.answer("Для безопасности скидка не может превышать 50%.")
        return

    user_id = None
    if target.isdigit():
        user_id = int(target)
    else:
        # Принимаем @username, t.me/username и https://t.me/username.
        username = target.strip().rstrip("/")
        username = username.split("?")[0]
        if "t.me/" in username.lower():
            username = username[username.lower().rfind("t.me/") + 5:]
        username = username.lstrip("@").strip()
        # Ссылки-приглашения и ссылки на посты не являются username.
        if not username or "/" in username or username.startswith("+"):
            await message.answer("Не понял username. Пришли @username или числовой Telegram ID.")
            return
        with db_connect() as con:
            row = con.execute(
                "SELECT user_id FROM users WHERE lower(ltrim(username, '@')) = lower(?) LIMIT 1",
                (username,),
            ).fetchone()
        if row:
            user_id = int(row[0])

    if user_id is None:
        await message.answer(
            f"Клиент {escape(target)} не найден в базе этой версии бота.\n"
            "Если он оформлял заказ, возможно, заказ и текущая база находятся в разных хранилищах. "
            "Проверь числовой ID клиента в старом заказе командой /client ID."
        )
        return

    with db_connect() as con:
        # Если клиент уже оформил заказ, но его строка в users отсутствует,
        # создаём её по Telegram ID из уведомления о заказе.
        con.execute(
            "INSERT OR IGNORE INTO users(user_id) VALUES (?)",
            (user_id,),
        )
        con.execute(
            "UPDATE users SET personal_discount=? WHERE user_id=?",
            (percent, user_id),
        )

    await message.answer(
        f"✅ Персональная скидка для клиента <code>{user_id}</code> установлена: {percent}%.",
        parse_mode="HTML",
    )
    try:
        await message.bot.send_message(
            user_id,
            f"🎁 Для вас установлена персональная скидка {percent}% в «Чайной лавке дяди Лёши»." if percent else
            "Персональная скидка в «Чайной лавке дяди Лёши» отменена.",
        )
    except Exception:
        logging.info("Не удалось уведомить клиента %s об изменении скидки", user_id)

@dp.message(Command("promo_create"))
async def admin_promo_create(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    parts = (message.text or "").split()
    if len(parts) not in (3,4) or not parts[2].isdigit() or (len(parts)==4 and not parts[3].isdigit()):
        await message.answer("Создать промокод: /promo_create КОД ПРОЦЕНТ [ЛИМИТ]\nПример: /promo_create TEA10 10 100\nЛимит 0 или без лимита = без ограничения.")
        return
    code, percent = parts[1].upper(), int(parts[2])
    limit = int(parts[3]) if len(parts)==4 else 0
    if not code.isalnum() or not 1 <= percent <= 50 or limit < 0:
        await message.answer("Код — латинские буквы/цифры без пробелов, скидка от 1 до 50%, лимит неотрицательный."); return
    with db_connect() as con:
        con.execute("INSERT INTO promo_codes(code,percent,max_uses,uses,active) VALUES (?,?,?,0,1) ON CONFLICT(code) DO UPDATE SET percent=excluded.percent,max_uses=excluded.max_uses,uses=0,active=1,expires_at=NULL", (code,percent,limit))
        con.execute("DELETE FROM promo_redemptions WHERE code=?", (code,))
    await message.answer(f"✅ Промокод {escape(code)} создан: скидка {percent}%, лимит: {limit if limit else 'без ограничений'}.", parse_mode="HTML")

@dp.message(Command("promo_list"))
async def admin_promo_list(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0): return
    with db_connect() as con:
        rows = con.execute("SELECT code,percent,max_uses,uses,active FROM promo_codes ORDER BY code").fetchall()
    if not rows:
        await message.answer("Промокодов пока нет."); return
    await message.answer("\n".join(f"{code}: {pct}%, использовано {used}/{limit if limit else '∞'}, {'активен' if active else 'выключен'}" for code,pct,limit,used,active in rows))

@dp.message(Command("promo_off"))
async def admin_promo_off(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0): return
    parts = (message.text or "").split()
    if len(parts)!=2:
        await message.answer("Использование: /promo_off КОД"); return
    code=parts[1].upper()
    with db_connect() as con:
        cur=con.execute("UPDATE promo_codes SET active=0 WHERE code=?", (code,))
    await message.answer("Промокод выключен." if cur.rowcount else "Промокод не найден.")

@dp.message(Command("order_done"))
async def admin_order_done(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /order_done НОМЕР_ЗАКАЗА")
        return
    order_id = int(parts[1])
    with db_connect() as con:
        order = con.execute("SELECT user_id, total, status, loyalty_credited FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            await message.answer("Заказ не найден.")
            return
        user_id, total, status, credited = order
        if credited:
            await message.answer("Этот заказ уже учтён в накоплениях — повторного начисления не будет.")
            return
        con.execute("UPDATE orders SET status='Выполнен', loyalty_credited=1 WHERE id=?", (order_id,))
        con.execute("UPDATE users SET total_spent=total_spent+? WHERE user_id=?", (total, user_id))
    info = loyalty_info(user_id)
    await message.answer(f"✅ Заказ №{order_id} отмечен выполненным. В накопления клиента добавлено {total} ₽.\nНовый уровень: {info['level']}, скидка по уровню: {info['level_discount']}%.")
    review_keyboard = InlineKeyboardBuilder()
    review_keyboard.button(text="✍️ Оставить отзыв", callback_data=f"review:start:{order_id}")
    try:
        await message.bot.send_message(user_id, f"Спасибо за покупку! Заказ №{order_id} отмечен выполненным и добавлен в программу лояльности. Всего накоплено: {info['spent']} ₽. Уровень: {info['level']}.\n\nБудем рады вашему отзыву о покупке.", reply_markup=review_keyboard.as_markup())
    except Exception:
        pass

@dp.callback_query(F.data.startswith("review:start:"))
async def review_start(callback: CallbackQuery):
    if not callback.from_user:
        return
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return
    with db_connect() as con:
        order = con.execute("SELECT status FROM orders WHERE id=? AND user_id=?", (order_id, callback.from_user.id)).fetchone()
        existing = con.execute("SELECT 1 FROM reviews WHERE user_id=? AND order_id=?", (callback.from_user.id, order_id)).fetchone()
        if order and order[0] == "Выполнен" and not existing:
            con.execute("INSERT OR REPLACE INTO review_sessions(user_id, order_id) VALUES (?,?)", (callback.from_user.id, order_id))
        else:
            order = None
    if not order:
        await callback.answer("Отзыв уже отправлен или заказ ещё не выполнен.", show_alert=True)
        return
    await callback.message.answer(f"Напишите одним сообщением отзыв о заказе №{order_id}. Он появится после проверки.")
    await callback.answer()

@dp.message(lambda message: bool(message.from_user) and review_waiting(message.from_user.id))
async def review_receive(message: Message):
    user_id = message.from_user.id
    review_text = (message.text or "").strip()
    if not review_text or len(review_text) < 3:
        await message.answer("Напишите отзыв текстом, хотя бы несколько слов.")
        return
    if len(review_text) > 1500:
        await message.answer("Отзыв слишком длинный. Максимум 1500 символов.")
        return
    with db_connect() as con:
        row = con.execute("SELECT order_id FROM review_sessions WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return
        order_id = row[0]
        con.execute("INSERT OR IGNORE INTO reviews(user_id, order_id, review_text, status) VALUES (?,?,?,'pending')", (user_id, order_id, review_text))
        con.execute("DELETE FROM review_sessions WHERE user_id=?", (user_id,))
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✅ Одобрить", callback_data=f"review:approve:{user_id}:{order_id}")
    keyboard.button(text="❌ Отклонить", callback_data=f"review:reject:{user_id}:{order_id}")
    keyboard.adjust(2)
    try:
        await message.bot.send_message(int(ADMIN_CHAT_ID), f"📝 <b>Новый отзыв — заказ №{order_id}</b>\nКлиент: <code>{user_id}</code>\n\n{escape(review_text)}", parse_mode="HTML", reply_markup=keyboard.as_markup())
    except Exception:
        logging.exception("Не удалось отправить отзыв администратору")
    await message.answer("Спасибо! Отзыв отправлен на проверку.", reply_markup=MAIN_MENU)

def review_waiting(user_id):
    with db_connect() as con:
        return con.execute("SELECT 1 FROM review_sessions WHERE user_id=?", (user_id,)).fetchone() is not None

@dp.callback_query(F.data.startswith("review:approve:"))
async def review_approve(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    user_id, order_id = int(parts[2]), int(parts[3])
    with db_connect() as con:
        cur = con.execute("UPDATE reviews SET status='approved' WHERE user_id=? AND order_id=? AND status='pending'", (user_id, order_id))
    if cur.rowcount:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(f"Отзыв по заказу №{order_id} опубликован/одобрен.")
        try:
            await callback.bot.send_message(user_id, "Спасибо! Ваш отзыв одобрен. Благодарим, что поделились впечатлениями о чае.")
        except Exception:
            pass
    await callback.answer()

@dp.callback_query(F.data.startswith("review:reject:"))
async def review_reject(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id != int(ADMIN_CHAT_ID or 0):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    user_id, order_id = int(parts[2]), int(parts[3])
    with db_connect() as con:
        cur = con.execute("UPDATE reviews SET status='rejected' WHERE user_id=? AND order_id=? AND status='pending'", (user_id, order_id))
    if cur.rowcount:
        await callback.message.edit_reply_markup(reply_markup=None)
        try:
            await callback.bot.send_message(user_id, "Спасибо за отзыв. К сожалению, мы не сможем его опубликовать.")
        except Exception:
            pass
    await callback.answer()

@dp.message(Command("catalog"))
async def catalog_command(message: Message):
    # Команда /catalog должна открывать тот же список категорий,
    # что и кнопка «🍃 Выбрать чай».
    await message.answer("Выбери категорию:", reply_markup=category_keyboard())

# Мероприятия и запись участников.
EVENT_CREATE_STATES = {}

@dp.message(F.text == "🍵 Мероприятия")
async def events_list(message: Message):
    with db_connect() as con:
        rows = con.execute("""SELECT e.id,e.title,e.event_date,e.location,e.price,e.capacity,
            (SELECT COUNT(*) FROM event_bookings b WHERE b.event_id=e.id)
            FROM events e WHERE e.active=1 ORDER BY e.id DESC""").fetchall()
    if not rows:
        await message.answer("🍵 Пока нет запланированных мероприятий. Следи за новостями!")
        return
    builder = InlineKeyboardBuilder()
    lines = ["🍵 <b>Предстоящие мероприятия</b>"]
    for eid,title,date,location,price,capacity,count in rows:
        places = f"{count}/{capacity}" if capacity else str(count)
        lines.append(f"\n<b>{escape(title)}</b>\n📅 {escape(date)}\n📍 {escape(location)}\n💳 {escape(price)}\n👥 Записано: {places}")
        builder.button(text=f"Записаться · {title}"[:60], callback_data=f"event:book:{eid}")
    builder.adjust(1)
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=builder.as_markup())

@dp.callback_query(F.data.startswith("event:book:"))
async def event_book(callback: CallbackQuery):
    try:
        event_id = int(callback.data.rsplit(":",1)[1])
    except ValueError:
        await callback.answer("Некорректное мероприятие", show_alert=True); return
    with db_connect() as con:
        event = con.execute("SELECT title,capacity,active FROM events WHERE id=?", (event_id,)).fetchone()
        if not event or not event[2]:
            await callback.answer("Мероприятие больше недоступно", show_alert=True); return
        existing = con.execute("SELECT 1 FROM event_bookings WHERE event_id=? AND user_id=?", (event_id,callback.from_user.id)).fetchone()
        count = con.execute("SELECT COUNT(*) FROM event_bookings WHERE event_id=?", (event_id,)).fetchone()[0]
        if existing:
            await callback.answer("Ты уже записан на это мероприятие", show_alert=True); return
        if event[1] and count >= event[1]:
            await callback.answer("Свободных мест больше нет", show_alert=True); return
        con.execute("INSERT INTO event_bookings(event_id,user_id,username,first_name) VALUES (?,?,?,?)",
                    (event_id,callback.from_user.id,callback.from_user.username,callback.from_user.first_name))
        # Сохраняем участника также в общей базе клиентов, чтобы работали /client и /message.
        con.execute(
            "INSERT INTO users(user_id, username, first_name) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
            (callback.from_user.id, callback.from_user.username, callback.from_user.first_name),
        )
    await callback.message.answer(f"✅ Ты записан на мероприятие «{escape(event[0])}»! Подробности выше.")
    try:
        first_name = escape(callback.from_user.first_name or "Имя не указано")
        username = callback.from_user.username
        username_line = f"\nКонтакт: <a href=\"https://t.me/{escape(username)}\">@{escape(username)}</a>" if username else "\nКонтакт: username не указан"
        await callback.bot.send_message(
            int(ADMIN_CHAT_ID),
            f"🍵 Новая запись на мероприятие\n{escape(event[0])}\nИмя: {first_name}{username_line}\nID: <code>{callback.from_user.id}</code>",
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось уведомить администратора о записи")
    await callback.answer("Запись подтверждена")

@dp.message(Command("event_add"))
async def event_add_start(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0): return
    EVENT_CREATE_STATES[message.from_user.id] = {"step":"title"}
    await message.answer("Создание мероприятия.\n1/6. Название:")

@dp.message(lambda m: bool(m.from_user and m.from_user.id in EVENT_CREATE_STATES))
async def event_add_step(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0): return
    state=EVENT_CREATE_STATES[message.from_user.id]
    value=(message.text or "").strip()
    if value.lower() in {"отмена","/cancel","сброс"}:
        EVENT_CREATE_STATES.pop(message.from_user.id,None); await message.answer("Создание мероприятия отменено."); return
    if not value:
        await message.answer("Отправь ответ текстом или /cancel для отмены."); return
    prompts={"title":("date","2/6. Дата и время (например: 15 декабря, 18:00):"),
             "date":("location","3/6. Место проведения:"),
             "location":("price","4/6. Стоимость (например: 1500 ₽ или Бесплатно):"),
             "price":("capacity","5/6. Количество мест (0 — без ограничения):"),
             "capacity":("description","6/6. Краткое описание:")}
    step=state["step"]
    if step=="capacity":
        try: capacity=int(value)
        except ValueError: await message.answer("Укажи число мест, 0 — без ограничения."); return
        if capacity<0: await message.answer("Количество мест не может быть отрицательным."); return
        state[step]=capacity
    else: state[step]=value
    if step in prompts:
        next_step,prompt=prompts[step]; state["step"]=next_step; await message.answer(prompt); return
    with db_connect() as con:
        cur=con.execute("INSERT INTO events(title,event_date,location,price,capacity,description) VALUES (?,?,?,?,?,?)",
            (state["title"],state["date"],state["location"],state["price"],state["capacity"],state["description"]))
        event_id=cur.lastrowid
    EVENT_CREATE_STATES.pop(message.from_user.id,None)
    await message.answer(f"✅ Мероприятие создано (№{event_id}). Оно появится в разделе «🍵 Мероприятия».\nУчастники: /event_participants {event_id}")

@dp.message(Command("event_participants"))
async def event_participants(message: Message):
    if not message.from_user or message.from_user.id != int(ADMIN_CHAT_ID or 0): return
    parts=(message.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit(): await message.answer("Использование: /event_participants ID"); return
    with db_connect() as con:
        event=con.execute("SELECT title FROM events WHERE id=?",(int(parts[1]),)).fetchone()
        rows=con.execute("SELECT first_name,username,user_id,created_at FROM event_bookings WHERE event_id=? ORDER BY created_at",(int(parts[1]),)).fetchall()
    if not event: await message.answer("Мероприятие не найдено."); return
    if not rows: await message.answer(f"На «{escape(event[0])}» пока никто не записался."); return
    lines=[f"• {escape(name or 'Без имени')}"+(f" · @{escape(username)}" if username else "")+f" · ID {uid}" for name,username,uid,_ in rows]
    await message.answer(f"👥 <b>{escape(event[0])}</b>\nУчастников: {len(rows)}\n\n"+"\n".join(lines),parse_mode="HTML")

@dp.message()
async def fallback(message: Message):
    # Резервная маршрутизация: если фильтр оформления не сработал,
    # не теряем телефон/адрес покупателя в общем меню.
    if message.from_user and message.text and checkout_step(message.from_user.id) is not None and not is_menu_text(message):
        logging.warning("CHECKOUT_FALLBACK_ROUTE user_id=%s db=%s", message.from_user.id, DB_PATH)
        await checkout_text_step(message)
        return
    await message.answer("Выбери действие в меню ниже.", reply_markup=MAIN_MENU)

async def abandoned_cart_reminder_loop(bot: Bot):
    """Напоминает о незавершённой корзине через 3 часа; не отправляет повторно."""
    import time
    while True:
        await asyncio.sleep(900)
        cutoff = time.time() - 3 * 60 * 60
        with db_connect() as con:
            rows = con.execute("""SELECT r.user_id FROM cart_reminders r
                WHERE r.reminded=0 AND r.changed_at<=?
                AND EXISTS (SELECT 1 FROM cart c WHERE c.user_id=r.user_id)""", (cutoff,)).fetchall()
        for (user_id,) in rows:
            try:
                await bot.send_message(
                    user_id,
                    "🍃 В вашей корзине остался чай. Если захотите продолжить, откройте «🛒 Корзина». Цены и наличие проверим при оформлении.",
                    reply_markup=MAIN_MENU,
                )
                with db_connect() as con:
                    con.execute("UPDATE cart_reminders SET reminded=1 WHERE user_id=?", (user_id,))
            except Exception:
                logging.info("Не удалось отправить напоминание о корзине пользователю %s", user_id)

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    # Защита от случайного второго процесса внутри одного контейнера.
    # Для разных контейнеров/деплоев дополнительно нужна одна активная реплика.
    lock_path = "/tmp/lesha_tea_bot_polling.lock"
    lock_file = open(lock_path, "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.critical("POLLING_LOCKED: другой процесс бота уже работает в этом контейнере")
        raise SystemExit("Другой экземпляр бота уже запущен в этом контейнере")

    db_file = Path(DB_PATH)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    init_db()
    logging.info("DATABASE_READY path=%s exists=%s", db_file.resolve(), db_file.exists())
    if str(db_file).startswith("/data/") and not os.access(db_file.parent, os.W_OK):
        logging.critical("DATABASE_DIRECTORY_NOT_WRITABLE path=%s", db_file.parent)
        raise RuntimeError("Папка /data недоступна для записи. Проверьте Railway Volume.")
    bot = Bot(token=BOT_TOKEN)
    me = await bot.get_me()
    logging.info("BOT_START bot_id=%s username=@%s pid=%s db=%s", me.id, me.username, os.getpid(), db_file.resolve())
    asyncio.create_task(abandoned_cart_reminder_loop(bot))
    await dp.start_polling(bot, handle_signals=False)

if __name__ == "__main__":
    asyncio.run(main())
