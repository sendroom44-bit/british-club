import logging
import os
import asyncio
import random
import secrets
import hmac
from html import escape
from aiohttp import web

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from mines_game import start_mines, pick_mine
from club_features import handle_club_text, start_door_game, pick_door, claim_daily_bonus
from subscription_bonus import CHANNEL_URL, channel_bonus, is_channel_subscriber

from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    LabeledPrice,
    PreCheckoutQuery,
    Update,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeAllGroupChats,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("british-club")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or secrets.token_urlsafe(32)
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
gift_targets: dict[int, int] = {}
gift_catalogs: dict[int, list] = {}
roulette_choices: dict[int, str] = {}
roulette_spinning: set[int] = set()
race_picks: dict[int, dict[str, str]] = {}
transfer_states: dict[int, dict] = {}

# Digital, non-gambling perks. Telegram Stars are never converted into BC.
STAR_PRODUCTS = {
    "profile_style": {"title": "Подпись клуба", "description": "Особая подпись в профиле BRITISH CLUB.", "stars": 25},
    "club_badge": {"title": "Значок клуба", "description": "Постоянный декоративный значок в профиле.", "stars": 50},
    "royal_theme": {"title": "Королевский титул", "description": "Особый титул в профиле BRITISH CLUB.", "stars": 75},
    "premium_25d": {"title": "Премиум на 25 дней", "description": "25 дней премиум-статуса: +5 000 BC и ежедневный бонус ×3.", "stars": 25},
}

# BC packages: larger packs provide a better exchange rate.
BC_PACKAGES = {
    "bc_10k": {"bc": 10_000, "stars": 5},
    "bc_25k": {"bc": 25_000, "stars": 10},
    "bc_60k": {"bc": 60_000, "stars": 15},
    "bc_150k": {"bc": 150_000, "stars": 20},
    "bc_400k": {"bc": 400_000, "stars": 25},
}
CURRENT_SHOP_TERMS_VERSION = 2
FRIEND_BC_BUYER_ID = 7991940486
FRIEND_BC_BUYER_IDS = {FRIEND_BC_BUYER_ID, 8544629300}
FRIEND_BC_AMOUNT = 15_000
FRIEND_BC_STARS = 1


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
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS club_id BIGSERIAL")
        await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_club_id_unique ON users(club_id)")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_daily_bonus DATE")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS premium_until TIMESTAMPTZ")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS nickname TEXT")
        await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_nickname_unique ON users (LOWER(nickname)) WHERE nickname IS NOT NULL")
        await conn.execute("""CREATE TABLE IF NOT EXISTS clans (id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, leader_id BIGINT NOT NULL REFERENCES users(telegram_id), treasury BIGINT NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS clan_members (clan_id BIGINT NOT NULL REFERENCES clans(id) ON DELETE CASCADE, user_id BIGINT NOT NULL UNIQUE REFERENCES users(telegram_id) ON DELETE CASCADE, role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('leader','member')), joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY(clan_id,user_id))""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS door_games (game_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(telegram_id), safe_door INTEGER NOT NULL CHECK (safe_door BETWEEN 0 AND 2), status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','won','lost')), created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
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
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS star_terms_accepted_at TIMESTAMPTZ")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS star_terms_version INTEGER NOT NULL DEFAULT 0")
        await conn.execute("""CREATE TABLE IF NOT EXISTS mines_games (game_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(telegram_id), chat_id BIGINT NOT NULL, message_id BIGINT, mines INTEGER[] NOT NULL, status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','won','lost')), created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await conn.execute("ALTER TABLE users DROP COLUMN IF EXISTS game_points")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS star_purchases (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id),
                product_code TEXT NOT NULL,
                telegram_charge_id TEXT UNIQUE NOT NULL,
                total_amount INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'XTR',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS roulette_spins (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id),
                number INTEGER NOT NULL CHECK (number BETWEEN 0 AND 36),
                color TEXT NOT NULL CHECK (color IN ('red','black','blue')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS quiz_sessions (
                id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id),
                question TEXT NOT NULL,
                correct_answer TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','answered')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bc_topups (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id),
                package_code TEXT NOT NULL,
                bc_amount BIGINT NOT NULL,
                stars_amount INTEGER NOT NULL,
                telegram_charge_id TEXT UNIQUE NOT NULL,
                currency TEXT NOT NULL DEFAULT 'XTR',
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


def roulette_keyboard(selected: str | None = None, spinning: bool = False) -> InlineKeyboardMarkup:
    colors = [("red", "🔴 Красное"), ("black", "⚫ Чёрное"), ("blue", "🔵 Синее")]
    color_buttons = [InlineKeyboardButton(
        text=("✅ " if selected == color else "") + label,
        callback_data=f"roulette_pick:{color}",
    ) for color, label in colors]
    rows = [[color_buttons[0], color_buttons[1]], [color_buttons[2]]]
    if selected and not spinning:
        rows.append([InlineKeyboardButton(text="🎡 Крутить рулетку", callback_data="roulette_spin")])
    rows.extend([
        [InlineKeyboardButton(text="💷 Баланс", callback_data="balance"),
         InlineKeyboardButton(text="🎮 Игры", callback_data="games"),
         InlineKeyboardButton(text="⭐ Магазин", callback_data="star_shop")],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def section_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💷 Баланс", callback_data="balance"),
            InlineKeyboardButton(text="🎮 Игры", callback_data="games"),
            InlineKeyboardButton(text="⭐ Магазин", callback_data="star_shop"),
        ],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
    ])


def main_menu(user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="💷 Мой баланс", callback_data="balance"),
            InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
        ],
        [
            InlineKeyboardButton(text="🎮 Мини-игры", callback_data="games"),
            InlineKeyboardButton(text="⭐ Магазин", callback_data="star_shop"),
        ],
        [
            InlineKeyboardButton(text="🎁 Ежедневный бонус", callback_data="bonus_claim"),
        ],
        [
            InlineKeyboardButton(text="💸 Перевести BC", callback_data="send_begin"),
            InlineKeyboardButton(text="✉️ Послание", callback_data="note_begin"),
        ],
        [
            InlineKeyboardButton(text="📢 Подписка: +100 к бонусам", url=CHANNEL_URL),
            InlineKeyboardButton(text="🔄 Проверить", callback_data="check_subscription"),
        ],
        [
            InlineKeyboardButton(text="🗺 Кланы", callback_data="clans_help"),
            InlineKeyboardButton(text="💬 Разработчик", callback_data="support"),
        ],
    ]
    if user_id is not None and user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="🛡 Админ-панель", callback_data="open_admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def get_user(user_id: int):
    assert pool is not None
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT telegram_id, club_id, username, nickname, display_name, balance, created_at, premium_until, premium_until > NOW() AS is_premium FROM users WHERE telegram_id=$1",
            user_id,
        )


async def get_owned_perks(user_id: int) -> list[str]:
    assert pool is not None
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT product_code FROM star_purchases WHERE user_id=$1 ORDER BY product_code",
            user_id,
        )
    return [STAR_PRODUCTS[row["product_code"]]["title"] for row in rows if row["product_code"] in STAR_PRODUCTS]


async def terms_handler(message: Message) -> None:
    await message.answer(
        "📜 <b>Условия магазина BRITISH CLUB</b>\n"
        "1. Оплата цифровых товаров производится только Telegram Stars.\n"
        "2. Stars списываются с аккаунта покупателя, а платёж получает бот.\n"
        "3. Товары — декоративные отметки внутри профиля BRITISH CLUB; "
        "они не обмениваются на деньги или British Checks.\n"
        "4. British Checks можно пополнять за Stars и тратить на цифровые возможности и товары внутри BRITISH CLUB. BC не выводятся в деньги и не используются для ставок.\n"
        "5. По вопросам оплаты и возврата напиши разработчику через /paysupport.\n"
        "6. Покупка становится доступна после подтверждения оплаты Telegram."
    )


async def start_handler(message: Message) -> None:
    await register_user(message)
    await message.answer(
        "🇬🇧 <b>BRITISH CLUB</b>\n\n"
        "Добро пожаловать в клуб! Твой стартовый баланс — <b>2 000 British Checks</b>.\n\n"
        "Выбери нужный раздел:",
        reply_markup=main_menu(message.from_user.id if message.from_user else None),
    )


