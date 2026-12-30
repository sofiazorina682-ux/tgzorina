# Telegram Bot for Channel Auto-Accept + Mailing
# Requirements: pip install -r requirements.txt

import asyncio
import html
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from aiogram import Bot, Dispatcher, Router, types, F
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.types import (
    ChatJoinRequest, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, BufferedInputFile, MessageEntity,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
import aiohttp
from aiohttp import web
import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ==================== НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ====================
BOT_TOKEN = os.getenv("BOT_TOKEN")
# Необязательно: без ADMIN_ID владельцем станет первый, кто нажмёт /start
ADMIN_ID = int(os.getenv("ADMIN_ID") or "0")
# Необязательно: остальные каналы и группы добавляются прямо в боте
CHANNEL_ID = int(os.getenv("CHANNEL_ID") or "0")
# Часовой пояс для рассылок по времени, часы от UTC
UTC_OFFSET = int(os.getenv("UTC_OFFSET") or "7")
TZ = timezone(timedelta(hours=UTC_OFFSET))
# Публичный адрес сервиса нужен, чтобы считать переходы по ссылкам
PUBLIC_DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN")
PORT = int(os.getenv("PORT") or "8080")

if not BOT_TOKEN:
    raise ValueError("Не задан BOT_TOKEN")

HUMAN_BUTTON = "✅ Я не робот"
THANKS_TEXT = "Спасибо, вас добавят в канал в течение минуты."
TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

# ==================== БАЗА ДАННЫХ ====================
# На Railway база лежит на подключённом диске и не стирается при обновлениях
DB_PATH = os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "bot_data.db")

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        # Дополнительные админы (владелец хранится отдельно)
        await db.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, name TEXT)")
        # Дополнительные боты, добавленные через панель
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bots (
                bot_id INTEGER PRIMARY KEY,
                token TEXT NOT NULL,
                username TEXT
            )
        """)
        # Каналы и группы, где бот принимает заявки
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                bot_id INTEGER,
                chat_id INTEGER,
                title TEXT,
                PRIMARY KEY (bot_id, chat_id)
            )
        """)
        # Писать пользователю может только тот бот, который получил его заявку
        await db.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                bot_id INTEGER,
                user_id INTEGER,
                username TEXT,
                full_name TEXT,
                joined_at TEXT,
                can_message INTEGER DEFAULT 0,
                PRIMARY KEY (bot_id, user_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        # Готовые переводы, чтобы не запрашивать один и тот же текст дважды
        await db.execute("""
            CREATE TABLE IF NOT EXISTS translations (
                lang TEXT,
                source TEXT,
                translated TEXT,
                PRIMARY KEY (lang, source)
            )
        """)
        # Рассылки, запланированные на время
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mailings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id INTEGER,
                admin_id INTEGER,
                run_at REAL,
                content TEXT
            )
        """)
        # В базе, созданной раньше, колонки с языком ещё нет
        async with db.execute("PRAGMA table_info(subscribers)") as cursor:
            if "lang" not in [column[1] for column in await cursor.fetchall()]:
                await db.execute("ALTER TABLE subscribers ADD COLUMN lang TEXT")
        # Тексты кнопки, уже отправленные людям: старая кнопка должна отвечать и после изменения
        await db.execute(
            "CREATE TABLE IF NOT EXISTS sent_buttons (bot_id INTEGER, text TEXT, PRIMARY KEY (bot_id, text))"
        )
        # Заявки, нажатия кнопки и переходы по ссылке для статистики
        await db.execute("CREATE TABLE IF NOT EXISTS events (bot_id INTEGER, user_id INTEGER, kind TEXT, at REAL)")
        await db.execute("CREATE INDEX IF NOT EXISTS events_user ON events (bot_id, user_id, kind)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS links (
                token TEXT PRIMARY KEY,
                bot_id INTEGER,
                user_id INTEGER,
                url TEXT,
                UNIQUE (bot_id, user_id, url)
            )
        """)
        # Отложенные сообщения после входа
        await db.execute("""
            CREATE TABLE IF NOT EXISTS followups (
                bot_id INTEGER,
                user_id INTEGER,
                run_at REAL,
                PRIMARY KEY (bot_id, user_id)
            )
        """)
        await db.execute("CREATE TABLE IF NOT EXISTS blacklist (user_id INTEGER PRIMARY KEY, name TEXT)")
        async with db.execute("SELECT 1 FROM settings WHERE key = 'events_since'") as cursor:
            first_run = await cursor.fetchone() is None
        if first_run:
            # Старые заявки переносим в статистику; нажатия до этого момента не записывались
            async with db.execute("SELECT bot_id, user_id, joined_at FROM subscribers") as cursor:
                old = await cursor.fetchall()
            await db.executemany(
                "INSERT INTO events VALUES (?, ?, 'request', ?)",
                [(b, u, datetime.fromisoformat(at).timestamp()) for b, u, at in old if at]
            )
            await db.execute(
                "INSERT INTO settings VALUES ('events_since', ?)", (str(datetime.now().timestamp()),)
            )
        defaults = [
            ("auto_accept", "1"),
            ("auto_accept_delay", "5"),
            ("welcome_enabled", "1"),
            ("welcome_delay", "0"),
            ("welcome_text", "Привет! Добро пожаловать в канал ❤️"),
            ("button_text", HUMAN_BUTTON),
            ("thanks_text", THANKS_TEXT),
            ("followup_enabled", "0"),
            ("followup_delay", "90"),
            ("followup_text", "Ну как тебе канал?"),
            ("notify_enabled", "1"),
            ("mailing_enabled", "1"),
        ]
        for key, value in defaults:
            await db.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value)
            )
        await db.commit()

async def get_setting(key: str, bot_id: int = None) -> str:
    """С bot_id — настройка этого бота; пока её не меняли, берётся общее значение."""
    keys = [key] if bot_id is None else [f"{bot_id}:{key}", key]
    async with aiosqlite.connect(DB_PATH) as db:
        for name in keys:
            async with db.execute("SELECT value FROM settings WHERE key = ?", (name,)) as cursor:
                row = await cursor.fetchone()
            if row:
                return row[0]
    return ""

async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value)
        )
        await db.commit()

async def db_execute(query: str, params: tuple = ()):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(query, params)
        await db.commit()

async def db_fetch(query: str, params: tuple = ()):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(query, params) as cursor:
            return await cursor.fetchall()

async def add_user(bot_id: int, user_id: int, username: str, full_name: str, lang: str = None):
    await db_execute(
        """INSERT INTO subscribers (bot_id, user_id, username, full_name, joined_at, can_message, lang)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (bot_id, user_id) DO UPDATE SET
               username = excluded.username,
               full_name = excluded.full_name,
               can_message = MAX(can_message, excluded.can_message),
               lang = COALESCE(excluded.lang, lang)""",
        (bot_id, user_id, username or "", full_name or "", datetime.now().isoformat(), 0, lang)
    )

async def add_chat(bot_id: int, chat_id: int, title: str):
    await db_execute(
        "INSERT OR REPLACE INTO chats (bot_id, chat_id, title) VALUES (?, ?, ?)",
        (bot_id, chat_id, title or str(chat_id))
    )

async def remove_chat(bot_id: int, chat_id: int):
    await db_execute("DELETE FROM chats WHERE bot_id = ? AND chat_id = ?", (bot_id, chat_id))

async def get_stats():
    rows = await db_fetch(
        "SELECT COUNT(DISTINCT user_id), COUNT(DISTINCT CASE WHEN can_message = 1 THEN user_id END) FROM subscribers"
    )
    return rows[0]

