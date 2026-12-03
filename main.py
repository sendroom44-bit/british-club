import asyncio
import logging
import os
from html import escape

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("british-club")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing")
if not ADMIN_IDS:
    log.warning("ADMIN_IDS is empty: admin-only commands are disabled")

pool: asyncpg.Pool | None = None
reply_targets: dict[int, int] = {}
credit_targets: dict[int, int] = {}


async def init_db() -> None:
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id BIGINT PRIMARY KEY,
                username TEXT,
                display_name TEXT NOT NULL,
                balance BIGINT NOT NULL DEFAULT 2000,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS support_messages (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id),
                direction TEXT NOT NULL CHECK (direction IN ('user_to_admin', 'admin_to_user')),
                message_text TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id),
                amount BIGINT NOT NULL,
                reason TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)


async def register_user(message: Message) -> None:
    assert pool is not None
    user = message.from_user
    if user is None:
        return
    display_name = user.full_name[:100]
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO users (telegram_id, username, display_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id) DO UPDATE
            SET username = EXCLUDED.username,
                display_name = EXCLUDED.display_name
        """, user.id, user.username, display_name)


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💷 Мой баланс", callback_data="balance"),
            InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
        ],
        [
            InlineKeyboardButton(text="🎮 Мини-игры", callback_data="games"),
            InlineKeyboardButton(text="💬 Разработчик", callback_data="support"),
        ],
    ])


async def get_user(user_id: int):
    assert pool is not None
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT telegram_id, username, display_name, balance, created_at FROM users WHERE telegram_id=$1",
            user_id,
        )


async def start_handler(message: Message) -> None:
    await register_user(message)
    await message.answer(
        "🇬🇧 <b>BRITISH CLUB</b>\n\n"
        "Добро пожаловать в клуб! Твой стартовый баланс — <b>2 000 British Checks</b>.\n\n"
        "Выбери нужный раздел:",
        reply_markup=main_menu(),
    )


async def balance_handler(message: Message) -> None:
    if message.from_user is None:
        return
    user = await get_user(message.from_user.id)
    if user is None:
        await message.answer("Сначала отправь /start.")
        return
    await message.answer(f"💷 Твой баланс: <b>{user['balance']:,} BC</b>".replace(",", " "))


async def profile_handler(message: Message) -> None:
    if message.from_user is None:
        return
    user = await get_user(message.from_user.id)
    if user is None:
        await message.answer("Сначала отправь /start.")
        return
    username = f"@{escape(user['username'])}" if user["username"] else "не указан"
    await message.answer(
        "👤 <b>Профиль BRITISH CLUB</b>\n"
        f"Имя: {escape(user['display_name'])}\n"
        f"Username: {username}\n"
        f"Telegram ID: <code>{user['telegram_id']}</code>\n"
        f"Баланс: <b>{user['balance']:,} BC</b>".replace(",", " ")
    )


async def support_prompt(message: Message) -> None:
    if message.from_user is None:
        return
    await register_user(message)
    await message.answer("Напиши одним сообщением, что хочешь передать разработчику. Его увидят только администраторы.")
    reply_targets[message.from_user.id] = -1


async def support_callback(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return
    reply_targets[callback.from_user.id] = -1
    await callback.message.answer("Напиши сообщение разработчику. Его увидят только администраторы.")
    await callback.answer()


async def admin_reply_callback(callback: CallbackQuery) -> None:
    if callback.from_user.id not in ADMIN_IDS or callback.data is None:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    user_id = int(callback.data.split(":", 1)[1])
    reply_targets[callback.from_user.id] = user_id
    await callback.message.answer(f"✉️ Напиши ответ пользователю <code>{user_id}</code>.")
    await callback.answer()


async def text_router(message: Message) -> None:
    if message.from_user is None or not message.text:
        return
    sender_id = message.from_user.id

    # Admin reply mode: the next text is delivered privately to the selected user.
    target_id = reply_targets.get(sender_id)
    if sender_id in ADMIN_IDS and target_id and target_id != -1:
        try:
            bot = message.bot
            await bot.send_message(target_id, "💬 <b>Ответ разработчика:</b>\n" + escape(message.text))
            assert pool is not None
            async with pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO support_messages (user_id, direction, message_text) VALUES ($1, 'admin_to_user', $2)",
                    target_id, message.text,
                )
            await message.answer("✅ Ответ отправлен.")
        except Exception:
            log.exception("Could not send admin reply")
            await message.answer("Не удалось отправить сообщение. Возможно, пользователь заблокировал бота.")
        finally:
            reply_targets.pop(sender_id, None)
        return

    # User support message mode.
    if reply_targets.get(sender_id) == -1:
        assert pool is not None
        user = await get_user(sender_id)
        username = f"@{escape(message.from_user.username)}" if message.from_user.username else "нет username"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Ответить", callback_data=f"reply:{sender_id}")
        ]])
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO support_messages (user_id, direction, message_text) VALUES ($1, 'user_to_admin', $2)",
                sender_id, message.text,
            )
        for admin_id in ADMIN_IDS:
            await message.bot.send_message(
                admin_id,
                "📩 <b>Новое обращение BRITISH CLUB</b>\n"
                f"Пользователь: {escape(user['display_name'] if user else message.from_user.full_name)}\n"
                f"Username: {username}\n"
                f"ID: <code>{sender_id}</code>\n\n"
                f"{escape(message.text)}",
                reply_markup=keyboard,
            )
        reply_targets.pop(sender_id, None)
        await message.answer("✅ Сообщение отправлено разработчику.")
        return

    if sender_id in ADMIN_IDS:
        await message.answer("Админ-команды: /admin и /credit USER_ID AMOUNT")
    else:
        await message.answer("Используй кнопки меню или команду /start.")


async def admin_handler(message: Message) -> None:
    if message.from_user is None or message.from_user.id not in ADMIN_IDS:
        await message.answer("Недостаточно прав.")
        return
    assert pool is not None
    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM users")
        total = await conn.fetchval("SELECT COALESCE(SUM(balance), 0) FROM users")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👥 Список пользователей", callback_data="admin_users")],
        [InlineKeyboardButton(text="💷 Начислить чеки", callback_data="admin_credit_users")],
        [InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="admin_stats")],
    ])
    await message.answer(
        "🛡 <b>Панель владельца</b>\\n"
        f"Пользователей: <b>{count}</b>\\n"
        f"Всего BC на балансах: <b>{total:,}</b>".replace(",", " "),
        reply_markup=keyboard,
    )


async def credit_handler(message: Message) -> None:
    if message.from_user is None or message.from_user.id not in ADMIN_IDS:
        await message.answer("Недостаточно прав.")
        return
    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer("Формат: /credit USER_ID AMOUNT")
        return
    try:
        target_id, amount = int(parts[1]), int(parts[2])
    except ValueError:
        await message.answer("ID и сумма должны быть целыми числами.")
        return
    if amount <= 0 or amount > 1_000_000_000:
        await message.answer("Сумма должна быть от 1 до 1 000 000 000 BC.")
        return
    assert pool is not None
    async with pool.acquire() as conn:
        async with conn.transaction():
            exists = await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1", target_id)
            if not exists:
                await message.answer("Пользователь ещё не зарегистрирован в боте.")
                return
            await conn.execute("UPDATE users SET balance = balance + $1 WHERE telegram_id=$2", amount, target_id)
            await conn.execute(
                "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                target_id, amount, f"Начисление владельцем {message.from_user.id}",
            )
    await message.answer(f"✅ Начислено {amount:,} BC пользователю {target_id}.".replace(",", " "))
    try:
        await message.bot.send_message(target_id, f"💷 Владелец начислил тебе <b>{amount:,} BC</b>.".replace(",", " "))
    except Exception:
        log.info("Could not notify user %s", target_id)


async def callback_router(callback: CallbackQuery) -> None:
    data = callback.data or ""
    if data == "games":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧠 Викторина", callback_data="game_quiz")],
            [InlineKeyboardButton(text="✂️ Камень, ножницы, бумага", callback_data="game_rps")],
            [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
        ])
        await callback.message.answer("🎮 <b>Мини-игры</b>\\nВыбери игру кнопкой:", reply_markup=keyboard)
        await callback.answer()
    elif data == "game_quiz":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Лондон", callback_data="quiz_wrong"),
             InlineKeyboardButton(text="Эдинбург", callback_data="quiz_right")],
            [InlineKeyboardButton(text="Манчестер", callback_data="quiz_wrong")],
        ])
        await callback.message.answer("🧠 Столица Великобритании?", reply_markup=keyboard)
        await callback.answer()
    elif data == "quiz_right":
        await callback.message.answer("✅ Верно! Это Лондон. Отличная работа.")
        await callback.answer()
    elif data == "quiz_wrong":
        await callback.message.answer("Не совсем. Правильный ответ — Лондон.")
        await callback.answer()
    elif data == "game_rps":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🪨 Камень", callback_data="rps_rock"),
             InlineKeyboardButton(text="📄 Бумага", callback_data="rps_paper"),
             InlineKeyboardButton(text="✂️ Ножницы", callback_data="rps_scissors")],
        ])
        await callback.message.answer("Выбери ход:", reply_markup=keyboard)
        await callback.answer()
    elif data.startswith("rps_"):
        import random
        choices = {"rps_rock": "Камень", "rps_paper": "Бумага", "rps_scissors": "Ножницы"}
        bot_choice = random.choice(list(choices))
        user_choice = data
        if user_choice == bot_choice:
            result = "Ничья!"
        elif (user_choice, bot_choice) in {
            ("rps_rock", "rps_scissors"), ("rps_paper", "rps_rock"),
            ("rps_scissors", "rps_paper")
        }:
            result = "Ты выиграл раунд!"
        else:
            result = "В этот раз победил бот."
        await callback.message.answer(f"Ты: {choices[user_choice]}\\nБот: {choices[bot_choice]}\\n{result}")
        await callback.answer()
    elif data == "home":
        await callback.message.answer("🇬🇧 <b>BRITISH CLUB</b>", reply_markup=main_menu())
        await callback.answer()
    elif data in {"admin_users", "admin_credit_users"}:
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        assert pool is not None
        async with pool.acquire() as conn:
            users = await conn.fetch("SELECT telegram_id, display_name FROM users ORDER BY created_at DESC LIMIT 20")
        buttons = []
        for row in users:
            buttons.append([InlineKeyboardButton(
                text=f"{row['display_name'][:24]} · {row['telegram_id']}",
                callback_data=f"pick_user:{row['telegram_id']}" if data == "admin_credit_users" else f"show_user:{row['telegram_id']}"
            )])
        await callback.message.answer(
            "Выбери пользователя кнопкой:" if data == "admin_credit_users" else "Последние зарегистрированные пользователи:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        )
        await callback.answer()
    elif data.startswith("pick_user:"):
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        target = int(data.split(":", 1)[1])
        credit_targets[callback.from_user.id] = target
        amounts = [100, 500, 1000, 5000, 10000]
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"+{amount:,} BC".replace(",", " "), callback_data=f"credit_amount:{amount}")]
            for amount in amounts
        ])
        await callback.message.answer("Выбери сумму начисления:", reply_markup=keyboard)
        await callback.answer()
    elif data.startswith("credit_amount:"):
        if callback.from_user.id not in ADMIN_IDS or callback.from_user.id not in credit_targets:
            await callback.answer("Сначала выбери пользователя.", show_alert=True)
            return
        amount = int(data.split(":", 1)[1])
        target = credit_targets.pop(callback.from_user.id)
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                exists = await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1", target)
                if not exists:
                    await callback.answer("Пользователь не найден.", show_alert=True)
                    return
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", amount, target)
                await conn.execute(
                    "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                    target, amount, f"Начисление владельцем {callback.from_user.id}"
                )
        await callback.message.answer(f"✅ Начислено {amount:,} BC пользователю {target}.".replace(",", " "))
        try:
            await callback.bot.send_message(target, f"💷 Тебе начислено {amount:,} BC.".replace(",", " "))
        except Exception:
            pass
        await callback.answer("Готово")
    elif data == "admin_stats": 
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        assert pool is not None
        async with pool.acquire() as conn:
            count = await conn.fetchval("SELECT COUNT(*) FROM users")
            total = await conn.fetchval("SELECT COALESCE(SUM(balance), 0) FROM users")
        await callback.message.answer(
            "🛡 <b>Статистика BRITISH CLUB</b>\\n"
            f"Пользователей: <b>{count}</b>\\n"
            f"Всего BC: <b>{total:,}</b>".replace(",", " ")
        )
        await callback.answer()
    elif callback.data == "balance":
        user = await get_user(callback.from_user.id)
        if user:
            await callback.message.answer(f"💷 Баланс: <b>{user['balance']:,} BC</b>".replace(",", " "))
        await callback.answer()
    elif callback.data == "profile":
        user = await get_user(callback.from_user.id)
        if user:
            await callback.message.answer(
                f"👤 {escape(user['display_name'])}\n"
                f"ID: <code>{user['telegram_id']}</code>\n"
                f"Баланс: <b>{user['balance']:,} BC</b>".replace(",", " ")
            )
        await callback.answer()


async def main() -> None:
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.register(start_handler, CommandStart())
    dp.message.register(balance_handler, Command("balance"))
    dp.message.register(profile_handler, Command("profile"))
    dp.message.register(admin_handler, Command("admin"))
    dp.message.register(credit_handler, Command("credit"))
    dp.message.register(support_prompt, Command("support"))
    dp.callback_query.register(support_callback, F.data == "support")
    dp.callback_query.register(admin_reply_callback, F.data.startswith("reply:"))
    dp.callback_query.register(callback_router, F.data.in_({"balance", "profile", "games", "game_quiz", "quiz_right", "quiz_wrong", "game_rps", "home", "admin_users", "admin_credit_users", "admin_stats"}) | F.data.startswith("rps_") | F.data.startswith("pick_user:") | F.data.startswith("credit_amount:"))
    dp.message.register(text_router, F.text)
    log.info("BRITISH CLUB bot is starting")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
        if pool:
            await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