async def keepalive_handler(message: Message) -> None:
    """Accept a quiet keepalive ping without touching user data or game state."""
    return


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
    perks = await get_owned_perks(message.from_user.id)
    perks_text = ", ".join(escape(item) for item in perks) if perks else "пока нет"
    premium_text = (f"👑 Премиум активен до: {user['premium_until'].strftime('%d.%m.%Y %H:%M UTC')}" if user["is_premium"] else "👑 Премиум: не активен")
    await message.answer(
        "👤 <b>Профиль BRITISH CLUB</b>\n"
        f"Имя: {escape(user['display_name'])}\n"
        f"Username: {username}\n"
        f"Никнейм: <b>{escape(user['nickname']) if user['nickname'] else 'не установлен'}</b>\n"
        f"Клубный ID: <code>{user['club_id']}</code>\n"
        f"Telegram ID: <code>{user['telegram_id']}</code>\n"
        f"Баланс: <b>{user['balance']:,} BC</b>\n"
        f"{premium_text}\n"
        f"Покупки ⭐: {perks_text}".replace(",", " ")
    )


def telegram_gift_label(gift) -> str:
    """Return a readable label for a Telegram gift using its sticker emoji."""
    sticker = getattr(gift, "sticker", None)
    emoji = getattr(sticker, "emoji", None) if sticker else None
    names = {
        "❤️": "Сердечко",
        "💝": "Подарок с сердцем",
        "🌹": "Роза",
        "🎂": "Торт",
        "🎁": "Подарок",
        "🍾": "Шампанское",
        "💐": "Букет цветов",
        "🏆": "Кубок",
        "💎": "Бриллиант",
        "🧸": "Мишка",
        "🐻": "Медвежонок",
        "⭐": "Звезда",
        "🎉": "Праздничный подарок",
        "🎈": "Воздушный шар",
        "☃️": "Снеговик",
        "🔥": "Огонь",
    }
    if emoji:
        return f"{emoji} {names.get(emoji, 'Подарок')}"
    return "🎁 Подарок"


def star_terms_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принимаю условия", callback_data="star_terms_accept")],
        [InlineKeyboardButton(text="📜 Полные условия", callback_data="terms")],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
    ])