# ==================== ПЕРЕВОД ====================
def google_lang(code: str):
    """Язык из Telegram (ru, pt-br, zh-hant) в код Google Переводчика."""
    if not code:
        return None
    code = code.lower()
    if code.startswith("zh"):
        return "zh-TW" if code.endswith(("hant", "tw", "hk")) else "zh-CN"
    base = code.split("-")[0]
    return "no" if base == "nb" else base

async def translate(text: str, language_code: str) -> str:
    """Переводит на язык пользователя. Если не вышло, возвращает исходный текст."""
    lang = google_lang(language_code)
    if not lang or not text:
        return text
    # Русский текст русскоязычному не переводим: переводчик путает короткие фразы с другими языками
    if lang == "ru" and re.search("[а-яё]", text, re.IGNORECASE) and not re.search("[іїєґў]", text, re.IGNORECASE):
        return text
    rows = await db_fetch("SELECT translated FROM translations WHERE lang = ? AND source = ?", (lang, text))
    if rows:
        return rows[0][0]
    try:
        # Короткий таймаут: приветствие нельзя задерживать
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            params = {"client": "gtx", "sl": "auto", "tl": lang, "dt": "t"}
            async with session.post(TRANSLATE_URL, params=params, data={"q": text}) as response:
                response.raise_for_status()
                data = await response.json(content_type=None)
        # Если текст уже на языке пользователя, оставляем его как есть
        result = text if data[2] == lang else "".join(part[0] for part in data[0] if part[0])
    except Exception as e:
        logging.warning(f"Не удалось перевести на {lang}: {type(e).__name__}")
        return text
    await db_execute("INSERT OR REPLACE INTO translations VALUES (?, ?, ?)", (lang, text, result))
    return result

async def human_button(bot_id: int, language_code: str) -> str:
    """Кнопка на языке подписчика. Галочку в начале не переводим, чтобы она не потерялась."""
    text = await get_setting("button_text", bot_id)
    mark = "✅ " if text.startswith("✅ ") else ""
    button = mark + await translate(text.removeprefix(mark), language_code)
    await db_execute("INSERT OR IGNORE INTO sent_buttons VALUES (?, ?)", (bot_id, button))
    return button

async def is_human_button(message: types.Message, bot: Bot) -> bool:
    text = message.text or ""
    if not text:
        return False
    if text == HUMAN_BUTTON or await db_fetch(
        "SELECT 1 FROM sent_buttons WHERE bot_id = ? AND text = ?", (bot.id, text)
    ):
        return True
    # Кнопки, отправленные до появления таблицы sent_buttons
    return text.startswith("✅ ") and bool(await db_fetch(
        "SELECT 1 FROM translations WHERE source = ? AND translated = ?",
        (HUMAN_BUTTON.removeprefix("✅ "), text.removeprefix("✅ "))
    ))

async def thanks_text(bot_id: int, language_code: str) -> str:
    return await translate(await get_setting("thanks_text", bot_id), language_code)

# ==================== СОБЫТИЯ, ССЫЛКИ, ЧЁРНЫЙ СПИСОК ====================
URL_RE = re.compile(r"""https?://[^\s<>"]+[^\s<>".,;:!?)\]}»']""")

async def add_event(bot_id: int, user_id: int, kind: str):
    await db_execute("INSERT INTO events VALUES (?, ?, ?, ?)", (bot_id, user_id, kind, datetime.now().timestamp()))

async def is_blocked(user_id: int) -> bool:
    return bool(await db_fetch("SELECT 1 FROM blacklist WHERE user_id = ?", (user_id,)))

async def track_links(text: str, bot_id: int, user_id: int) -> str:
    """Заменяет ссылки на личные ссылки через наш адрес, чтобы посчитать переход."""
    if not PUBLIC_DOMAIN:
        return text
    tracked = {}
    for url in set(URL_RE.findall(text)):
        await db_execute(
            "INSERT OR IGNORE INTO links VALUES (?, ?, ?, ?)", (secrets.token_urlsafe(8), bot_id, user_id, url)
        )
        token = (await db_fetch(
            "SELECT token FROM links WHERE bot_id = ? AND user_id = ? AND url = ?", (bot_id, user_id, url)
        ))[0][0]
        tracked[url] = f"https://{PUBLIC_DOMAIN}/l/{token}"
    return URL_RE.sub(lambda m: tracked[m.group()], text)

async def open_link(request: web.Request):
    rows = await db_fetch("SELECT bot_id, user_id, url FROM links WHERE token = ?", (request.match_info["token"],))
    if not rows:
        raise web.HTTPNotFound()
    bot_id, user_id, url = rows[0]
    # Telegram сам открывает ссылки ради превью — это не переход
    if request.method == "GET" and "TelegramBot" not in request.headers.get("User-Agent", ""):
        await add_event(bot_id, user_id, "click")
    raise web.HTTPFound(url)

async def start_web():
    app = web.Application()
    app.router.add_get("/l/{token}", open_link)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    return runner

# ==================== FSM ====================
class SettingsStates(StatesGroup):
    waiting_welcome_text = State()
    waiting_welcome_delay = State()
    waiting_button_text = State()
    waiting_thanks_text = State()
    waiting_followup_delay = State()
    waiting_followup_text = State()
    waiting_block = State()
    waiting_delay = State()
    waiting_mailing_text = State()
    waiting_mailing_time = State()
    waiting_bot_token = State()
    waiting_chat = State()

# ==================== БОТЫ ====================
def make_bot(token: str) -> Bot:
    return Bot(token=token)

bot = make_bot(BOT_TOKEN)  # главный бот с панелью управления
dp = Dispatcher(storage=MemoryStorage())
panel = Router()
panel.message.filter(F.chat.type == "private", lambda m: is_admin(m.from_user.id))
panel.callback_query.filter(lambda c: is_admin(c.from_user.id))
strangers = Router()
scheduler = AsyncIOScheduler()

UPDATES = ["message", "callback_query", "chat_join_request", "my_chat_member"]
CHAT_UPDATES = ["message", "chat_join_request", "my_chat_member"]
running = {}  # bot_id -> (Bot, Dispatcher, task)

extra_admins = set()

def is_admin(user_id: int) -> bool:
    return user_id != 0 and (user_id == ADMIN_ID or user_id in extra_admins)

async def load_admin():
    global ADMIN_ID
    if not ADMIN_ID:
        ADMIN_ID = int(await get_setting("admin_id") or "0")
    extra_admins.clear()
    extra_admins.update(row[0] for row in await db_fetch("SELECT user_id FROM admins"))

async def claim_admin(user_id: int) -> bool:
    """Закрепляет владельца за первым, кто написал /start главному боту."""
    global ADMIN_ID
    if ADMIN_ID:
        return False
    await db_execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('admin_id', ?)", (str(user_id),))
    await load_admin()
    return is_admin(user_id)

def get_bot(bot_id: int):
    if bot_id == bot.id:
        return bot
    return running[bot_id][0] if bot_id in running else None

