import random
import re
import secrets
from datetime import date
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from subscription_bonus import channel_bonus


def _fmt(value: int) -> str:
    return f"{value:,}".replace(",", " ")


async def handle_club_text(message: Message, pool) -> bool:
    if not message.from_user or not message.text:
        return False
    raw = re.sub(r"^(/[^@\s]+)@[\w_]+", r"\1", message.text.strip())
    text = raw.lower()

    if text in {"/", "/help", "/commands", "команды", "помощь"}:
        await message.answer(
            "🇬🇧 <b>BRITISH CLUB — команды группы</b>\n\n"
            "💷 <b>Баланс:</b> <code>Б</code> или <code>/balance</code> — показать свой баланс публично.\n"
            "💸 <b>Перевод:</b> ответь на сообщение получателя командой <code>П 100</code> "
            "или укажи его клубный ID: <code>П 100 12345</code> или <code>/transfer 100 12345</code>.\n"
            "🪪 <b>Мой ID:</b> <code>/id</code>.\n"
            "👤 <b>Никнейм:</b> <code>/nick ВашНик</code> — уникальный ник в клубе.\\n"
            "🛡 <b>Начисление владельцем:</b> ответ на сообщение командой <code>П 200</code>.\\n"
            "🎁 <b>Бонус:</b> <code>/bonus</code> — ежедневный бонус.\n"
            "🗺 <b>Кланы:</b> <code>/clans</code>, <code>/clan</code>, "
            "<code>/clan_create НАЗВАНИЕ</code>, <code>/clan_join ID</code>, "
            "<code>/clan_deposit СУММА</code>, <code>/clan_withdraw СУММА</code>, <code>/clan_leave</code>.\n\n"
            "🎮 Игры, магазин, профиль и остальные функции доступны через <code>/start</code> в личном чате с ботом.\n"
            "Команды можно вызвать и через меню Telegram, нажав «/»."
        )
        return True
    sender_id = message.from_user.id

    if text in {"/bonus", "бонус", "🎁 бонус"}:
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT balance, last_daily_bonus, premium_until > NOW() AS is_premium FROM users WHERE telegram_id=$1 FOR UPDATE",
                    sender_id,
                )
                if row is None:
                    await message.answer("Сначала запусти бота командой /start в личных сообщениях.")
                    return True
                today = date.today()
                if row["last_daily_bonus"] == today:
                    await message.answer("🎁 Ты уже забрал сегодняшний бонус. Возвращайся завтра!")
                    return True
                reward = (1500 if row["is_premium"] else 500) + await channel_bonus(message.bot, sender_id)
                await conn.execute(
                    "UPDATE users SET balance=balance+$1, last_daily_bonus=$2 WHERE telegram_id=$3",
                    reward, today, sender_id,
                )
                await conn.execute(
                    "INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1,$2,'Ежедневный бонус')",
                    sender_id, reward,
                )
                balance = row["balance"] + reward
        await message.answer(f"🎁 Ежедневный бонус получен: <b>+{_fmt(reward)} BC</b>!\n💷 Баланс: <b>{_fmt(balance)} BC</b>")
        return True

    if text in {"/id", "мой id", "айди"}:
        async with pool.acquire() as conn:
            club_id = await conn.fetchval("SELECT club_id FROM users WHERE telegram_id=$1", sender_id)
        if club_id is None:
            await message.answer("Сначала запусти бота командой /start в личных сообщениях.")
        else:
            await message.answer(f"🪪 Твой уникальный ID BRITISH CLUB: <code>{club_id}</code>\nПередавай его друзьям для переводов.")
        return True

    if text in {"б", "/б", "баланс", "/баланс"}:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT balance, display_name FROM users WHERE telegram_id=$1",
                sender_id,
            )
        if row is None:
            await message.answer("Сначала открой бота в личных сообщениях и отправь /start.")
        else:
            await message.answer(
                f"💷 Баланс {row['display_name']}: <b>{_fmt(row['balance'])} BC</b>"
            )
        return True

    transfer = re.fullmatch(r"(?:/)?(?:п|перевод|transfer)\s+(\d+)(?:\s+(\d+))?", text)
    if transfer:
        amount = int(transfer.group(1))
        target_club_id = int(transfer.group(2)) if transfer.group(2) else None
        if target_club_id is None and message.reply_to_message and message.reply_to_message.from_user:
            target_telegram_id = message.reply_to_message.from_user.id
        elif target_club_id is not None:
            target_telegram_id = None
        else:
            await message.answer("Формат: <code>П 100 12345</code> или ответь на сообщение пользователя командой <code>П 100</code>. Узнать свой ID: /id.")
            return True
        if amount <= 0 or amount > 1_000_000_000:
            await message.answer("Сумма должна быть от 1 до 1 000 000 000 BC.")
            return True
        async with pool.acquire() as conn:
            async with conn.transaction():
                sender = await conn.fetchrow("SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", sender_id)
                if sender is None:
                    await message.answer("Сначала запусти бота командой /start в личных сообщениях.")
                    return True
                if target_club_id is not None:
                    target_telegram_id = await conn.fetchval("SELECT telegram_id FROM users WHERE club_id=$1", target_club_id)
                if target_telegram_id is None:
                    await message.answer("Получатель не найден. Проверь клубный ID.")
                    return True
                if target_telegram_id == sender_id:
                    await message.answer("Нельзя переводить BC самому себе.")
                    return True
                receiver = await conn.fetchrow("SELECT telegram_id FROM users WHERE telegram_id=$1 FOR UPDATE", target_telegram_id)
                if receiver is None:
                    await message.answer("Получатель ещё не зарегистрирован в BRITISH CLUB.")
                    return True
                if sender["balance"] < amount:
                    await message.answer(f"Недостаточно BC. Твой баланс: {_fmt(sender['balance'])} BC.")
                    return True
                await conn.execute("UPDATE users SET balance=balance-$1 WHERE telegram_id=$2", amount, sender_id)
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", amount, target_telegram_id)
                await conn.execute("INSERT INTO wallet_transactions (user_id,amount,reason) VALUES ($1,$2,$3)", sender_id, -amount, f"Перевод пользователю {target_telegram_id}")
                await conn.execute("INSERT INTO wallet_transactions (user_id,amount,reason) VALUES ($1,$2,$3)", target_telegram_id, amount, f"Перевод от пользователя {sender_id}")
                new_balance = sender["balance"] - amount
                receiver_name = await conn.fetchval("SELECT display_name FROM users WHERE telegram_id=$1", target_telegram_id)
        await message.answer(f"✅ Перевод выполнен: <b>{_fmt(amount)} BC</b> пользователю <b>{receiver_name}</b>.\nОстаток: <b>{_fmt(new_balance)} BC</b>.")
        try:
            await message.bot.send_message(target_telegram_id, f"💳 Тебе перевели <b>{_fmt(amount)} BC</b> в BRITISH CLUB.")
        except Exception:
            pass
        return True

    if text == "/clan" or text == "клан":
        async with pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT c.id,c.name,c.treasury,c.leader_id,COUNT(m.user_id) AS members
                FROM clan_members m JOIN clans c ON c.id=m.clan_id
                WHERE m.user_id=$1 GROUP BY c.id
            """, sender_id)
        if not row:
            await message.answer("🗺 Ты пока не состоишь в клане.\nСоздать: <code>/clan_create Название</code>\nВступить: <code>/clan_join ID</code>\nСписок: /clans")
        else:
            role = "👑 Лидер" if row["leader_id"] == sender_id else "Участник"
            await message.answer(f"🗺 <b>{row['name']}</b> (клан №{row['id']})\n{role}\n👥 Участников: {row['members']}\n🏦 Казна: <b>{_fmt(row['treasury'])} BC</b>\nПополнить: <code>/clan_deposit 100</code>\nВывести лидеру: <code>/clan_withdraw 100</code>\nПокинуть: /clan_leave")
        return True

    if text.startswith("/clan_create "):
        name = raw.split(maxsplit=1)[1].strip()[:40]
        if len(name) < 3:
            await message.answer("Название клана должно содержать хотя бы 3 символа.")
            return True
        async with pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchval("SELECT 1 FROM clan_members WHERE user_id=$1", sender_id)
                if existing:
                    await message.answer("Сначала покинь текущий клан.")
                    return True
                clan_id = await conn.fetchval("INSERT INTO clans(name,leader_id) VALUES($1,$2) RETURNING id", name, sender_id)
                await conn.execute("INSERT INTO clan_members(clan_id,user_id,role) VALUES($1,$2,'leader')", clan_id, sender_id)
        await message.answer(f"👑 Клан <b>{name}</b> создан! Его ID: <code>{clan_id}</code>. Приглашай участников командой /clan_join {clan_id}.")
        return True

    if text.startswith("/clan_join "):
        try:
            clan_id = int(raw.split(maxsplit=1)[1])
        except (ValueError, IndexError):
            await message.answer("Формат: /clan_join ID")
            return True
        async with pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchval("SELECT 1 FROM clan_members WHERE user_id=$1", sender_id)
                clan = await conn.fetchrow("SELECT id,name FROM clans WHERE id=$1 FOR UPDATE", clan_id)
                if existing:
                    await message.answer("Ты уже состоишь в клане. Сначала используй /clan_leave.")
                    return True
                if not clan:
                    await message.answer("Клан с таким ID не найден.")
                    return True
                await conn.execute("INSERT INTO clan_members(clan_id,user_id,role) VALUES($1,$2,'member')", clan_id, sender_id)
        await message.answer(f"✅ Ты вступил в клан <b>{clan['name']}</b>.")
        return True

    if text in {"/clans", "кланы"}:
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT c.id,c.name,c.treasury,COUNT(m.user_id) AS members FROM clans c LEFT JOIN clan_members m ON m.clan_id=c.id GROUP BY c.id ORDER BY members DESC,c.id LIMIT 15")
        if not rows:
            await message.answer("Пока нет созданных кланов.")
        else:
            lines = [f"№{r['id']} · <b>{r['name']}</b> · 👥 {r['members']} · 🏦 {_fmt(r['treasury'])} BC" for r in rows]
            await message.answer("🗺 <b>Кланы BRITISH CLUB</b>\n" + "\n".join(lines) + "\n\nВступить: /clan_join ID")
        return True

    clan_money = re.fullmatch(r"/clan_(deposit|withdraw)\s+(\d+)", text)
    if clan_money:
        action, amount_text = clan_money.groups()
        amount = int(amount_text)
        if amount <= 0 or amount > 1_000_000_000:
            await message.answer("Сумма должна быть от 1 до 1 000 000 000 BC.")
            return True
        async with pool.acquire() as conn:
            async with conn.transaction():
                membership = await conn.fetchrow("SELECT clan_id,role FROM clan_members WHERE user_id=$1", sender_id)
                if not membership:
                    await message.answer("Сначала вступи в клан.")
                    return True
                user = await conn.fetchrow("SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", sender_id)
                clan = await conn.fetchrow("SELECT treasury,leader_id FROM clans WHERE id=$1 FOR UPDATE", membership["clan_id"])
                if action == "deposit":
                    if user["balance"] < amount:
                        await message.answer("Недостаточно BC на личном балансе.")
                        return True
                    await conn.execute("UPDATE users SET balance=balance-$1 WHERE telegram_id=$2", amount, sender_id)
                    await conn.execute("UPDATE clans SET treasury=treasury+$1 WHERE id=$2", amount, membership["clan_id"])
                    await conn.execute("INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,'Взнос в казну клана')", sender_id, -amount)
                    reply = f"В казну клана внесено {_fmt(amount)} BC."
                else:
                    if clan["leader_id"] != sender_id:
                        await message.answer("Выводить средства из общей казны может только лидер клана.")
                        return True
                    if clan["treasury"] < amount:
                        await message.answer("В казне недостаточно BC.")
                        return True
                    await conn.execute("UPDATE clans SET treasury=treasury-$1 WHERE id=$2", amount, membership["clan_id"])
                    await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", amount, sender_id)
                    await conn.execute("INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,'Выплата из казны клана')", sender_id, amount)
                    reply = f"Из казны выведено {_fmt(amount)} BC."
        await message.answer("🏦 " + reply)
        return True

    if text == "/clan_leave":
        async with pool.acquire() as conn:
            async with conn.transaction():
                membership = await conn.fetchrow("SELECT clan_id,role FROM clan_members WHERE user_id=$1 FOR UPDATE", sender_id)
                if not membership:
                    await message.answer("Ты не состоишь в клане.")
                    return True
                if membership["role"] == "leader":
                    count = await conn.fetchval("SELECT COUNT(*) FROM clan_members WHERE clan_id=$1", membership["clan_id"])
                    if count > 1:
                        await message.answer("Лидер не может покинуть клан, пока в нём есть участники. Передай лидерство или распусти клан.")
                        return True
                    await conn.execute("DELETE FROM clans WHERE id=$1", membership["clan_id"])
                else:
                    await conn.execute("DELETE FROM clan_members WHERE user_id=$1", sender_id)
        await message.answer("Ты покинул клан.")
        return True

    return False


async def start_door_game(callback: CallbackQuery, pool) -> None:
    if not callback.message or not callback.from_user:
        await callback.answer()
        return
    game_id = secrets.token_hex(5)
    safe_door = random.randrange(3)
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1", callback.from_user.id)
        if not exists:
            await callback.answer("Сначала отправь /start.", show_alert=True)
            return
        await conn.execute("INSERT INTO door_games(game_id,user_id,safe_door) VALUES($1,$2,$3)", game_id, callback.from_user.id, safe_door)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚪 Дверь 1", callback_data=f"door:{game_id}:0"),
        InlineKeyboardButton(text="🚪 Дверь 2", callback_data=f"door:{game_id}:1"),
        InlineKeyboardButton(text="🚪 Дверь 3", callback_data=f"door:{game_id}:2"),
    ]])
    async with pool.acquire() as conn:
        premium = await conn.fetchval("SELECT premium_until > NOW() FROM users WHERE telegram_id=$1", callback.from_user.id)
    displayed_reward = (140 if premium else 70) + await channel_bonus(callback.bot, callback.from_user.id)
    await callback.message.answer("🗝 <b>ТРИ ДВЕРИ</b>\nЗа одной дверью спрятан приз. Выбери одну.\nПобеда: +"+str(displayed_reward)+" BC. Проигрыш: −"+("50" if premium else "100")+" BC.", reply_markup=keyboard)
    await callback.answer("Выбирай дверь!")


async def pick_door(callback: CallbackQuery, pool) -> None:
    if not callback.message or not callback.from_user:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit() or int(parts[2]) not in range(3):
        await callback.answer("Некорректный выбор.", show_alert=True)
        return
    game_id, choice = parts[1], int(parts[2])
    async with pool.acquire() as conn:
        async with conn.transaction():
            game = await conn.fetchrow("SELECT user_id,safe_door,status FROM door_games WHERE game_id=$1 FOR UPDATE", game_id)
            if not game or game["user_id"] != callback.from_user.id:
                await callback.answer("Это не твоя игра.", show_alert=True)
                return
            if game["status"] != "active":
                await callback.answer("Раунд уже завершён.", show_alert=True)
                return
            won = choice == game["safe_door"]
            await conn.execute("UPDATE door_games SET status=$1 WHERE game_id=$2", "won" if won else "lost", game_id)
            premium = await conn.fetchval("SELECT premium_until > NOW() FROM users WHERE telegram_id=$1", callback.from_user.id)
            if won:
                reward = (140 if premium else 70) + await channel_bonus(callback.bot, callback.from_user.id)
                await conn.execute("UPDATE users SET balance=balance+$1 WHERE telegram_id=$2", reward, callback.from_user.id)
                await conn.execute("INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,'Победа в игре Три двери')", callback.from_user.id, reward)
                penalty = 0
            else:
                current_balance = await conn.fetchval(
                    "SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE", callback.from_user.id
                )
                penalty = min(50 if premium else 100, current_balance)
                if penalty:
                    await conn.execute("UPDATE users SET balance=balance-$1 WHERE telegram_id=$2", penalty, callback.from_user.id)
                    await conn.execute(
                        "INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,$3)",
                        callback.from_user.id, -penalty, "Проигрыш в мини-игре «Три двери»",
                    )
            balance = await conn.fetchval("SELECT balance FROM users WHERE telegram_id=$1", callback.from_user.id)
    result = f"🎉 <b>Ты нашёл приз!</b> +{reward} BC." if won else f"🚫 <b>Неудача!</b> Списано {penalty} BC."
    await callback.message.edit_text(f"🗝 <b>ТРИ ДВЕРИ — РАУНД ЗАВЕРШЁН</b>\n{result}\n💷 Баланс: <b>{_fmt(balance)} BC</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Ещё раз", callback_data="game_doors")],
        [InlineKeyboardButton(text="⬅️ Мини-игры", callback_data="games")],
    ]))
    await callback.answer("Победа!" if won else "Неудача.")


async def claim_daily_bonus(callback: CallbackQuery, pool) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT balance,last_daily_bonus,premium_until > NOW() AS is_premium FROM users WHERE telegram_id=$1 FOR UPDATE", callback.from_user.id)
            if row is None:
                await callback.answer("Сначала отправь /start.", show_alert=True)
                return
            today = date.today()
            if row["last_daily_bonus"] == today:
                await callback.answer("Сегодняшний бонус уже получен.", show_alert=True)
                return
            reward = (1500 if row["is_premium"] else 500) + await channel_bonus(callback.bot, callback.from_user.id)
            await conn.execute("UPDATE users SET balance=balance+$1,last_daily_bonus=$2 WHERE telegram_id=$3", reward, today, callback.from_user.id)
            await conn.execute("INSERT INTO wallet_transactions(user_id,amount,reason) VALUES($1,$2,'Ежедневный бонус')", callback.from_user.id, reward)
            balance = row["balance"] + reward
    await callback.message.answer(f"🎁 Ежедневный бонус: <b>+{_fmt(reward)} BC</b>!\n💷 Баланс: <b>{_fmt(balance)} BC</b>")
    await callback.answer("Бонус получен!")
