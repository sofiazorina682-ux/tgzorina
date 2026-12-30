# Telegram Bot for Channel Auto-Accept + Mailing
# Requirements: pip install aiogram aiosqlite apscheduler

import asyncio
import logging
import os
from datetime import datetime
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import ChatJoinRequest, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ==================== НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ====================
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))

if not BOT_TOKEN or ADMIN_ID == 0 or CHANNEL_ID == 0:
    raise ValueError("Не заданы BOT_TOKEN, ADMIN_ID или CHANNEL_ID")

# ==================== БАЗА ДАННЫХ ====================
DB_PATH = "bot_data.db"

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                joined_at TEXT,
                can_message INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        defaults = [
            ("auto_accept", "1"),
            ("auto_accept_delay", "5"),
            ("welcome_enabled", "1"),
            ("welcome_text", "Привет! Добро пожаловать в канал ❤️"),
            ("mailing_enabled", "1"),
        ]
        for key, value in defaults:
            await db.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value)
            )
        await db.commit()

async def get_setting(key: str) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else ""

async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value)
        )
        await db.commit()

async def add_user(user_id: int, username: str, full_name: str, can_message: int = 0):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR REPLACE INTO users (user_id, username, full_name, joined_at, can_message)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, username or "", full_name or "", datetime.now().isoformat(), can_message)
        )
        await db.commit()

async def get_all_users(only_messageable: bool = False):
    async with aiosqlite.connect(DB_PATH) as db:
        query = "SELECT user_id FROM users WHERE can_message = 1" if only_messageable else "SELECT user_id FROM users"
        async with db.execute(query) as cursor:
            rows = await cursor.fetchall()
            return [row[0] for row in rows]

async def get_stats():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c:
            total = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM users WHERE can_message = 1") as c:
            messageable = (await c.fetchone())[0]
        return total, messageable

# ==================== FSM ====================
class SettingsStates(StatesGroup):
    waiting_welcome_text = State()
    waiting_delay = State()
    waiting_mailing_text = State()

# ==================== БОТ ====================
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
scheduler = AsyncIOScheduler()

def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID

@dp.chat_join_request()
async def handle_join_request(request: ChatJoinRequest):
    user = request.from_user
    user_id = user.id
    user_chat_id = request.user_chat_id

    await add_user(user_id, user.username, user.full_name, can_message=0)

    # Приветствие
    if await get_setting("welcome_enabled") == "1":
        welcome_text = await get_setting("welcome_text")
        try:
            await bot.send_message(user_chat_id, welcome_text)
            await add_user(user_id, user.username, user.full_name, can_message=1)
        except Exception as e:
            logging.warning(f"Не удалось отправить приветствие {user_id}: {e}")

    # Автоприём
    if await get_setting("auto_accept") == "1":
        delay = int(await get_setting("auto_accept_delay") or "5")
        await asyncio.sleep(delay)
        try:
            await bot.approve_chat_join_request(CHANNEL_ID, user_id)
            logging.info(f"Принята заявка: {user_id}")
        except Exception as e:
            logging.error(f"Ошибка принятия {user_id}: {e}")

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Этот бот только для админа.")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="stats")],
        [InlineKeyboardButton(text="📨 Рассылка", callback_data="mailing")],
    ])
    await message.answer("Панель управления", reply_markup=kb)

@dp.callback_query(F.data == "settings")
async def show_settings(callback: types.CallbackQuery):
    auto = await get_setting("auto_accept")
    delay = await get_setting("auto_accept_delay")
    welcome = await get_setting("welcome_enabled")
    welcome_text = (await get_setting("welcome_text"))[:80]

    text = (
        f"<b>Настройки</b>\n\n"
        f"Автоприём: {'✅' if auto == '1' else '❌'}\n"
        f"Задержка: {delay} сек\n"
        f"Приветствие: {'✅' if welcome == '1' else '❌'}\n"
        f"Текст: <i>{welcome_text}...</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Автоприём", callback_data="toggle_auto")],
        [InlineKeyboardButton(text="⏱ Задержка", callback_data="set_delay")],
        [InlineKeyboardButton(text="💬 Приветствие", callback_data="toggle_welcome")],
        [InlineKeyboardButton(text="✏️ Текст приветствия", callback_data="set_welcome")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")],
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(F.data == "toggle_auto")
async def toggle_auto(callback: types.CallbackQuery):
    current = await get_setting("auto_accept")
    await set_setting("auto_accept", "0" if current == "1" else "1")
    await callback.answer("Готово")
    await show_settings(callback)

@dp.callback_query(F.data == "toggle_welcome")
async def toggle_welcome(callback: types.CallbackQuery):
    current = await get_setting("welcome_enabled")
    await set_setting("welcome_enabled", "0" if current == "1" else "1")
    await callback.answer("Готово")
    await show_settings(callback)

@dp.callback_query(F.data == "set_delay")
async def set_delay_start(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.answer("Введи задержку в секундах:")
    await state.set_state(SettingsStates.waiting_delay)
    await callback.answer()

@dp.message(SettingsStates.waiting_delay)
async def set_delay_finish(message: types.Message, state: FSMContext):
    if message.text and message.text.isdigit():
        await set_setting("auto_accept_delay", message.text)
        await message.answer(f"Задержка: {message.text} сек")
    else:
        await message.answer("Нужно число")
    await state.clear()

@dp.callback_query(F.data == "set_welcome")
async def set_welcome_start(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.answer("Отправь новый текст приветствия:")
    await state.set_state(SettingsStates.waiting_welcome_text)
    await callback.answer()

@dp.message(SettingsStates.waiting_welcome_text)
async def set_welcome_finish(message: types.Message, state: FSMContext):
    await set_setting("welcome_text", message.text or "")
    await message.answer("Текст обновлён")
    await state.clear()

@dp.callback_query(F.data == "stats")
async def show_stats(callback: types.CallbackQuery):
    total, messageable = await get_stats()
    text = f"<b>Статистика</b>\n\nВсего: {total}\nМожно писать: {messageable}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(F.data == "mailing")
async def mailing_menu(callback: types.CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📨 Отправить сейчас", callback_data="mail_now")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")],
    ])
    await callback.message.edit_text("Рассылка", reply_markup=kb)

@dp.callback_query(F.data == "mail_now")
async def mail_now_start(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.answer("Отправь текст рассылки:")
    await state.set_state(SettingsStates.waiting_mailing_text)
    await callback.answer()

@dp.message(SettingsStates.waiting_mailing_text)
async def mail_now_send(message: types.Message, state: FSMContext):
    users = await get_all_users(only_messageable=True)
    sent = failed = 0
    for uid in users:
        try:
            await bot.send_message(uid, message.text or "")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await message.answer(f"Готово\nОтправлено: {sent}\nОшибок: {failed}")
    await state.clear()

@dp.callback_query(F.data == "back_main")
async def back_main(callback: types.CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="stats")],
        [InlineKeyboardButton(text="📨 Рассылка", callback_data="mailing")],
    ])
    await callback.message.edit_text("Панель управления", reply_markup=kb)

async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    scheduler.start()
    await dp.start_polling(bot, allowed_updates=["message", "callback_query", "chat_join_request"])

if __name__ == "__main__":
    asyncio.run(main())