async def handle_join_request(request: ChatJoinRequest, bot: Bot):
    chat_id = request.chat.id
    if not await db_fetch("SELECT 1 FROM chats WHERE bot_id = ? AND chat_id = ?", (bot.id, chat_id)):
        return

    user = request.from_user
    user_id = user.id
    user_chat_id = request.user_chat_id

    if await is_blocked(user_id):
        try:
            await bot.decline_chat_join_request(chat_id, user_id)
        except Exception as e:
            logging.error(f"Не удалось отклонить заявку {user_id}: {e}")
        return

    await add_user(bot.id, user_id, user.username, user.full_name, user.language_code)
    await add_event(bot.id, user_id, "request")
    logging.info(f"Заявка {user_id}: язык Telegram {user.language_code or 'не передан'}")

    # Приветствие
    waited = 0
    if await get_setting("welcome_enabled", bot.id) == "1":
        waited = int(await get_setting("welcome_delay", bot.id))
        await asyncio.sleep(waited)
        welcome_text = await get_setting("welcome_text", bot.id)
        try:
            # Пока человек сам не напишет боту, Telegram не даст слать ему рассылки
            welcome_text = await translate(welcome_text, user.language_code)
            button = await human_button(bot.id, user.language_code)
            await bot.send_message(user_chat_id, welcome_text, reply_markup=ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text=button)]],
                resize_keyboard=True,
                one_time_keyboard=True,
            ))
        except Exception as e:
            logging.warning(f"Не удалось отправить приветствие {user_id}: {e}")

    # Автоприём
    if await get_setting("auto_accept", bot.id) == "1":
        delay = int(await get_setting("auto_accept_delay", bot.id) or "5")
        # Приветствие уходит только до принятия, поэтому раньше него не принимаем
        await asyncio.sleep(max(delay - waited, 0))
        try:
            await bot.approve_chat_join_request(chat_id, user_id)
            logging.info(f"Принята заявка: {user_id} в {chat_id}")
            await plan_followup(bot.id, user_id)
        except Exception as e:
            logging.error(f"Ошибка принятия {user_id}: {e}")
    else:
        # Заявки принимают вручную: отсчитываем от заявки
        await plan_followup(bot.id, user_id)

async def plan_followup(bot_id: int, user_id: int):
    if await get_setting("followup_enabled", bot_id) == "1":
        delay = int(await get_setting("followup_delay", bot_id))
        await db_execute(
            "INSERT OR REPLACE INTO followups VALUES (?, ?, ?)",
            (bot_id, user_id, datetime.now().timestamp() + delay * 60)
        )

async def handle_my_chat_member(event: types.ChatMemberUpdated, bot: Bot):
    """Бота назначили админом или убрали из чата."""
    if event.chat.type == "private":
        return
    status = event.new_chat_member.status
    if status == "administrator" and is_admin(event.from_user.id):
        await add_chat(bot.id, event.chat.id, event.chat.title)
    elif status in ("left", "kicked", "member"):
        await remove_chat(bot.id, event.chat.id)

background = set()

def run_in_background(coroutine):
    task = asyncio.create_task(coroutine)
    background.add(task)
    task.add_done_callback(background.discard)

async def notify_admins(text: str):
    for admin_id in {ADMIN_ID, *extra_admins} - {0}:
        try:
            await bot.send_message(admin_id, text)
        except Exception as e:
            logging.warning(f"Уведомление {admin_id} не доставлено: {type(e).__name__}")

async def remember_writer(handler, message: types.Message, data: dict):
    """Человек написал боту в личку — значит, этот бот может слать ему рассылки."""
    if message.chat.type == "private":
        user, source = message.from_user, data["bot"]
        admin = is_admin(user.id)
        if not admin and await is_blocked(user.id):
            return
        await db_execute(
            "UPDATE subscribers SET can_message = 1, lang = COALESCE(?, lang) WHERE bot_id = ? AND user_id = ?",
            (user.language_code, source.id, user.id)
        )
        if not admin and await get_setting("notify_enabled", source.id) == "1":
            if await is_human_button(message, source):
                action = "нажал кнопку"
            else:
                action = "написал: " + (message.text or message.caption or "вложение")[:500]
            username = f" @{user.username}" if user.username else ""
            name = (await bot_names()).get(source.id, "")
            run_in_background(notify_admins(f"{name}\n{user.full_name}{username} (ID {user.id}) {action}"))
    return await handler(message, data)

async def send_thanks(message: types.Message):
    """Ответ после кнопки: считаем нажатие и подменяем ссылки на отслеживаемые."""
    user, bot_id = message.from_user, message.bot.id
    if await db_fetch("SELECT 1 FROM subscribers WHERE bot_id = ? AND user_id = ?", (bot_id, user.id)):
        await add_event(bot_id, user.id, "press")
    text = await thanks_text(bot_id, user.language_code)
    await message.answer(await track_links(text, bot_id, user.id), reply_markup=ReplyKeyboardRemove())

async def handle_human_button(message: types.Message):
    await send_thanks(message)

def register_chat_handlers(dispatcher: Dispatcher):
    dispatcher.message.outer_middleware(remember_writer)
    dispatcher.message.register(
        # StateFilter: пока админ вводит новый текст, это не нажатие кнопки
        handle_human_button, StateFilter(None), F.chat.type == "private", is_human_button
    )
    dispatcher.chat_join_request.register(handle_join_request)
    dispatcher.my_chat_member.register(handle_my_chat_member)

async def start_bot(token: str):
    """Проверяет токен и запускает дополнительного бота."""
    child = make_bot(token)
    try:
        me = await child.get_me()
        await child.delete_webhook()
    except Exception:
        await child.session.close()
        raise
    child_dp = Dispatcher()
    register_chat_handlers(child_dp)
    task = asyncio.create_task(
        child_dp.start_polling(child, allowed_updates=CHAT_UPDATES, handle_signals=False)
    )
    running[me.id] = (child, child_dp, task)
    return me

async def stop_bot(bot_id: int):
    if bot_id not in running:
        return
    _, child_dp, task = running.pop(bot_id)
    try:
        await child_dp.stop_polling()
    except RuntimeError:
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)

def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 Боты: чаты, настройки, рассылка", callback_data="bots")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="stats")],
        [InlineKeyboardButton(text="🚫 Чёрный список", callback_data="blacklist")],
        [InlineKeyboardButton(text="👥 Админы", callback_data="admins")],
    ])

@panel.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Панель управления", reply_markup=main_menu())

@strangers.message(Command("start"), F.chat.type == "private")
async def cmd_start_stranger(message: types.Message, command: CommandObject):
    user = message.from_user
    code = await get_setting("invite_code")
    if command.args and code and secrets.compare_digest(command.args.encode(), code.encode()):
        await set_setting("invite_code", "")  # ссылка одноразовая
        await db_execute("INSERT OR REPLACE INTO admins (user_id, name) VALUES (?, ?)", (user.id, user.full_name))
        await load_admin()
        await message.answer("Теперь вы админ бота.\n\nПанель управления", reply_markup=main_menu())
        return
    if await claim_admin(message.from_user.id):
        await message.answer("Теперь вы владелец бота.\n\nПанель управления", reply_markup=main_menu())
        return
    if await db_fetch("SELECT 1 FROM subscribers WHERE bot_id = ? AND user_id = ?", (message.bot.id, user.id)):
        await send_thanks(message)
        return
    await message.answer(await translate("Этот бот только для админа.", user.language_code))

# ==================== АДМИНЫ ====================
async def admins_view():
    rows = [
        [InlineKeyboardButton(text=f"❌ {name}", callback_data=f"del_admin:{user_id}")]
        for user_id, name in await db_fetch("SELECT user_id, name FROM admins")
    ]
    text = "Админы управляют ботом наравне с вами." + (" Нажми на имя, чтобы убрать." if rows else "")
    rows.append([InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="invite_admin")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)