def star_shop_keyboard(user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = []
    for code, product in STAR_PRODUCTS.items():
        rows.append([InlineKeyboardButton(
            text=f"⭐ {product['title']} — {product['stars']} Stars",
            callback_data=f"star_buy:{code}",
        )])
    rows.append([InlineKeyboardButton(text="💷 Пополнить BC", callback_data="bc_shop")])
    if user_id in FRIEND_BC_BUYER_IDS:
        rows.append([InlineKeyboardButton(
            text="💷 15 000 BC — ⭐ 1 Star",
            callback_data="bc_buy:friend_15k",
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_star_invoice(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return
    code = (callback.data or "").split(":", 1)[1]
    product = STAR_PRODUCTS.get(code)
    if product is None:
        await callback.answer("Товар не найден.", show_alert=True)
        return
    await callback.bot.send_invoice(
        chat_id=callback.from_user.id,
        title=product["title"],
        description=product["description"],
        payload=f"british_club:{code}:{callback.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=product["title"], amount=product["stars"])],
    )
    await callback.answer("Счёт отправлен.")


async def pre_checkout_handler(query: PreCheckoutQuery) -> None:
    parts = query.invoice_payload.split(":")
    if len(parts) != 3 or parts[0] not in {"british_club", "british_club_bc"}:
        await query.answer(ok=False, error_message="Некорректный заказ.")
        return
    kind, code = parts[0], parts[1]
    try:
        owner_id = int(parts[2])
    except ValueError:
        await query.answer(ok=False, error_message="Некорректный заказ.")
        return
    if owner_id != query.from_user.id:
        await query.answer(ok=False, error_message="Этот счёт не предназначен для вашего аккаунта.")
        return

    if kind == "british_club_bc":
        if code == "friend_15k":
            if query.from_user.id not in FRIEND_BC_BUYER_IDS or query.currency != "XTR" or query.total_amount != FRIEND_BC_STARS:
                await query.answer(ok=False, error_message="Этот специальный счёт недоступен.")
                return
            await query.answer(ok=True)
            return
        package = BC_PACKAGES.get(code)
        if package is None or query.currency != "XTR" or query.total_amount != package["stars"]:
            await query.answer(ok=False, error_message="Сумма счёта не совпадает.")
            return
        assert pool is not None
        async with pool.acquire() as conn:
            accepted = await conn.fetchval(
                "SELECT star_terms_version >= $2 FROM users WHERE telegram_id=$1",
                query.from_user.id, CURRENT_SHOP_TERMS_VERSION,
            )
        if not accepted:
            await query.answer(ok=False, error_message="Сначала прими обновлённые условия магазина.")
            return
        await query.answer(ok=True)
        return

    product = STAR_PRODUCTS.get(code)
    if product is None or query.currency != "XTR" or query.total_amount != product["stars"]:
        await query.answer(ok=False, error_message="Сумма счёта не совпадает.")
        return
    assert pool is not None
    async with pool.acquire() as conn:
        accepted = await conn.fetchval(
            "SELECT star_terms_version >= $2 FROM users WHERE telegram_id=$1",
            query.from_user.id, CURRENT_SHOP_TERMS_VERSION,
        )
        already_owned = await conn.fetchval(
            "SELECT 1 FROM star_purchases WHERE user_id=$1 AND product_code=$2",
            query.from_user.id, code,
        ) if code != "premium_25d" else None
    if not accepted:
        await query.answer(ok=False, error_message="Сначала прими обновлённые условия магазина.")
        return
    if already_owned:
        await query.answer(ok=False, error_message="Этот товар у тебя уже есть.")
        return
    await query.answer(ok=True)


async def send_bc_invoice(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return
    code = (callback.data or "").split(":", 1)[1]
    if code == "friend_15k":
        if callback.from_user.id not in FRIEND_BC_BUYER_IDS:
            await callback.answer("Эта покупка доступна только приглашённому пользователю.", show_alert=True)
            return
        bc_amount = FRIEND_BC_AMOUNT
        stars_amount = FRIEND_BC_STARS
        title = "15 000 British Checks"
    else:
        package = BC_PACKAGES.get(code)
        if package is None:
            await callback.answer("Пакет не найден.", show_alert=True)
            return
        bc_amount = package["bc"]
        stars_amount = package["stars"]
        title = f"{package['bc']:,} British Checks".replace(",", " ")
    bc_label = f"{bc_amount:,} BC".replace(",", " ")
    await callback.bot.send_invoice(
        chat_id=callback.from_user.id,
        title=title,
        description="Специальное пополнение внутреннего баланса BRITISH CLUB." if code == "friend_15k" else "Пополнение внутреннего баланса BRITISH CLUB.",
        payload=f"british_club_bc:{code}:{callback.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=bc_label, amount=stars_amount)],
    )
    await callback.answer("Счёт на пополнение отправлен.")


async def successful_payment_handler(message: Message) -> None:
    payment = message.successful_payment
    if payment is None or message.from_user is None:
        return
    parts = payment.invoice_payload.split(":")
    if len(parts) != 3 or parts[0] not in {"british_club", "british_club_bc"}:
        return
    try:
        invoice_user_id = int(parts[2])
    except ValueError:
        return
    if invoice_user_id != message.from_user.id:
        log.error("Successful payment user does not match invoice owner")
        return
    code = parts[1]
    if parts[0] == "british_club_bc":
        if code == "friend_15k":
            if message.from_user.id not in FRIEND_BC_BUYER_IDS or payment.currency != "XTR" or payment.total_amount != FRIEND_BC_STARS:
                log.error("Unexpected friend BC top-up payment")
                return
            package = {"bc": FRIEND_BC_AMOUNT}
        else:
            package = BC_PACKAGES.get(code)
            if package is None or payment.currency != "XTR" or payment.total_amount != package["stars"]:
                log.error("Unexpected BC top-up payment payload or amount")
                return
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                inserted = await conn.fetchval("""
                    INSERT INTO bc_topups
                        (user_id, package_code, bc_amount, stars_amount, telegram_charge_id, currency)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (telegram_charge_id) DO NOTHING
                    RETURNING id
                """, message.from_user.id, code, package["bc"], payment.total_amount,
                     payment.telegram_payment_charge_id, payment.currency)
                if inserted:
                    await conn.execute(
                        "UPDATE users SET balance = balance + $1 WHERE telegram_id=$2",
                        package["bc"], message.from_user.id,
                    )
                    await conn.execute(
                        "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                        message.from_user.id, package["bc"], f"Покупка BC за {payment.total_amount} Stars",
                    )
        if inserted:
            confirmation_note = "Специальное пополнение для автора идеи." if code == "friend_15k" else "Пополнение сохранено в истории операций."
            await message.answer(
                f"✅ Оплата подтверждена! На баланс зачислено <b>{package['bc']:,} BC</b>.\n{confirmation_note}".replace(",", " ")
            )
        else:
            await message.answer("Этот платёж уже был учтён.")
        return
    product = STAR_PRODUCTS.get(code)
    if product is None or payment.currency != "XTR" or payment.total_amount != product["stars"]:
        log.error("Unexpected successful payment payload or amount")
        return
    assert pool is not None
    async with pool.acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval("""
                INSERT INTO star_purchases
                    (user_id, product_code, telegram_charge_id, total_amount, currency)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (telegram_charge_id) DO NOTHING
                RETURNING id
            """, message.from_user.id, code, payment.telegram_payment_charge_id,
                 payment.total_amount, payment.currency)
            if inserted and code == "premium_25d":
                await conn.execute("""
                    UPDATE users
                    SET balance = balance + 5000,
                        premium_until = GREATEST(COALESCE(premium_until, NOW()), NOW()) + INTERVAL '25 days'
                    WHERE telegram_id=$1
                """, message.from_user.id)
                await conn.execute(
                    "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, 5000, 'Премиум на 25 дней')",
                    message.from_user.id,
                )
    if inserted:
        extra = "\n👑 Премиум активирован на 25 дней! Начислено +5 000 BC." if code == "premium_25d" else ""
        await message.answer(
            f"✅ Оплата прошла! Приобретено: <b>{escape(product['title'])}</b>.{extra}\n"
            "Покупка сохранена в аккаунте BRITISH CLUB."
        )
    else:
        await message.answer("Этот платёж уже был учтён.")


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
    command_parts = message.text.strip().split(maxsplit=1)

    # Private BC transfer and message wizards.
    if message.chat.type == "private" and message.text.strip().lower().split("@")[0] in {"/send", "💸 перевести", "/note", "✉️ послание"}:
        assert pool is not None
        if await get_user(sender_id) is None:
            await message.answer("Сначала отправь /start.")
            return
        is_note = message.text.strip().lower().split("@")[0] in {"/note", "✉️ послание"}
        transfer_states[sender_id] = {"stage": "recipient", "kind": "note" if is_note else "transfer"}
        title = "✉️ <b>Новое послание</b>" if is_note else "💸 <b>Перевод BC</b>"
        await message.answer(f"{title}\nВведи клубный ID, @username или никнейм получателя.")
        return

    state = transfer_states.get(sender_id)
    if message.chat.type == "private" and state:
        if state.get("stage") == "recipient":
            query = message.text.strip().lstrip("@")
            if len(query) < 2:
                await message.answer("Введи хотя бы 2 символа, клубный ID или @username.")
                return
            assert pool is not None
            async with pool.acquire() as conn:
                if query.isdigit():
                    rows = await conn.fetch(
                        "SELECT telegram_id, club_id, display_name, username, nickname FROM users WHERE club_id=$1 OR telegram_id=$1 LIMIT 10",
                        int(query),
                    )
                else:
                    pattern = "%" + query.replace("%", "").replace("_", "\\_") + "%"
                    rows = await conn.fetch(
                        """SELECT telegram_id, club_id, display_name, username, nickname
                           FROM users
                           WHERE nickname ILIKE $1 OR username ILIKE $1 OR display_name ILIKE $1
                           ORDER BY (nickname ILIKE $2) DESC, display_name
                           LIMIT 10""",
                        pattern, query,
                    )
            rows = [row for row in rows if row["telegram_id"] != sender_id]
            if not rows:
                await message.answer("Никого не нашёл. Проверь ID или имя и попробуй ещё раз.")
                return
            buttons = []
            for row in rows:
                label = row["nickname"] or row["display_name"]
                if row["username"]:
                    label += " (@" + row["username"] + ")"
                label += f" · ID {row['club_id']}"
                buttons.append([InlineKeyboardButton(text=label[:60], callback_data=f"send_user:{row['telegram_id']}")])
            await message.answer("Выбери получателя:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
            return

        if state.get("stage") == "message_text":
            body = message.text.strip()
            if not body or len(body) > 1000:
                await message.answer("Послание должно содержать от 1 до 1000 символов.")
                return
            state["body"] = body
            state["stage"] = "note_mode"
            await message.answer(
                "Как показать отправителя?",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="👤 От моего имени", callback_data="note_mode:named")],
                    [InlineKeyboardButton(text="🕶 Анонимно", callback_data="note_mode:anonymous")],
                    [InlineKeyboardButton(text="Отмена", callback_data="note_mode:cancel")],
                ]),
            )
            return

        if state.get("stage") == "amount":
            if not message.text.strip().isdigit():
                await message.answer("Введи сумму целым числом, например 500.")
                return
            amount = int(message.text.strip())
            if not 1 <= amount <= 1_000_000_000:
                await message.answer("Сумма должна быть от 1 до 1 000 000 000 BC.")
                return
            state["amount"] = amount
            state["stage"] = "mode"
            await message.answer(
                f"Перевести <b>{amount:,} BC</b>. Как показать отправителя?".replace(",", " "),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="👤 От моего имени", callback_data="send_mode:named")],
                    [InlineKeyboardButton(text="🕶 Анонимно", callback_data="send_mode:anonymous")],
                    [InlineKeyboardButton(text="Отмена", callback_data="send_mode:cancel")],
                ]),
            )
            return

    # Persistent, globally unique in-bot nickname.
    if command_parts and command_parts[0].lower() in {"/nick", "ник", "никнейм"}:
        if len(command_parts) != 2:
            await message.answer("Установить никнейм: <code>/nick ВашНик</code>\nДлина: 3–20 символов, буквы, цифры и _.")
            return
        nickname = command_parts[1].strip()
        if not (3 <= len(nickname) <= 20 and nickname.replace("_", "").isalnum()):
            await message.answer("Никнейм должен быть длиной 3–20 символов и содержать только буквы, цифры или _.")
            return
        assert pool is not None
        try:
            async with pool.acquire() as conn:
                status = await conn.execute(
                    "UPDATE users SET nickname=$1 WHERE telegram_id=$2",
                    nickname, sender_id,
                )
        except asyncpg.UniqueViolationError:
            await message.answer("Этот никнейм уже занят. Придумай другой.")
            return
        if status.endswith(" 0"):
            await message.answer("Сначала открой бота командой /start.")
        else:
            await message.answer(f"✅ Твой никнейм: <b>{escape(nickname)}</b>. Он сохранён в профиле.")
        return

    # Owner-only grant: reply with «П 200» to credit the replied-to player.
    if sender_id in ADMIN_IDS and len(command_parts) == 2 and command_parts[0].lower() in {"п", "/п"} and command_parts[1].isdigit():
        target = message.reply_to_message.from_user if message.reply_to_message else None
        amount = int(command_parts[1])
        if target is None or target.is_bot:
            await message.answer("Для начисления BC ответь командой <code>П 200</code> на сообщение игрока.")
            return
        if target.id == sender_id:
            await message.answer("Нельзя начислить BC самому себе этой командой.")
            return
        if amount <= 0 or amount > 1_000_000_000:
            await message.answer("Сумма должна быть от 1 до 1 000 000 000 BC.")
            return
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO users (telegram_id, username, display_name)
                       VALUES ($1, $2, $3)
                       ON CONFLICT (telegram_id) DO UPDATE
                       SET username=COALESCE(EXCLUDED.username, users.username),
                           display_name=EXCLUDED.display_name""",
                    target.id, target.username, target.full_name[:100],
                )
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", amount, target.id)
                await conn.execute(
                    "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                    target.id, amount, f"Начисление владельцем {sender_id}",
                )
                new_balance = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1", target.id)
        await message.answer(f"✅ Начислено <b>{amount:,} BC</b> игроку <b>{escape(target.full_name)}</b>.\nНовый баланс: <b>{new_balance:,} BC</b>.".replace(",", " "))
        try:
            await message.bot.send_message(target.id, f"💷 Владелец начислил тебе <b>{amount:,} BC</b>.".replace(",", " "))
        except Exception:
            log.info("Could not notify credited user %s; they may not have started the bot", target.id)
        return

    if await handle_club_text(message, pool):
        return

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
        await message.answer("Для управления используй кнопку «Админ-панель» в меню.")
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
        [InlineKeyboardButton(text="🎁 Вывести подарок", callback_data="admin_gift_users")],
        [InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="admin_stats")],
    ])
    await message.answer(
        "🛡 <b>Панель владельца</b>\n"
        f"Пользователей: <b>{count}</b>\n"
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


async def show_roulette(callback: CallbackQuery) -> None:
    assert pool is not None
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT number, color FROM roulette_spins WHERE user_id=$1 ORDER BY id DESC LIMIT 10",
            callback.from_user.id,
        )
    symbols = {"red": "🔴", "black": "⚫", "blue": "🔵"}
    history = " · ".join(f"{symbols[row['color']]} {row['number']}" for row in rows) or "пока нет"
    selected = roulette_choices.get(callback.from_user.id)
    await callback.message.edit_text(
        "🎡 <b>Рулетка BRITISH CLUB</b>\n"
        "Выбери цвет, который выпадет.\n"
        "За победу начисляется +70 BC, за проигрыш списывается −100 BC.\n\n"
        f"Выбрано: <b>{symbols.get(selected, 'ничего')}</b>\n\n"
        f"<b>Последние результаты:</b>\n{history}",
        reply_markup=roulette_keyboard(selected),
    )
    await callback.answer()


async def spin_roulette(callback: CallbackQuery) -> None:
    if callback.message is None:
        await callback.answer()
        return
    user_id = callback.from_user.id
    selected = roulette_choices.get(user_id)
    if selected not in {"red", "black", "blue"}:
        await callback.answer("Сначала выбери цвет.", show_alert=True)
        return
    if user_id in roulette_spinning:
        await callback.answer("Колесо уже вращается.")
        return
    roulette_spinning.add(user_id)
    await callback.answer("Колесо вращается…")
    frames = ["🎡  ⚪⚫🔴🔵", "🎡  🔴🔵⚫🔴", "🎡  ⚫🔴🔵⚫", "🎡  🔵⚫🔴🔵"]
    try:
        for frame in frames:
            try:
                await callback.message.edit_text(
                    f"{frame}\n<b>Рулетка вращается…</b>",
                    reply_markup=roulette_keyboard(selected, spinning=True),
                )
            except Exception:
                pass
            await asyncio.sleep(0.35)
        number = random.randint(0, 36)
        if number == 0:
            color = "blue"
        else:
            red_numbers = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
            color = "red" if number in red_numbers else "black"
        labels = {"red": "🔴 Красное", "black": "⚫ Чёрное", "blue": "🔵 Синее"}
        symbols = {"red": "🔴", "black": "⚫", "blue": "🔵"}
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                balance_before = await conn.fetchval(
                    "SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", user_id
                )
                if balance_before is None:
                    roulette_choices.pop(user_id, None)
                    await callback.message.answer("Сначала отправь /start.")
                    return
                won = color == selected
                delta = 70 if won else -100
                if delta:
                    await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", delta, user_id)
                    reason = "Победа в рулетке" if won else "Проигрыш в рулетке"
                    await conn.execute(
                        "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1,$2,$3)",
                        user_id, delta, reason,
                    )
                await conn.execute(
                    "INSERT INTO roulette_spins (user_id, number, color) VALUES ($1,$2,$3)",
                    user_id, number, color,
                )
                balance_after = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1", user_id)
                rows = await conn.fetch(
                    "SELECT number, color FROM roulette_spins WHERE user_id=$1 ORDER BY id DESC LIMIT 10",
                    user_id,
                )
        history = " · ".join(f"{symbols[row['color']]} {row['number']}" for row in rows)
        outcome = f"🎉 Победа! Начислено +{delta} BC." if won else f"❌ Проигрыш. Списано {abs(delta)} BC."
        await callback.message.edit_text(
            "🎡 <b>Рулетка остановилась!</b>\n\n"
            f"Выпало: <b>{number} — {labels[color]}</b>\n"
            f"Твой выбор: <b>{labels[selected]}</b>\n"
            f"{outcome}\n"
            f"💷 Баланс: <b>{balance_after:,} BC</b>\n\n"
            f"<b>Последние результаты:</b>\n{history}".replace(",", " "),
            reply_markup=roulette_keyboard(),
        )
        roulette_choices.pop(user_id, None)
    finally:
        roulette_spinning.discard(user_id)



QUIZ_QUESTIONS = [
    ("Как называется столица Шотландии?", ["Глазго", "Эдинбург", "Абердин", "Данди"], "Эдинбург"),
    ("Какой город является столицей Уэльса?", ["Кардифф", "Суонси", "Ньюпорт", "Бангор"], "Кардифф"),
    ("Как называется валюта Великобритании?", ["Евро", "Доллар", "Фунт стерлингов", "Крона"], "Фунт стерлингов"),
    ("Какой цвет отсутствует на флаге Великобритании?", ["Красный", "Синий", "Зелёный", "Белый"], "Зелёный"),
    ("Как называется резиденция британского монарха в Лондоне?", ["Виндзорский замок", "Букингемский дворец", "Тауэр", "Вестминстер"], "Букингемский дворец"),
    ("Какая река протекает через Лондон?", ["Северн", "Темза", "Эйвон", "Мерси"], "Темза"),
    ("Какой город известен группой The Beatles?", ["Ливерпуль", "Бристоль", "Лидс", "Оксфорд"], "Ливерпуль"),
    ("Как называется британский парламент?", ["Конгресс", "Сейм", "Парламент", "Кортесы"], "Парламент"),
    ("В какой части Великобритании находится озеро Лох-Несс?", ["Англия", "Уэльс", "Шотландия", "Северная Ирландия"], "Шотландия"),
    ("Какой язык является основным в Великобритании?", ["Французский", "Английский", "Немецкий", "Испанский"], "Английский"),
    ("Как называется знаменитая часовая башня у Вестминстерского дворца?", ["Биг-Бен", "Лондонский глаз", "Тауэрский мост", "Осколок"], "Биг-Бен"),
    ("Какой город является столицей Северной Ирландии?", ["Корк", "Белфаст", "Дублин", "Лимерик"], "Белфаст"),
    ("Как называется пролив между Великобританией и Францией?", ["Ла-Манш", "Гибралтар", "Босфор", "Па-де-Кале"], "Ла-Манш"),
    ("Какой университет находится в городе Кембридж?", ["Оксфордский", "Кембриджский", "Эдинбургский", "Йельский"], "Кембриджский"),
    ("Как называется традиционный британский автобус?", ["Трамвай", "Даблдекер", "Метро", "Такси-кэб"], "Даблдекер"),
    ("Какой монарх связан с эпохой Тюдоров и шестью браками?", ["Елизавета I", "Генрих VIII", "Ричард III", "Яков I"], "Генрих VIII"),
    ("Как называется британская служба погоды?", ["NASA", "Met Office", "BBC Sport", "Royal Mail"], "Met Office"),
    ("Какой город дал название одному из старейших университетов Англии?", ["Оксфорд", "Йорк", "Бат", "Кентербери"], "Оксфорд"),
    ("Как называется национальный цветок Уэльса?", ["Роза", "Чертополох", "Нарцисс", "Клевер"], "Нарцисс"),
    ("Какой город является столицей Англии?", ["Лондон", "Бирмингем", "Ливерпуль", "Бристоль"], "Лондон"),
]

async def start_quiz(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    question, choices, correct_answer = random.choice(QUIZ_QUESTIONS)
    choices = list(choices)
    random.shuffle(choices)
    session_id = secrets.token_hex(6)
    assert pool is not None
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1", callback.from_user.id)
        if not exists:
            await callback.answer("Сначала отправь /start.", show_alert=True)
            return
        await conn.execute(
            "INSERT INTO quiz_sessions(id,user_id,question,correct_answer) VALUES($1,$2,$3,$4)",
            session_id, callback.from_user.id, question, str(choices.index(correct_answer)),
        )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=answer, callback_data=f"quiz_answer:{session_id}:{i}")]
        for i, answer in enumerate(choices)
    ])
    await callback.message.answer("🧠 <b>ВИКТОРИНА BRITISH CLUB</b>\n" + question, reply_markup=keyboard)
    await callback.answer("Вопрос загружен!")

async def answer_quiz(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer("Некорректный ответ.", show_alert=True)
        return
    session_id, choice = parts[1], int(parts[2])
    assert pool is not None
    async with pool.acquire() as conn:
        async with conn.transaction():
            session = await conn.fetchrow(
                "SELECT user_id,correct_answer,status FROM quiz_sessions WHERE id=$1 FOR UPDATE",
                session_id,
            )
            if not session or session["user_id"] != callback.from_user.id:
                await callback.answer("Этот вопрос предназначен другому игроку.", show_alert=True)
                return
            if session["status"] != "active":
                await callback.answer("Этот вопрос уже отвечен.", show_alert=True)
                return
            await conn.execute("UPDATE quiz_sessions SET status='answered' WHERE id=$1", session_id)
            correct = choice == int(session["correct_answer"])
            balance_before = await conn.fetchval(
                "SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", callback.from_user.id
            )
            if correct:
                delta = 70
            else:
                delta = -100
            if delta:
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", delta, callback.from_user.id)
                await conn.execute(
                    "INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,$3)",
                    callback.from_user.id, delta, "Верный ответ в викторине" if correct else "Неверный ответ в викторине",
                )
            balance = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1", callback.from_user.id)
    await callback.message.edit_reply_markup(reply_markup=None)
    result = f"✅ Верно! +{delta} BC." if correct else f"❌ Неверно. Списано {abs(delta)} BC."
    await callback.message.answer(f"{result}\n💷 Баланс: <b>{balance:,} BC</b>".replace(",", " "))
    await callback.answer("Правильно!" if correct else "Неверно.")

async def pick_user_callback(callback: CallbackQuery) -> None:
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    data = callback.data or ""
    try:
        target = int(data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("Не удалось определить пользователя.", show_alert=True)
        return
    credit_targets[callback.from_user.id] = target
    amounts = [100, 500, 1000, 5000, 10000]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"+{amount:,} BC".replace(",", " "), callback_data=f"credit_amount:{amount}")]
        for amount in amounts
    ])
    await callback.message.answer("Выбран пользователь. Теперь выбери сумму начисления:", reply_markup=keyboard)
    await callback.answer("Пользователь выбран")


async def callback_router(callback: CallbackQuery) -> None:
    data = callback.data or ""
    if data == "terms":
        await callback.message.answer(
            "📜 <b>Условия магазина BRITISH CLUB</b>\n"
            "Цифровые товары оплачиваются только Telegram Stars. Stars списываются с покупателя, "
            "платёж получает бот. Товары дают декоративные отметки в профиле, не имеют денежной "
            "стоимости и не обмениваются на BC. BC можно пополнять за Stars и тратить на цифровые покупки внутри клуба; BC не выводятся в деньги и не используются для ставок. Вопросы оплаты и возврата: /paysupport."
        )
        await callback.answer()
    elif data == "star_shop":
        await callback.message.edit_text(
            "⭐ <b>Магазин BRITISH CLUB</b>\n"
            "Выбери цифровое украшение профиля или пополни баланс BC:",
            reply_markup=star_shop_keyboard(callback.from_user.id),
        )
        await callback.answer()
    elif data == "star_terms_accept":
        assert pool is not None
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET star_terms_accepted_at=NOW(), star_terms_version=$2 WHERE telegram_id=$1",
                callback.from_user.id, CURRENT_SHOP_TERMS_VERSION,
            )
        await callback.message.answer(
            "⭐ <b>Магазин BRITISH CLUB</b>\nВыбери цифровое украшение профиля:",
            reply_markup=star_shop_keyboard(callback.from_user.id),
        )
        await callback.answer("Условия приняты.")
    elif data == "bc_shop":
        rows = [[InlineKeyboardButton(
            text=f"💷 {package['bc']:,} BC — ⭐ {package['stars']} Stars".replace(",", " "),
            callback_data=f"bc_buy:{code}",
        )] for code, package in BC_PACKAGES.items()]
        if callback.from_user.id in FRIEND_BC_BUYER_IDS:
            rows.append([InlineKeyboardButton(text="💷 15 000 BC — ⭐ 1 Star", callback_data="bc_buy:friend_15k")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад в магазин", callback_data="star_shop")])
        await callback.message.answer(
            "💷 <b>Пополнение British Checks</b>\nВыбери пакет. В крупных пакетах курс выгоднее:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()
    elif data.startswith("bc_buy:") or data.startswith("star_buy:"):
        assert pool is not None
        async with pool.acquire() as conn:
            accepted = await conn.fetchval(
                "SELECT star_terms_version >= $2 FROM users WHERE telegram_id=$1",
                callback.from_user.id, CURRENT_SHOP_TERMS_VERSION,
            )
        if not accepted:
            await callback.message.answer(
                "Перед покупкой прочитай условия магазина и подтверди согласие.",
                reply_markup=star_terms_keyboard(),
            )
            await callback.answer("Сначала подтверди условия магазина.", show_alert=True)
        elif data.startswith("bc_buy:"):
            await send_bc_invoice(callback)
        else:
            await send_star_invoice(callback)
    elif data == "check_subscription":
        subscribed = await is_channel_subscriber(callback.bot, callback.from_user.id)
        if subscribed:
            await callback.answer("✅ Подписка подтверждена! К ежедневному бонусу добавляется +100 BC.", show_alert=True)
        else:
            await callback.answer("Подписка пока не найдена. Подпишись на канал и нажми «Проверить» ещё раз.", show_alert=True)
    elif data == "games":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧠 Викторина", callback_data="game_quiz")],
            [InlineKeyboardButton(text="✂️ Камень, ножницы, бумага", callback_data="game_rps")],
            [InlineKeyboardButton(text="💣 Мины", callback_data="mines_start")],
            [InlineKeyboardButton(text="🗝 Три двери", callback_data="game_doors")],
            [InlineKeyboardButton(text="🎰 Однорукий бандит", callback_data="game_slots")],
            [InlineKeyboardButton(text="🎁 Сундук", callback_data="game_chest")],
            [InlineKeyboardButton(text="🏇 Скачки", callback_data="game_race")],
            [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
        ])
        keyboard.inline_keyboard.append([InlineKeyboardButton(text="🎡 Рулетка", callback_data="roulette")])
        keyboard.inline_keyboard.append([
            InlineKeyboardButton(text="💷 Баланс", callback_data="balance"),
            InlineKeyboardButton(text="⭐ Магазин", callback_data="star_shop"),
        ])
        await callback.message.edit_text("🎮 <b>Мини-игры</b>\nВыбери игру кнопкой:", reply_markup=keyboard)
        await callback.answer()
    elif data == "mines_start":
        await start_mines(callback, pool)
    elif data == "game_doors":
        await start_door_game(callback, pool)
    elif data.startswith("door:"):
        await pick_door(callback, pool)
    elif data == "bonus_claim":
        await claim_daily_bonus(callback, pool)
    elif data == "clans_help":
        await callback.message.answer("🗺 <b>Кланы BRITISH CLUB</b>\nСоздать: <code>/clan_create Название</code>\nСписок: /clans\nВступить: <code>/clan_join ID</code>\nПрофиль клана и казна: /clan\nБонус: /bonus\nПереводы: <code>П сумма ID</code> или ответом на сообщение: <code>П сумма</code>\nТвой ID: /id")
        await callback.answer()
    elif data.startswith("mine:"):
        await pick_mine(callback, pool)
    elif data == "game_quiz":
        await start_quiz(callback)
    elif data.startswith("quiz_answer:"):
        await answer_quiz(callback)
    elif data == "game_rps":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🪨 Камень", callback_data="rps_rock"),
             InlineKeyboardButton(text="📄 Бумага", callback_data="rps_paper"),
             InlineKeyboardButton(text="✂️ Ножницы", callback_data="rps_scissors")],
        ])
        await callback.message.answer("Выбери ход:", reply_markup=keyboard)
        await callback.answer()
    elif data.startswith("rps_"):
        choices = {"rps_rock": "Камень", "rps_paper": "Бумага", "rps_scissors": "Ножницы"}
        bot_choice = random.choice(list(choices))
        user_choice = data
        reward = 0
        if user_choice == bot_choice:
            result = "Ничья!"
            penalty = 0
        elif (user_choice, bot_choice) in {
            ("rps_rock", "rps_scissors"), ("rps_paper", "rps_rock"),
            ("rps_scissors", "rps_paper")
        }:
            result = "Ты выиграл раунд!"
            penalty = 0
            assert pool is not None
            async with pool.acquire() as conn:
                async with conn.transaction():
                    reward = 70
                    await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", reward, callback.from_user.id)
                    await conn.execute("INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, $2, 'Победа в Камень, ножницы, бумага')", callback.from_user.id, reward)
                    balance_after = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1", callback.from_user.id)
        else:
            result = "В этот раз победил бот."
            assert pool is not None
            async with pool.acquire() as conn:
                async with conn.transaction():
                    balance_before = await conn.fetchval(
                        "SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE",
                        callback.from_user.id,
                    )
                    if balance_before is None:
                        await callback.message.answer("Сначала отправь /start.")
                        await callback.answer()
                        return
                    penalty = 100
                    if penalty:
                        await conn.execute("UPDATE users SET balance=balance-$1 WHERE telegram_id=$2", penalty, callback.from_user.id)
                        await conn.execute(
                            "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                            callback.from_user.id, -penalty, "Проигрыш в мини-игре «Камень, ножницы, бумага»",
                        )
                    balance_after = balance_before - penalty
        if penalty:
            extra = f"\n❌ Списано {penalty} BC.\n💷 Баланс: <b>{balance_after:,} BC</b>".replace(",", " ")
        elif reward:
            extra = f"\n💷 Начислено +{reward} BC. Баланс: <b>{balance_after:,} BC</b>".replace(",", " ")
        else:
            extra = "\n💷 Ничья — баланс не изменился."
        await callback.message.answer(f"Ты: {choices[user_choice]}\nБот: {choices[bot_choice]}\n{result}{extra}")
        await callback.answer(f"−{penalty} BC" if penalty else (f"+{reward} BC" if reward else "Ничья"))
    elif data == "game_slots":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎰 Крутить барабаны", callback_data="slot_spin")],
            [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
        ])
        await callback.message.answer(
            "🎰 <b>ОДНОРУКИЙ БАНДИТ</b>\n"
            "Три одинаковых символа — победа (+70 BC). Любая другая комбинация — проигрыш (−100 BC).",
            reply_markup=keyboard,
        )
        await callback.answer()
    elif data == "slot_spin":
        symbols = ["🍒", "🍋", "🔔", "⭐", "7️⃣", "🍀"]
        result = [random.choice(symbols) for _ in range(3)]
        won = len(set(result)) == 1
        outcome = "Три одинаковых символа! Победа: +70 BC." if won else "Комбинация не совпала. Проигрыш: −100 BC."
        delta = 70 if won else -100
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                balance_before = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", callback.from_user.id)
                if balance_before is None:
                    await callback.answer("Сначала отправь /start.", show_alert=True)
                    return
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", delta, callback.from_user.id)
                await conn.execute("INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1,$2,$3)", callback.from_user.id, delta, "Победа в одноруком бандите" if won else "Проигрыш в одноруком бандите")
                balance_after = balance_before + delta
        await callback.message.answer(
            f"🎰 <b>{' | '.join(result)}</b>\n{outcome}\n💷 Баланс: <b>{balance_after:,} BC</b>".replace(",", " "),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Ещё раз", callback_data="slot_spin")],
                [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
            ]),
        )
        await callback.answer("Барабаны остановились.")
    elif data == "game_chest":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"🎁 Сундук {i}", callback_data=f"chest_open:{i}") for i in range(1, 4)],
            [InlineKeyboardButton(text=f"📦 Сундук {i}", callback_data=f"chest_open:{i}") for i in range(4, 6)],
            [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
        ])
        await callback.message.answer(
            "🎁 <b>ПЯТЬ СУНДУКОВ</b>\nНайди ценный предмет: победа (+70 BC). Пустой сундук — проигрыш (−100 BC).",
            reply_markup=keyboard,
        )
        await callback.answer()
    elif data.startswith("chest_open:"):
        try:
            chest_number = int(data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный сундук.", show_alert=True)
            return
        if chest_number not in range(1, 6):
            await callback.answer("Такого сундука нет.", show_alert=True)
            return
        contents = [
            "👑 Старинная корона",
            "💎 Сапфир из королевской сокровищницы",
            "🗝 Ключ от закрытого крыла дворца",
            "📜 Письмо с королевской печатью",
            "🪙 Старинная памятная монета",
            "🕸 Пустой сундук — только паутина!",
        ]
        found = random.choice(contents)
        won = found != "🕸 Пустой сундук — только паутина!"
        delta = 70 if won else -100
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                balance_before = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", callback.from_user.id)
                if balance_before is None:
                    await callback.answer("Сначала отправь /start.", show_alert=True)
                    return
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", delta, callback.from_user.id)
                await conn.execute("INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1,$2,$3)", callback.from_user.id, delta, "Победа в игре «Сундук»" if won else "Проигрыш в игре «Сундук»")
                balance_after = balance_before + delta
        result_text = "Победа: +70 BC." if won else "Пусто. Проигрыш: −100 BC."
        await callback.message.answer(
            f"🎁 Ты открыл сундук №{chest_number}.\nВнутри: <b>{found}</b>\n{result_text}\n💷 Баланс: <b>{balance_after:,} BC</b>".replace(",", " "),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎁 Выбрать другой сундук", callback_data="game_chest")],
                [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
            ]),
        )
        await callback.answer("Сундук открыт!")
    elif data == "game_race":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🐎 Гнедой", callback_data="race_pick:Гнедой"),
             InlineKeyboardButton(text="🏇 Вороной", callback_data="race_pick:Вороной")],
            [InlineKeyboardButton(text="🐴 Серый", callback_data="race_pick:Серый"),
             InlineKeyboardButton(text="🐎 Рыжий", callback_data="race_pick:Рыжий")],
            [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
        ])
        await callback.message.answer(
            "🏇 <b>СКАЧКИ</b>\nЕсли выбранная лошадь придёт первой — победа (+70 BC), иначе проигрыш (−100 BC).",
            reply_markup=keyboard,
        )
        await callback.answer()
    elif data.startswith("race_pick:"):
        horse = data.split(":", 1)[1]
        if horse not in {"Гнедой", "Вороной", "Серый", "Рыжий"}:
            await callback.answer("Неизвестный участник.", show_alert=True)
            return
        race_id = secrets.token_hex(3)
        race_picks[callback.from_user.id] = {"horse": horse, "race_id": race_id}
        await callback.message.answer(
            f"🏇 Ты выбрал: <b>{horse}</b>. Готов к старту?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏁 Начать заезд", callback_data=f"race_start:{race_id}")],
                [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
            ]),
        )
        await callback.answer("Участник выбран.")
    elif data.startswith("race_start:"):
        race_id = data.split(":", 1)[1]
        selection = race_picks.get(callback.from_user.id)
        if not selection or selection["race_id"] != race_id:
            await callback.answer("Сначала выбери участника заново.", show_alert=True)
            return
        horses = ["Гнедой", "Вороной", "Серый", "Рыжий"]
        random.shuffle(horses)
        winner = horses[0]
        order = " → ".join(horses)
        result = "🏆 Твоя лошадь победила!" if winner == selection["horse"] else f"🏁 Победитель: {winner}."
        race_picks.pop(callback.from_user.id, None)
        won = winner == selection["horse"]
        delta = 70 if won else -100
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                balance_before = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", callback.from_user.id)
                if balance_before is None:
                    await callback.answer("Сначала отправь /start.", show_alert=True)
                    return
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", delta, callback.from_user.id)
                await conn.execute("INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1,$2,$3)", callback.from_user.id, delta, "Победа в скачках" if won else "Проигрыш в скачках")
                balance_after = balance_before + delta
        payout_text = "Победа: +70 BC." if won else "Проигрыш: −100 BC."
        await callback.message.answer(
            f"🏇 <b>РЕЗУЛЬТАТ ЗАЕЗДА</b>\n{order}\n{result}\n{payout_text}\n💷 Баланс: <b>{balance_after:,} BC</b>".replace(",", " "),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Новый заезд", callback_data="game_race")],
                [InlineKeyboardButton(text="⬅️ К играм", callback_data="games")],
            ]),
        )
        await callback.answer("Заезд завершён.")
    elif data == "roulette":
        await show_roulette(callback)
    elif data.startswith("roulette_pick:"):
        selected = data.split(":", 1)[1]
        if selected not in {"red", "black", "blue"}:
            await callback.answer("Неизвестный цвет.", show_alert=True)
            return
        roulette_choices[callback.from_user.id] = selected
        symbols = {"red": "🔴 Красное", "black": "⚫ Чёрное", "blue": "🔵 Синее"}
        await callback.message.edit_reply_markup(reply_markup=roulette_keyboard(selected))
        await callback.answer(f"Выбрано: {symbols[selected]}")
    elif data == "roulette_spin":
        await spin_roulette(callback)
    elif data == "home":
        await callback.message.edit_text("🇬🇧 <b>BRITISH CLUB</b>\nВыбери нужный раздел:", reply_markup=main_menu(callback.from_user.id))
        await callback.answer()
    elif data == "open_admin":
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        assert pool is not None
        async with pool.acquire() as conn:
            count = await conn.fetchval("SELECT COUNT(*) FROM users")
            total = await conn.fetchval("SELECT COALESCE(SUM(balance), 0) FROM users")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👥 Список пользователей", callback_data="admin_users")],
            [InlineKeyboardButton(text="💷 Начислить чеки", callback_data="admin_credit_users")],
            [InlineKeyboardButton(text="📜 История транзакций", callback_data="admin_transactions:0")],
            [InlineKeyboardButton(text="🎁 Вывести подарок", callback_data="admin_gift_users")],
            [InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="admin_stats")],
        ])
        await callback.message.answer(
            "🛡 <b>Панель владельца</b>\n"
            f"Пользователей: <b>{count}</b>\n"
            f"Всего BC: <b>{total:,}</b>",
            reply_markup=keyboard,
        )
        await callback.answer()
    elif data == "admin_gift_users":
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        assert pool is not None
        async with pool.acquire() as conn:
            users = await conn.fetch("SELECT telegram_id, display_name FROM users ORDER BY created_at DESC LIMIT 20")
        buttons = [[InlineKeyboardButton(
            text=f"{row['display_name'][:24]} · {row['telegram_id']}",
            callback_data=f"gift_user:{row['telegram_id']}"
        )] for row in users]
        if not buttons:
            await callback.message.answer("Пока нет зарегистрированных пользователей.")
        else:
            await callback.message.answer("🎁 <b>Вывод подарка</b>\nВыбери получателя:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        await callback.answer()
    elif data.startswith("gift_user:"):
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        try:
            target = int(data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный пользователь.", show_alert=True)
            return
        assert pool is not None
        async with pool.acquire() as conn:
            user = await conn.fetchrow("SELECT telegram_id, display_name FROM users WHERE telegram_id=$1", target)
        if user is None:
            await callback.answer("Пользователь не найден.", show_alert=True)
            return
        try:
            available = await callback.bot.get_available_gifts()
            gifts = list(available.gifts)
        except Exception:
            log.exception("Could not load Telegram gifts")
            await callback.answer("Не удалось получить список подарков Telegram.", show_alert=True)
            return
        if not gifts:
            await callback.answer("Сейчас Telegram не предлагает доступных подарков.", show_alert=True)
            return
        gift_targets[callback.from_user.id] = target
        gift_catalogs[callback.from_user.id] = gifts
        rows = []
        for index, gift in enumerate(gifts[:30]):
            stars = getattr(gift, "star_count", 0)
            remaining = getattr(gift, "remaining_count", None)
            total = getattr(gift, "total_count", None)
            stock = f" · осталось {remaining}/{total}" if remaining is not None and total is not None else ""
            gift_name = telegram_gift_label(gift)
            rows.append([InlineKeyboardButton(
                text=f"{gift_name} · {stars} ⭐{stock}"[:64],
                callback_data=f"gift_pick:{index}"
            )])
        await callback.message.answer(
            f"Получатель: <b>{escape(user['display_name'])}</b> (<code>{target}</code>)\n"
            "Выбери подарок. Stars будут списаны с баланса самого бота.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()
    elif data.startswith("gift_pick:"):
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        gifts = gift_catalogs.get(callback.from_user.id)
        target = gift_targets.get(callback.from_user.id)
        try:
            index = int(data.split(":", 1)[1])
            gift = gifts[index] if gifts is not None else None
        except (ValueError, IndexError):
            gift = None
        if target is None or gift is None:
            await callback.answer("Сначала выбери получателя и подарок заново.", show_alert=True)
            return
        gift_id = getattr(gift, "id", None)
        if not gift_id:
            await callback.answer("Telegram вернул некорректный подарок.", show_alert=True)
            return
        stars = getattr(gift, "star_count", 0)
        try:
            await callback.bot.send_gift(user_id=target, gift_id=gift_id)
        except Exception:
            log.exception("Could not send Telegram gift to %s", target)
            await callback.message.answer("❌ Telegram не принял отправку. Проверь баланс Stars бота и доступность подарка.")
            await callback.answer("Подарок не отправлен.", show_alert=True)
            return
        gift_targets.pop(callback.from_user.id, None)
        gift_catalogs.pop(callback.from_user.id, None)
        gift_name = telegram_gift_label(gift)
        await callback.message.answer(
            f"✅ Подарок отправлен: <b>{escape(gift_name)}</b>.\n"
            f"Получатель: <code>{target}</code>.\n"
            f"Стоимость по каталогу: <b>{stars} ⭐</b>. Списан баланс Stars бота."
        )
        await callback.answer("Подарок отправлен")
    elif data.startswith("admin_transactions:"):
        if callback.from_user.id not in ADMIN_IDS:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        try:
            offset = max(0, int(data.split(":", 1)[1]))
        except ValueError:
            await callback.answer("Некорректная страница.", show_alert=True)
            return
        assert pool is not None
        page_size = 15
        async with pool.acquire() as conn:
            total = await conn.fetchval("SELECT COUNT(*) FROM wallet_transactions")
            rows = await conn.fetch(
                """
                SELECT wt.id, wt.user_id, u.display_name, wt.amount, wt.reason, wt.created_at
                FROM wallet_transactions wt
                LEFT JOIN users u ON u.telegram_id = wt.user_id
                ORDER BY wt.created_at DESC, wt.id DESC
                LIMIT $1 OFFSET $2
                """,
                page_size, offset,
            )
        if not rows:
            await callback.message.answer("📜 История транзакций пока пуста.")
            await callback.answer()
            return
        lines = []
        for row in rows:
            created = row["created_at"].strftime("%d.%m.%Y %H:%M")
            name = (row["display_name"] or "Удалённый пользователь").replace("\n", " ")[:22]
            sign = "+" if row["amount"] > 0 else ""
            reason = (row["reason"] or "").replace("\n", " ")[:55]
            lines.append(
                f"#{row['id']} | {created} | {name} ({row['user_id']}) | "
                f"{sign}{row['amount']} BC | {reason}"
            )
        text_block = "\n".join(lines)
        message_text = (
            f"📜 <b>История транзакций — все пользователи</b>\n"
            f"Операций в базе: <b>{total}</b> · Показано: {offset + 1}–{offset + len(rows)}\n"
            f"<pre>{escape(text_block)}</pre>\n"
            "<i>Скопируй весь блок одним нажатием на него.</i>"
        )
        nav = []
        if offset > 0:
            nav.append(InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"admin_transactions:{max(0, offset - page_size)}"
            ))
        if offset + page_size < total:
            nav.append(InlineKeyboardButton(
                text="Далее ➡️",
                callback_data=f"admin_transactions:{offset + page_size}"
            ))
        keyboard = InlineKeyboardMarkup(inline_keyboard=[nav]) if nav else None
        await callback.message.answer(message_text, reply_markup=keyboard)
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
            "🛡 <b>Статистика BRITISH CLUB</b>\n"
            f"Пользователей: <b>{count}</b>\n"
            f"Всего BC: <b>{total:,}</b>".replace(",", " ")
        )
        await callback.answer()
    elif callback.data == "balance":
        user = await get_user(callback.from_user.id)
        if user:
            await callback.message.edit_text(
                f"💷 <b>Твой баланс</b>\n{user['balance']:,} BC".replace(",", " "),
                reply_markup=section_keyboard(),
            )
        await callback.answer()
    elif callback.data == "profile":
        user = await get_user(callback.from_user.id)
        if user:
            perks = await get_owned_perks(callback.from_user.id)
            perks_text = ", ".join(escape(item) for item in perks) if perks else "пока нет"
            await callback.message.answer(
                f"👤 {escape(user['display_name'])}\n"
                f"Клубный ID: <code>{user['club_id']}</code>\n"
                f"Telegram ID: <code>{user['telegram_id']}</code>\n"
                f"Баланс: <b>{user['balance']:,} BC</b>\n"
                f"Покупки ⭐: {perks_text}".replace(",", " ")
            )
        await callback.answer()


async def telegram_webhook(request: web.Request) -> web.Response:
    secret = WEBHOOK_SECRET
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(secret, supplied):
        log.warning("Rejected Telegram webhook request: secret token mismatch")
        raise web.HTTPUnauthorized()
    bot: Bot = request.app["bot"]
    dp: Dispatcher = request.app["dispatcher"]
    payload = {}
    try:
        payload = await request.json()
        update = Update.model_validate(payload, context={"bot": bot})
        await dp.feed_update(bot, update)
    except Exception:
        log.exception("Failed to process Telegram webhook update; asking Telegram to retry")
        # A 5xx response tells Telegram that processing failed. Returning 200
        # here would silently discard the update and make the bot appear unresponsive.
        return web.Response(status=503, text="temporary processing failure")
    return web.Response(text="ok")


async def send_transfer_callback(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        await callback.answer()
        return
    sender_id = callback.from_user.id
    data = callback.data

    if data in {"send_begin", "note_begin"}:
        is_note = data == "note_begin"
        assert pool is not None
        if await get_user(sender_id) is None:
            await callback.answer("Сначала отправь /start.", show_alert=True)
            return
        transfer_states[sender_id] = {"stage": "recipient", "kind": "note" if is_note else "transfer"}
        title = "✉️ <b>Новое послание</b>" if is_note else "💸 <b>Перевод BC</b>"
        await callback.message.answer(f"{title}\nВведи клубный ID, @username или никнейм получателя.")
        await callback.answer()
        return

    if data.startswith("send_user:"):
        try:
            target_id = int(data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный получатель.", show_alert=True)
            return
        if target_id == sender_id:
            await callback.answer("Нельзя переводить самому себе.", show_alert=True)
            return
        state = transfer_states.get(sender_id)
        if not state or state.get("stage") != "recipient":
            await callback.answer("Начни перевод заново: /send", show_alert=True)
            return
        state["target_id"] = target_id
        if state.get("kind") == "note":
            state["stage"] = "message_text"
            await callback.message.answer("Напиши послание получателю (до 1000 символов):")
        else:
            state["stage"] = "amount"
            await callback.message.answer("Введи сумму BC, которую хочешь перевести:")
        await callback.answer("Получатель выбран")
        return

    if data.startswith("note_mode:"):
        mode = data.split(":", 1)[1]
        state = transfer_states.get(sender_id)
        if mode == "cancel":
            transfer_states.pop(sender_id, None)
            await callback.message.edit_text("Послание отменено.")
            await callback.answer()
            return
        if mode not in {"named", "anonymous"} or not state or state.get("stage") != "note_mode":
            await callback.answer("Начни отправку заново: /note", show_alert=True)
            return
        target_id = int(state["target_id"])
        body = str(state.get("body", "")).strip()
        sender = await get_user(sender_id)
        if not body or len(body) > 1000 or sender is None or await get_user(target_id) is None:
            transfer_states.pop(sender_id, None)
            await callback.message.edit_text("Послание не отправлено: проверь данные и начни заново.")
            await callback.answer()
            return
        note = "✉️ <b>Тебе пришло послание в BRITISH CLUB</b>\n\n"
        if mode == "named":
            note += f"От: <b>{escape(sender['display_name'])}</b>\n\n"
        else:
            note += "Отправитель скрыл своё имя.\n\n"
        note += escape(body)
        try:
            await callback.bot.send_message(target_id, note)
        except Exception:
            log.exception("Could not deliver private message to %s", target_id)
            await callback.message.edit_text("Не удалось доставить послание. Возможно, получатель ещё не запускал бота.")
            transfer_states.pop(sender_id, None)
            await callback.answer()
            return
        transfer_states.pop(sender_id, None)
        await callback.message.edit_text("✅ Послание доставлено пользователю.")
        await callback.answer("Послание отправлено")
        return

    if data.startswith("send_mode:"):
        mode = data.split(":", 1)[1]
        state = transfer_states.get(sender_id)
        if mode == "cancel":
            transfer_states.pop(sender_id, None)
            await callback.message.edit_text("Перевод отменён.")
            await callback.answer()
            return
        if mode not in {"named", "anonymous"} or not state or state.get("stage") != "mode":
            await callback.answer("Начни перевод заново: /send", show_alert=True)
            return
        amount = int(state["amount"])
        target_id = int(state["target_id"])
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                locked = await conn.fetch(
                    "SELECT telegram_id, balance, display_name FROM users WHERE telegram_id = ANY($1::BIGINT[]) ORDER BY telegram_id FOR UPDATE",
                    [sender_id, target_id],
                )
                users = {row["telegram_id"]: row for row in locked}
                sender = users.get(sender_id)
                receiver = users.get(target_id)
                if not sender or not receiver:
                    transfer_states.pop(sender_id, None)
                    await callback.message.edit_text("Перевод не выполнен: пользователь не найден.")
                    await callback.answer()
                    return
                if sender["balance"] < amount:
                    transfer_states.pop(sender_id, None)
                    await callback.message.edit_text(f"Недостаточно BC. Баланс: {sender['balance']:,} BC.".replace(",", " "))
                    await callback.answer()
                    return
                await conn.execute("UPDATE users SET balance=balance-$1 WHERE telegram_id=$2", amount, sender_id)
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", amount, target_id)
                sender_label = sender["display_name"] if mode == "named" else "Анонимный отправитель"
                await conn.execute(
                    "INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,$3)",
                    sender_id, -amount, f"Перевод пользователю {target_id}" + (" (анонимный)" if mode == "anonymous" else ""),
                )
                await conn.execute(
                    "INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,$3)",
                    target_id, amount, f"Перевод от пользователя {sender_id}" + (" (анонимный)" if mode == "anonymous" else ""),
                )
                new_balance = sender["balance"] - amount
                receiver_name = receiver["display_name"]
        transfer_states.pop(sender_id, None)
        await callback.message.edit_text(
            f"✅ Перевод выполнен: <b>{amount:,} BC</b> пользователю <b>{escape(receiver_name)}</b>.\n"
            f"Остаток: <b>{new_balance:,} BC</b>.".replace(",", " ")
        )
        try:
            note = f"💳 Тебе перевели <b>{amount:,} BC</b> в BRITISH CLUB."
            if mode == "named":
                note += f"\nОтправитель: <b>{escape(sender_label)}</b>."
            else:
                note += "\nОтправитель скрыл своё имя."
            await callback.bot.send_message(target_id, note)
        except Exception:
            log.info("Could not notify BC transfer recipient %s", target_id)
        await callback.answer("Перевод выполнен")
        return


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "service": "BRITISH CLUB"})


async def initialize_database_with_retry(attempts: int = 8) -> None:
    global pool
    for attempt in range(1, attempts + 1):
        try:
            await init_db()
            log.info("Database initialized")
            return
        except Exception:
            log.exception("Database startup attempt %s/%s failed", attempt, attempts)
            if pool is not None:
                try:
                    await pool.close()
                except Exception:
                    log.exception("Could not close failed database pool")
                pool = None
            if attempt == attempts:
                raise
            delay = min(2 ** (attempt - 1), 30)
            log.warning("Retrying database startup in %s seconds", delay)
            await asyncio.sleep(delay)


async def on_startup(app: web.Application) -> None:
    await initialize_database_with_retry()
    bot: Bot = app["bot"]

    async def configure_telegram() -> None:
        commands = [
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="help", description="Список команд"),
            BotCommand(command="commands", description="Все команды клуба"),
            BotCommand(command="balance", description="Мой баланс"),
            BotCommand(command="transfer", description="Перевести BC: /transfer сумма ID"),
            BotCommand(command="send", description="Перевести BC через выбор игрока"),
            BotCommand(command="profile", description="Мой профиль"),
            BotCommand(command="bonus", description="Ежедневный бонус"),
            BotCommand(command="id", description="Мой клубный ID"),
            BotCommand(command="clans", description="Список кланов"),
            BotCommand(command="clan", description="Мой клан"),
        ]
        await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
        await bot.set_my_commands(commands, scope=BotCommandScopeAllGroupChats())
        base_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        if not base_url or not WEBHOOK_SECRET:
            raise RuntimeError("RENDER_EXTERNAL_URL or WEBHOOK_SECRET is missing")
        await bot.set_webhook(
            url=f"{base_url}/telegram/webhook",
            secret_token=WEBHOOK_SECRET,
            allowed_updates=app["dispatcher"].resolve_used_update_types(),
            drop_pending_updates=False,
            max_connections=40,
        )

    for attempt in range(1, 9):
        try:
            await configure_telegram()
            log.info("Telegram webhook configured")
            return
        except Exception:
            log.exception("Telegram startup attempt %s/8 failed", attempt)
            if attempt == 8:
                raise
            delay = min(2 ** (attempt - 1), 30)
            log.warning("Retrying Telegram setup in %s seconds", delay)
            await asyncio.sleep(delay)


async def on_cleanup(app: web.Application) -> None:
    bot: Bot = app["bot"]
    await bot.session.close()
    if pool:
        await pool.close()


def main() -> None:
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.register(start_handler, CommandStart())
    dp.message.register(keepalive_handler, Command("keepalive"))
    dp.message.register(balance_handler, Command("balance"))
    dp.message.register(profile_handler, Command("profile"))
    dp.message.register(admin_handler, Command("admin"))
    dp.message.register(credit_handler, Command("credit"))
    dp.message.register(support_prompt, Command("support"))
    dp.message.register(support_prompt, Command("paysupport"))
    dp.message.register(terms_handler, Command("terms"))
    dp.callback_query.register(support_callback, F.data == "support")
    dp.callback_query.register(admin_reply_callback, F.data.startswith("reply:"))
    dp.callback_query.register(pick_user_callback, F.data.startswith("pick_user:"))
    dp.callback_query.register(send_transfer_callback, F.data.in_({"send_begin", "note_begin"}) | F.data.startswith("send_user:") | F.data.startswith("send_mode:") | F.data.startswith("note_mode:"))
    dp.callback_query.register(callback_router, F.data.in_({"open_admin", "balance", "profile", "games", "game_doors", "clans_help", "bonus_claim", "check_subscription", "game_quiz", "game_rps", "home", "roulette", "roulette_spin", "admin_users", "admin_credit_users", "admin_gift_users", "admin_stats", "star_shop", "star_terms_accept", "terms", "mines_start", "bc_shop", "game_slots", "game_chest", "game_race"}) | F.data.startswith("slot_spin") | F.data.startswith("chest_open:") | F.data.startswith("race_pick:") | F.data.startswith("race_start:") | F.data.startswith("quiz_answer:") | F.data.startswith("roulette_pick:") | F.data.startswith("mine:") | F.data.startswith("door:") | F.data.startswith("star_buy:") | F.data.startswith("bc_buy:") | F.data.startswith("rps_") | F.data.startswith("pick_user:") | F.data.startswith("credit_amount:") | F.data.startswith("gift_user:") | F.data.startswith("gift_pick:"))
    dp.message.register(successful_payment_handler, F.successful_payment)
    dp.pre_checkout_query.register(pre_checkout_handler)
    dp.message.register(text_router, F.text)

    app = web.Application()
    app["bot"] = bot
    app["dispatcher"] = dp
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_post("/telegram/webhook", telegram_webhook)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    log.info("BRITISH CLUB webhook server is starting")
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))


if __name__ == "__main__":
    main()

# Trigger Render auto-deploy for the latest BRITISH CLUB roulette update.