@panel.callback_query(F.data == "admins")
async def show_admins(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await admins_view()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@panel.callback_query(F.data == "invite_admin")
async def invite_admin(callback: types.CallbackQuery):
    code = secrets.token_urlsafe(16)
    await set_setting("invite_code", code)
    await callback.message.answer(
        "Открой эту ссылку со второго аккаунта и нажми «Старт». Она сработает один раз:\n"
        f"https://t.me/{(await bot.me()).username}?start={code}"
    )
    await callback.answer()

@panel.callback_query(F.data.startswith("del_admin:"))
async def del_admin(callback: types.CallbackQuery):
    await db_execute("DELETE FROM admins WHERE user_id = ?", (int(callback.data.split(":")[1]),))
    await set_setting("invite_code", "")
    await load_admin()
    await callback.answer("Убрано")
    if is_admin(callback.from_user.id):
        text, kb = await admins_view()
        await callback.message.edit_text(text, reply_markup=kb)

# ==================== БОТЫ И ЧАТЫ ====================
async def bot_names() -> dict:
    names = {bot.id: f"@{(await bot.me()).username} (главный)"}
    for bot_id, username in await db_fetch("SELECT bot_id, username FROM bots"):
        names[bot_id] = f"@{username}" + ("" if bot_id in running else " ⚠️ не работает")
    return names

async def bots_view():
    rows = [
        [InlineKeyboardButton(text=name, callback_data=f"bot:{bot_id}")]
        for bot_id, name in (await bot_names()).items()
    ]
    rows.append([InlineKeyboardButton(text="➕ Добавить бота", callback_data="add_bot")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    return "Выбери бота. У каждого свои каналы, настройки и рассылка:", InlineKeyboardMarkup(inline_keyboard=rows)

async def bot_view(bot_id: int):
    chats = await db_fetch("SELECT chat_id, title FROM chats WHERE bot_id = ? ORDER BY title", (bot_id,))
    name = (await bot_names()).get(bot_id, "Бот удалён")
    text = f"{name}\n\n" + (
        "Каналы и группы (нажми, чтобы убрать):" if chats else "Каналов и групп пока нет."
    )
    rows = [
        [InlineKeyboardButton(text=f"❌ {title}", callback_data=f"del_chat:{bot_id}:{chat_id}")]
        for chat_id, title in chats
    ]
    rows.append([InlineKeyboardButton(text="➕ Добавить канал или группу", callback_data=f"add_chat:{bot_id}")])
    rows.append([InlineKeyboardButton(text="⚙️ Настройки", callback_data=f"settings:{bot_id}")])
    rows.append([InlineKeyboardButton(text="📨 Рассылка", callback_data=f"mailing:{bot_id}")])
    rows.append([InlineKeyboardButton(text="📊 Статистика", callback_data=f"stats:{bot_id}")])
    rows.append([InlineKeyboardButton(text="⬇️ Скачать ID", callback_data=f"export_ids:{bot_id}")])
    if bot_id != bot.id:
        rows.append([InlineKeyboardButton(text="🗑 Удалить бота", callback_data=f"del_bot:{bot_id}")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="bots")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)

@panel.callback_query(F.data == "bots")
async def show_bots(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await bots_view()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@panel.callback_query(F.data.startswith("bot:"))
async def show_bot(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await bot_view(int(callback.data.split(":")[1]))
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@panel.callback_query(F.data == "add_bot")
async def add_bot_start(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.answer("Отправь токен бота из @BotFather. Сообщение с токеном я сразу удалю.")
    await state.set_state(SettingsStates.waiting_bot_token)
    await callback.answer()

@panel.message(SettingsStates.waiting_bot_token)
async def add_bot_finish(message: types.Message, state: FSMContext):
    token = (message.text or "").strip()
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    bot_id = token.split(":")[0]
    if bot_id.isdigit() and (int(bot_id) == bot.id or int(bot_id) in running):
        await message.answer("Этот бот уже добавлен")
        return
    try:
        me = await start_bot(token)
    except Exception as e:
        logging.warning(f"Не удалось добавить бота: {type(e).__name__}")
        await message.answer("Не получилось: проверь токен и попробуй ещё раз")
        return
    await db_execute(
        "INSERT OR REPLACE INTO bots (bot_id, token, username) VALUES (?, ?, ?)",
        (me.id, token, me.username)
    )
    text, kb = await bot_view(me.id)
    await message.answer(f"Бот добавлен: {text}", reply_markup=kb)

@panel.callback_query(F.data.startswith("del_bot:"))
async def del_bot(callback: types.CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    await stop_bot(bot_id)
    for table in ("bots", "chats", "subscribers", "mailings", "events", "links", "followups"):
        await db_execute(f"DELETE FROM {table} WHERE bot_id = ?", (bot_id,))
    await db_execute("DELETE FROM settings WHERE key LIKE ?", (f"{bot_id}:%",))
    await callback.answer("Бот удалён")
    text, kb = await bots_view()
    await callback.message.edit_text(text, reply_markup=kb)

@panel.callback_query(F.data.startswith("add_chat:"))
async def add_chat_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsStates.waiting_chat)
    await state.update_data(bot_id=int(callback.data.split(":")[1]))
    await callback.message.answer(
        "Сначала сделай этого бота админом с правом добавлять участников.\n"
        "Потом перешли сюда пост из канала или отправь @username либо ID (начинается с -100)."
    )
    await callback.answer()

@panel.message(SettingsStates.waiting_chat)
async def add_chat_finish(message: types.Message, state: FSMContext):
    bot_id = (await state.get_data())["bot_id"]
    target = get_bot(bot_id)
    if target is None:
        await state.clear()
        await message.answer("Этот бот сейчас не работает")
        return
    origin = getattr(message.forward_origin, "chat", None)
    ref = origin.id if origin else (message.text or "").strip().replace("https://t.me/", "@")
    try:
        chat = await target.get_chat(ref)
        member = await target.get_chat_member(chat.id, target.id)
    except Exception:
        await message.answer("Бот не видит этот чат. Добавь его туда админом и отправь ещё раз, или нажми /start для отмены")
        return
    if chat.type == "private" or member.status != "administrator" or not member.can_invite_users:
        await message.answer("Боту нужны права админа с разрешением добавлять участников. Исправь и отправь ещё раз")
        return
    await add_chat(bot_id, chat.id, chat.title)
    await state.clear()
    text, kb = await bot_view(bot_id)
    await message.answer(f"Добавлено: {chat.title}\n\n{text}", reply_markup=kb)

@panel.callback_query(F.data.startswith("del_chat:"))
async def del_chat(callback: types.CallbackQuery):
    _, bot_id, chat_id = callback.data.split(":")
    await remove_chat(int(bot_id), int(chat_id))
    await callback.answer("Убрано")
    text, kb = await bot_view(int(bot_id))
    await callback.message.edit_text(text, reply_markup=kb)

# ==================== НАСТРОЙКИ, СТАТИСТИКА, РАССЫЛКА ====================
def callback_bot_id(callback: types.CallbackQuery) -> int:
    return int(callback.data.split(":")[1])

def short(text: str) -> str:
    return html.escape(text[:80]) + ("..." if len(text) > 80 else "")

async def settings_view(bot_id: int):
    auto = await get_setting("auto_accept", bot_id)
    delay = await get_setting("auto_accept_delay", bot_id)
    welcome = await get_setting("welcome_enabled", bot_id)
    welcome_text = await get_setting("welcome_text", bot_id)
    name = (await bot_names()).get(bot_id, "Бот удалён")

    text = (
        f"<b>Настройки {html.escape(name)}</b>\n\n"
        f"Автоприём: {'✅' if auto == '1' else '❌'}\n"
        f"Задержка: {delay} сек\n"
        f"Приветствие: {'✅' if welcome == '1' else '❌'}\n"
        f"Задержка приветствия: {await get_setting('welcome_delay', bot_id)} сек\n"
        f"Текст: <i>{short(welcome_text)}</i>\n"
        f"Кнопка: <i>{short(await get_setting('button_text', bot_id))}</i>\n"
        f"После кнопки: <i>{short(await get_setting('thanks_text', bot_id))}</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Автоприём", callback_data=f"toggle_auto:{bot_id}")],
        [InlineKeyboardButton(text="⏱ Задержка приёма", callback_data=f"set_delay:{bot_id}")],
        [InlineKeyboardButton(text="💬 Приветствие", callback_data=f"toggle_welcome:{bot_id}")],
        [InlineKeyboardButton(text="✏️ Текст приветствия", callback_data=f"set_welcome:{bot_id}")],
        [InlineKeyboardButton(text="⏳ Задержка приветствия", callback_data=f"welcome_delay:{bot_id}")],
        [InlineKeyboardButton(text="🔘 Текст кнопки", callback_data=f"set_button:{bot_id}")],
        [InlineKeyboardButton(text="💌 Ответ после кнопки", callback_data=f"set_thanks:{bot_id}")],
        [InlineKeyboardButton(text="⏰ Отложенное сообщение", callback_data=f"followup:{bot_id}")],
        [InlineKeyboardButton(
            text=f"🔔 Уведомления: {'✅' if await get_setting('notify_enabled', bot_id) == '1' else '❌'}",
            callback_data=f"toggle_notify:{bot_id}"
        )],
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"bot:{bot_id}")],
    ])
    return text, kb

@panel.callback_query(F.data.startswith("settings:"))
async def show_settings(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await settings_view(callback_bot_id(callback))
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

async def toggle_setting(callback: types.CallbackQuery, key: str):
    bot_id = callback_bot_id(callback)
    current = await get_setting(key, bot_id)
    await set_setting(f"{bot_id}:{key}", "0" if current == "1" else "1")
    text, kb = await settings_view(bot_id)
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer("Готово")

@panel.callback_query(F.data.startswith("toggle_auto:"))
async def toggle_auto(callback: types.CallbackQuery):
    await toggle_setting(callback, "auto_accept")

@panel.callback_query(F.data.startswith("toggle_notify:"))
async def toggle_notify(callback: types.CallbackQuery):
    await toggle_setting(callback, "notify_enabled")

@panel.callback_query(F.data.startswith("toggle_welcome:"))
async def toggle_welcome(callback: types.CallbackQuery):
    await toggle_setting(callback, "welcome_enabled")

async def ask_for_bot(callback: types.CallbackQuery, state: FSMContext, new_state: State, question: str):
    bot_id = callback_bot_id(callback)
    await state.set_state(new_state)
    await state.update_data(bot_id=bot_id)
    name = (await bot_names()).get(bot_id, "Бот удалён")
    await callback.message.answer(f"{name}\n{question}")
    await callback.answer()

@panel.callback_query(F.data.startswith("set_delay:"))
async def set_delay_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(callback, state, SettingsStates.waiting_delay, "Введи задержку в секундах:")

@panel.message(SettingsStates.waiting_delay)
async def set_delay_finish(message: types.Message, state: FSMContext):
    bot_id = (await state.get_data())["bot_id"]
    if message.text and message.text.isdecimal():
        await set_setting(f"{bot_id}:auto_accept_delay", message.text)
        await message.answer(f"Задержка: {message.text} сек")
    else:
        await message.answer("Нужно число")
    await state.clear()

@panel.callback_query(F.data.startswith("welcome_delay:"))
async def welcome_delay_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(
        callback, state, SettingsStates.waiting_welcome_delay,
        "Через сколько секунд после заявки отправить приветствие? От 0 (сразу) до 290.\n"
        "Дольше Telegram писать не разрешает. Заявка не примется раньше приветствия."
    )

@panel.message(SettingsStates.waiting_welcome_delay)
async def welcome_delay_finish(message: types.Message, state: FSMContext):
    text = (message.text or "").strip()
    if text == "/start":
        await cmd_start(message, state)
    elif text.isdecimal() and int(text) <= 290:
        bot_id = (await state.get_data())["bot_id"]
        await set_setting(f"{bot_id}:welcome_delay", str(int(text)))
        await state.clear()
        await message.answer(f"Приветствие будет через {int(text)} сек после заявки")
    else:
        await message.answer("Нужно число секунд от 0 до 290, или /start для отмены")

@panel.callback_query(F.data.startswith("set_welcome:"))
async def set_welcome_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(callback, state, SettingsStates.waiting_welcome_text, "Отправь новый текст приветствия:")

@panel.message(SettingsStates.waiting_welcome_text)
async def set_welcome_finish(message: types.Message, state: FSMContext):
    bot_id = (await state.get_data())["bot_id"]
    await set_setting(f"{bot_id}:welcome_text", message.text or "")
    await message.answer("Текст обновлён")
    await state.clear()

async def save_text(message: types.Message, state: FSMContext, key: str, limit: int):
    text = (message.text or "").strip()
    if not text or text.startswith("/") or len(text) > limit:
        if text == "/start":
            await cmd_start(message, state)
        else:
            await message.answer(f"Нужен обычный текст до {limit} символов, или /start для отмены")
        return
    bot_id = (await state.get_data())["bot_id"]
    hidden = [e.url for e in message.entities or [] if e.type == "text_link"]
    if hidden and key != "button_text":
        text = "\n".join([text, *hidden])
    await set_setting(f"{bot_id}:{key}", text)
    await state.clear()
    await message.answer("Текст обновлён")

@panel.callback_query(F.data.startswith("set_button:"))
async def set_button_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(callback, state, SettingsStates.waiting_button_text, "Отправь новый текст кнопки:")

@panel.message(SettingsStates.waiting_button_text)
async def set_button_finish(message: types.Message, state: FSMContext):
    await save_text(message, state, "button_text", 64)

@panel.callback_query(F.data.startswith("set_thanks:"))
async def set_thanks_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(callback, state, SettingsStates.waiting_thanks_text, "Отправь текст, который придёт после кнопки:")

@panel.message(SettingsStates.waiting_thanks_text)
async def set_thanks_finish(message: types.Message, state: FSMContext):
    await save_text(message, state, "thanks_text", 2000)

async def stats_text(bot_id: int = None) -> str:
    since = float(await get_setting("events_since") or 0)
    midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    now = datetime.now().timestamp()
    where, params = ("AND r.bot_id = ?", (bot_id,)) if bot_id else ("", ())
    lines = []
    for title, start in (
        ("Сегодня", midnight), ("За 7 дней", now - 7 * 86400), ("За 30 дней", now - 30 * 86400), ("За всё время", 0)
    ):
        did = "EXISTS (SELECT 1 FROM events e WHERE e.bot_id = r.bot_id AND e.user_id = r.user_id AND e.kind = '{}')"
        total, tracked, pressed, clicked = (await db_fetch(
            f"""SELECT COUNT(*), COALESCE(SUM(tracked), 0),
                       COALESCE(SUM(tracked AND pressed), 0), COALESCE(SUM(tracked AND clicked), 0)
                FROM (SELECT MAX(r.at) >= ? AS tracked,
                             {did.format('press')} AS pressed, {did.format('click')} AS clicked
                      FROM events r WHERE r.kind = 'request' AND r.at >= ? {where}
                      GROUP BY r.bot_id, r.user_id)""",
            (since, start, *params)
        ))[0]
        conversion = f"{pressed * 100 / tracked:.0f}%" if tracked else "—"
        clicks = clicked if PUBLIC_DOMAIN else "не считаются"
        lines.append(
            f"<b>{title}</b>\nЗаявок: {total}\nНажали кнопку: {pressed} (конверсия {conversion})\n"
            f"Перешли по ссылке: {clicks}"
        )
    note = f"Нажатия и конверсия считаются с {datetime.fromtimestamp(since, TZ):%d.%m.%Y %H:%M}."
    return "\n\n".join(lines + [note])

@panel.callback_query(F.data == "stats")
async def show_stats(callback: types.CallbackQuery):
    total, messageable = await get_stats()
    text = f"<b>Статистика по всем ботам</b>\n\nЛюдей всего: {total}\nМожно писать: {messageable}\n"
    counts = dict(await db_fetch("SELECT bot_id, COUNT(*) FROM subscribers GROUP BY bot_id"))
    for bot_id, name in (await bot_names()).items():
        text += f"\n{html.escape(name)}: {counts.get(bot_id, 0)}"
    text += "\n\n" + await stats_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@panel.callback_query(F.data.startswith("stats:"))
async def show_bot_stats(callback: types.CallbackQuery):
    bot_id = callback_bot_id(callback)
    name = (await bot_names()).get(bot_id, "Бот удалён")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data=f"bot:{bot_id}")]])
    text = f"{html.escape(name)}\n\n{await stats_text(bot_id)}"
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

# ---------- отложенное сообщение ----------
async def followup_view(bot_id: int):
    enabled = await get_setting("followup_enabled", bot_id) == "1"
    delay = await get_setting("followup_delay", bot_id)
    text = (
        f"<b>Отложенное сообщение</b>\n\n{'✅ Включено' if enabled else '❌ Выключено'}\n"
        f"Через {delay} мин после входа\nТекст: <i>{short(await get_setting('followup_text', bot_id))}</i>\n\n"
        "Дойдёт только тем, кто нажал кнопку или писал боту."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Выключить" if enabled else "Включить", callback_data=f"toggle_followup:{bot_id}")],
        [InlineKeyboardButton(text="⏱ Время", callback_data=f"followup_time:{bot_id}")],
        [InlineKeyboardButton(text="✏️ Текст", callback_data=f"followup_text:{bot_id}")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"settings:{bot_id}")],
    ])
    return text, kb

async def edit_followup(callback: types.CallbackQuery):
    text, kb = await followup_view(callback_bot_id(callback))
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@panel.callback_query(F.data.startswith("followup:"))
async def show_followup(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await edit_followup(callback)

@panel.callback_query(F.data.startswith("toggle_followup:"))
async def toggle_followup(callback: types.CallbackQuery):
    bot_id = callback_bot_id(callback)
    enabled = await get_setting("followup_enabled", bot_id) == "1"
    await set_setting(f"{bot_id}:followup_enabled", "0" if enabled else "1")
    if enabled:
        await db_execute("DELETE FROM followups WHERE bot_id = ?", (bot_id,))
    await edit_followup(callback)

@panel.callback_query(F.data.startswith("followup_time:"))
async def followup_time_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(
        callback, state, SettingsStates.waiting_followup_delay,
        "Через сколько минут после входа писать? (60 — час, 120 — два часа)"
    )

@panel.message(SettingsStates.waiting_followup_delay)
async def followup_time_finish(message: types.Message, state: FSMContext):
    text = (message.text or "").strip()
    if text == "/start":
        await cmd_start(message, state)
    elif text.isdecimal() and 1 <= int(text) <= 10080:
        bot_id = (await state.get_data())["bot_id"]
        await set_setting(f"{bot_id}:followup_delay", text)
        await state.clear()
        await message.answer(f"Буду писать через {text} мин")
    else:
        await message.answer("Нужно число минут от 1 до 10080, или /start для отмены")

@panel.callback_query(F.data.startswith("followup_text:"))
async def followup_text_start(callback: types.CallbackQuery, state: FSMContext):
    await ask_for_bot(callback, state, SettingsStates.waiting_followup_text, "Отправь текст отложенного сообщения:")

@panel.message(SettingsStates.waiting_followup_text)
async def followup_text_finish(message: types.Message, state: FSMContext):
    await save_text(message, state, "followup_text", 2000)

async def send_due_followups():
    for bot_id, user_id in await db_fetch(
        "SELECT bot_id, user_id FROM followups WHERE run_at <= ? LIMIT 200", (datetime.now().timestamp(),)
    ):
        await db_execute("DELETE FROM followups WHERE bot_id = ? AND user_id = ?", (bot_id, user_id))
        sender = get_bot(bot_id)
        rows = await db_fetch(
            """SELECT lang FROM subscribers WHERE bot_id = ? AND user_id = ? AND can_message = 1
               AND user_id NOT IN (SELECT user_id FROM blacklist)""",
            (bot_id, user_id)
        )
        if sender is None or not rows or await get_setting("followup_enabled", bot_id) != "1":
            continue
        try:
            await sender.send_message(user_id, await translate(await get_setting("followup_text", bot_id), rows[0][0]))
        except Exception as e:
            logging.warning(f"Отложенное сообщение {user_id} не доставлено: {type(e).__name__}")
        await asyncio.sleep(0.05)

# ---------- чёрный список ----------
async def blacklist_view():
    rows = await db_fetch("SELECT user_id, name FROM blacklist ORDER BY rowid DESC LIMIT 50")
    total = (await db_fetch("SELECT COUNT(*) FROM blacklist"))[0][0]
    text = f"Чёрный список: {total}. Им не пишут ни боты, ни рассылки, а заявки отклоняются."
    if rows:
        text += "\nНажми на человека, чтобы разблокировать."
    return text, buttons(
        *[(f"❌ {name}", f"unblock:{user_id}") for user_id, name in rows],
        ("➕ Заблокировать", "block_add"), ("◀️ Назад", "back_main")
    )

@panel.callback_query(F.data == "blacklist")
async def show_blacklist(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await blacklist_view()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@panel.callback_query(F.data == "block_add")
async def block_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsStates.waiting_block)
    await callback.message.answer(
        "Отправь ID или @username человека, или перешли сюда его сообщение (/start для отмены)"
    )
    await callback.answer()

@panel.message(SettingsStates.waiting_block)
async def block_finish(message: types.Message, state: FSMContext):
    text = (message.text or "").strip()
    if text == "/start":
        await cmd_start(message, state)
        return
    origin = getattr(message.forward_origin, "sender_user", None)
    user_id = None
    if origin:
        user_id = origin.id
    elif message.forward_origin is None and text.isdecimal():
        user_id = int(text)
    elif message.forward_origin is None and text.startswith("@"):
        rows = await db_fetch("SELECT user_id FROM subscribers WHERE username = ? COLLATE NOCASE", (text[1:],))
        user_id = rows[0][0] if rows else None
    if user_id is None:
        await message.answer("Не нашёл человека. Отправь его ID (его видно в уведомлениях и в файле ID) или /start")
        return
    if is_admin(user_id):
        await message.answer("Админа заблокировать нельзя")
        return
    rows = await db_fetch("SELECT full_name, username FROM subscribers WHERE user_id = ?", (user_id,))
    name = f"{rows[0][0]} {'@' + rows[0][1] if rows[0][1] else ''}".strip() if rows else ""
    await db_execute("INSERT OR REPLACE INTO blacklist VALUES (?, ?)", (user_id, f"{name} {user_id}".strip()[:60]))
    await state.clear()
    text, kb = await blacklist_view()
    await message.answer(f"Заблокирован: {name or user_id}\n\n{text}", reply_markup=kb)

@panel.callback_query(F.data.startswith("unblock:"))
async def unblock(callback: types.CallbackQuery):
    await db_execute("DELETE FROM blacklist WHERE user_id = ?", (int(callback.data.split(":")[1]),))
    text, kb = await blacklist_view()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Разблокирован")

@panel.callback_query(F.data.startswith("export_ids:"))
async def export_ids(callback: types.CallbackQuery):
    bot_id = callback_bot_id(callback)
    rows = await db_fetch("SELECT user_id FROM subscribers WHERE bot_id = ? ORDER BY joined_at", (bot_id,))
    if not rows:
        await callback.answer("Пока никто не подавал заявку", show_alert=True)
        return
    data = "".join(f"{user_id}\n" for (user_id,) in rows).encode()
    name = (await bot_names()).get(bot_id, "Бот удалён")
    await callback.message.answer_document(
        BufferedInputFile(data, filename=f"ids_{bot_id}.txt"), caption=f"{name}\nID: {len(rows)}"
    )
    await callback.answer()

# ==================== РАССЫЛКА ====================
drafts = {}  # номер черновика -> (bot_id, содержимое); до подтверждения отправки
mailing_tasks = set()
MEDIA = ("animation", "photo", "video", "video_note", "voice", "audio", "document", "sticker")
NO_CAPTION = ("video_note", "sticker")

def buttons(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data)] for text, data in rows
    ])

async def mailing_counts(bot_id: int):
    rows = await db_fetch(
        "SELECT COALESCE(SUM(can_message = 1), 0), COUNT(*) FROM subscribers WHERE bot_id = ? "
        "AND user_id NOT IN (SELECT user_id FROM blacklist)", (bot_id,)
    )
    return rows[0]

@panel.callback_query(F.data.startswith("mailing:"))
async def mailing_start(callback: types.CallbackQuery, state: FSMContext):
    bot_id = callback_bot_id(callback)
    await state.set_state(SettingsStates.waiting_mailing_text)
    await state.update_data(bot_id=bot_id)
    ready, total = await mailing_counts(bot_id)
    planned = (await db_fetch("SELECT COUNT(*) FROM mailings WHERE bot_id = ?", (bot_id,)))[0][0]
    name = (await bot_names()).get(bot_id, "Бот удалён")
    await callback.message.answer(
        f"{name}\nМожно отправить: {ready} чел. (всего подавали заявку: {total})\n\n"
        "Отправь текст или одно вложение (фото, видео, файл, голосовое) с подписью.",
        reply_markup=buttons((f"🗓 Запланированные: {planned}", f"mail_list:{bot_id}"), ("✖️ Отмена", "mail_cancel:0"))
    )
    await callback.answer()

def message_content(message: types.Message):
    """Сохраняет текст или вложение так, чтобы отправить позже. None — такое не поддерживается."""
    if message.text:
        entities = message.entities or []
        return {"kind": "text", "text": message.text,
                "entities": [e.model_dump(exclude_none=True, mode="json") for e in entities]}
    for kind in MEDIA:
        media = getattr(message, kind)
        if media:
            if kind == "photo":
                media = media[-1]  # самый большой размер
            entities = message.caption_entities or []
            return {"kind": kind, "file_id": media.file_id, "size": media.file_size or 0,
                    "file_name": getattr(media, "file_name", None),
                    "text": message.caption,
                    "entities": [e.model_dump(exclude_none=True, mode="json") for e in entities]}
    return None

async def send_content(sender: Bot, chat_id: int, content: dict, media=None):
    entities = [MessageEntity(**e) for e in content["entities"]] or None
    kind = content["kind"]
    if kind == "text":
        return await sender.send_message(chat_id, content["text"], entities=entities)
    extra = {} if kind in NO_CAPTION else {"caption": content["text"], "caption_entities": entities}
    return await getattr(sender, f"send_{kind}")(chat_id, media or content["file_id"], **extra)

async def translate_content(content: dict, language_code: str) -> dict:
    """Переводит текст или подпись. Оформление при переводе теряется, ссылки сохраняются."""
    text = content["text"]
    translated = await translate(text, language_code)
    if translated == text:
        return content
    # Ссылки, спрятанные под словами, переносим в конец сообщения
    links = [e["url"] for e in content["entities"] if e["type"] == "text_link"]
    translated = "\n".join([translated] + ([""] + links if links else []))
    limit = 4096 if content["kind"] == "text" else 1024
    if len(translated.encode("utf-16-le")) // 2 > limit:
        return content
    return {**content, "text": translated, "entities": []}

async def deliver(bot_id: int, content: dict):
    """Отправляет всем, кому этот бот может писать. Возвращает текст отчёта."""
    sender = get_bot(bot_id)
    if sender is None:
        return "Рассылка не отправлена: этот бот сейчас не работает"
    media = None
    if content["kind"] != "text" and sender is not bot:
        # file_id действует только у бота, получившего файл: другому боту загружаем заново
        try:
            data = (await bot.download(content["file_id"])).read()
        except Exception as e:
            logging.error(f"Не удалось скачать вложение: {type(e).__name__}")
            return "Рассылка не отправлена: не удалось скачать вложение"
        media = BufferedInputFile(data, filename=content["file_name"] or content["kind"] + {
            "photo": ".jpg", "video": ".mp4", "video_note": ".mp4", "animation": ".mp4",
            "voice": ".ogg", "audio": ".mp3", "sticker": ".webp",
        }.get(content["kind"], ""))
    sent = failed = 0
    versions = {}  # язык -> переведённое сообщение
    for user_id, lang in await db_fetch(
        "SELECT user_id, lang FROM subscribers WHERE bot_id = ? AND can_message = 1 "
        "AND user_id NOT IN (SELECT user_id FROM blacklist)", (bot_id,)
    ):
        if lang not in versions:
            versions[lang] = await translate_content(content, lang)
        try:
            try:
                result = await send_content(sender, user_id, versions[lang], media)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                result = await send_content(sender, user_id, versions[lang], media)
            sent += 1
            if isinstance(media, BufferedInputFile):
                # Файл загружен один раз, дальше шлём по его file_id
                uploaded = getattr(result, content["kind"], None)
                if uploaded:
                    media = (uploaded[-1] if content["kind"] == "photo" else uploaded).file_id
        except TelegramForbiddenError:
            # Заблокировал бота или так и не написал ему: больше не считаем получателем
            await db_execute(
                "UPDATE subscribers SET can_message = 0 WHERE bot_id = ? AND user_id = ?", (bot_id, user_id)
            )
            failed += 1
        except Exception as e:
            logging.warning(f"Рассылка: не доставлено {user_id}: {type(e).__name__}")
            failed += 1
        await asyncio.sleep(0.05)
    return f"Готово\nОтправлено: {sent}\nНе доставлено: {failed}"

@panel.message(SettingsStates.waiting_mailing_text)
async def mailing_preview(message: types.Message, state: FSMContext):
    bot_id = (await state.get_data())["bot_id"]
    content = None if message.media_group_id else message_content(message)
    if content is None:
        await message.answer("Отправь текст или одно вложение (не альбом), или /start для отмены")
        return
    if bot_id != bot.id and content.get("size", 0) > 20 * 1024 * 1024:
        await message.answer("Файл больше 20 МБ: дополнительный бот не сможет его отправить")
        return
    await state.clear()
    draft_id = secrets.token_hex(4)
    drafts[draft_id] = (bot_id, content)
    ready, _ = await mailing_counts(bot_id)
    await send_content(bot, message.chat.id, content)  # так это увидят получатели
    await message.answer(
        f"Отправить это сообщение? Получателей: {ready}\n"
        "Каждый получит его на языке своего Telegram. В переводе пропадает жирный и другое оформление.",
        reply_markup=buttons(
            ("✅ Отправить сейчас", f"mail_send:{draft_id}"),
            ("⏰ Запланировать", f"mail_plan:{draft_id}"),
            ("✖️ Отмена", f"mail_cancel:{draft_id}"),
        )
    )

def callback_value(callback: types.CallbackQuery) -> str:
    return callback.data.split(":")[1]

@panel.callback_query(F.data.startswith("mail_cancel:"))
async def mailing_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    drafts.pop(callback_value(callback), None)
    await callback.message.edit_text("Рассылка отменена")
    await callback.answer()

@panel.callback_query(F.data.startswith("mail_send:"))
async def mailing_send(callback: types.CallbackQuery):
    draft = drafts.pop(callback_value(callback), None)  # второе нажатие уже ничего не отправит
    if draft is None:
        await callback.answer("Черновик устарел, создай рассылку заново", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text("Отправляю...")
    await callback.message.answer(await deliver(*draft))

def parse_time(text: str, now: datetime):
    """«18:30», «31.12 18:30» или «31.12.2026 18:30». None — не разобрали или время прошло."""
    text = " ".join((text or "").split())
    try:
        if len(text) <= 5:
            clock = datetime.strptime(text, "%H:%M")
            when = now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
            return when if when > now else when + timedelta(days=1)
        if len(text.split()[0]) > 5:
            when = datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
            return when if when > now else None
        for year in (now.year, now.year + 1):
            when = datetime.strptime(f"{year} {text}", "%Y %d.%m %H:%M").replace(tzinfo=TZ)
            if when > now:
                # Без года далеко вперёд не планируем: скорее всего это опечатка в дате
                return when if when - now < timedelta(days=180) else None
    except (ValueError, IndexError):
        return None
    return None

@panel.callback_query(F.data.startswith("mail_plan:"))
async def mailing_plan(callback: types.CallbackQuery, state: FSMContext):
    draft_id = callback_value(callback)
    if draft_id not in drafts:
        await callback.answer("Черновик устарел, создай рассылку заново", show_alert=True)
        return
    await state.set_state(SettingsStates.waiting_mailing_time)
    await state.update_data(draft_id=draft_id)
    now = datetime.now(TZ)
    await callback.message.edit_text(
        f"Когда отправить? Сейчас {now:%d.%m.%Y %H:%M} (UTC{UTC_OFFSET:+d}).\n"
        "Напиши 18:30, 31.12 18:30 или 31.12.2026 18:30",
        reply_markup=buttons(("✖️ Отмена", f"mail_cancel:{draft_id}"))
    )
    await callback.answer()

@panel.message(SettingsStates.waiting_mailing_time)
async def mailing_time(message: types.Message, state: FSMContext):
    draft_id = (await state.get_data())["draft_id"]
    when = parse_time(message.text, datetime.now(TZ))
    if when is None:
        await message.answer("Не понял время или оно уже прошло. Пример: 31.12 18:30")
        return
    await state.clear()
    await message.answer(
        f"Запланировать на {when:%d.%m.%Y %H:%M}?",
        reply_markup=buttons(
            ("✅ Запланировать", f"mail_ok:{draft_id}:{int(when.timestamp())}"),
            ("✖️ Отмена", f"mail_cancel:{draft_id}"),
        )
    )

@panel.callback_query(F.data.startswith("mail_ok:"))
async def mailing_confirm_plan(callback: types.CallbackQuery):
    _, draft_id, run_at = callback.data.split(":")
    draft = drafts.pop(draft_id, None)
    if draft is None:
        await callback.answer("Черновик устарел, создай рассылку заново", show_alert=True)
        return
    bot_id, content = draft
    await db_execute(
        "INSERT INTO mailings (bot_id, admin_id, run_at, content) VALUES (?, ?, ?, ?)",
        (bot_id, callback.from_user.id, int(run_at), json.dumps(content))
    )
    when = datetime.fromtimestamp(int(run_at), TZ)
    await callback.message.edit_text(f"Запланировано на {when:%d.%m.%Y %H:%M}")
    await callback.answer()

async def mailing_list_view(bot_id: int):
    rows = []
    for mailing_id, run_at, content in await db_fetch(
        "SELECT id, run_at, content FROM mailings WHERE bot_id = ? ORDER BY run_at", (bot_id,)
    ):
        content = json.loads(content)
        label = (content["text"] or "вложение")[:25]
        rows.append((f"❌ {datetime.fromtimestamp(run_at, TZ):%d.%m %H:%M} {label}", f"mail_del:{bot_id}:{mailing_id}"))
    text = "Нажми на рассылку, чтобы отменить её:" if rows else "Запланированных рассылок нет."
    rows.append(("◀️ Назад", f"bot:{bot_id}"))
    return text, buttons(*rows)

@panel.callback_query(F.data.startswith("mail_list:"))
async def mailing_list(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await mailing_list_view(callback_bot_id(callback))
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@panel.callback_query(F.data.startswith("mail_del:"))
async def mailing_delete(callback: types.CallbackQuery):
    _, bot_id, mailing_id = callback.data.split(":")
    await db_execute("DELETE FROM mailings WHERE id = ?", (int(mailing_id),))
    await callback.answer("Отменено")
    text, kb = await mailing_list_view(int(bot_id))
    await callback.message.edit_text(text, reply_markup=kb)

async def run_scheduled(bot_id: int, admin_id: int, content: dict):
    report = await deliver(bot_id, content)
    try:
        await bot.send_message(admin_id, f"Запланированная рассылка\n{report}")
    except Exception as e:
        logging.warning(f"Не удалось отправить отчёт: {type(e).__name__}")

async def send_due_mailings():
    due = await db_fetch(
        "SELECT id, bot_id, admin_id, content FROM mailings WHERE run_at <= ?",
        (datetime.now(TZ).timestamp(),)
    )
    for mailing_id, bot_id, admin_id, content in due:
        # Сначала удаляем: после перезапуска рассылка не уйдёт второй раз
        await db_execute("DELETE FROM mailings WHERE id = ?", (mailing_id,))
        task = asyncio.create_task(run_scheduled(bot_id, admin_id, json.loads(content)))
        mailing_tasks.add(task)
        task.add_done_callback(mailing_tasks.discard)

@panel.callback_query(F.data == "back_main")
async def back_main(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Панель управления", reply_markup=main_menu())

register_chat_handlers(dp)
dp.include_router(panel)
dp.include_router(strangers)  # после панели, чтобы не перехватывать /start админа

async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    await load_admin()
    # Канал из переменной CHANNEL_ID подключается один раз
    if CHANNEL_ID and await get_setting("env_channel_added") != "1":
        await add_chat(bot.id, CHANNEL_ID, str(CHANNEL_ID))
        await set_setting("env_channel_added", "1")
    for bot_id, token in await db_fetch("SELECT bot_id, token FROM bots"):
        try:
            await start_bot(token)
        except Exception as e:
            logging.error(f"Бот {bot_id} не запустился: {type(e).__name__}")
    scheduler.add_job(send_due_mailings, "interval", seconds=20)
    scheduler.add_job(send_due_followups, "interval", seconds=20)
    scheduler.start()
    web_runner = await start_web() if PUBLIC_DOMAIN else None
    try:
        await dp.start_polling(bot, allowed_updates=UPDATES)
    finally:
        for bot_id in list(running):
            await stop_bot(bot_id)
        if web_runner:
            await web_runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
