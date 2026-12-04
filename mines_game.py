import random
import secrets
import asyncpg
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from subscription_bonus import channel_bonus


def board_keyboard(game_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='⬜', callback_data=f'mine:{game_id}:{i}')
         for i in range(row * 5, row * 5 + 5)]
        for row in range(5)
    ])


def result_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='🔄 Играть ещё', callback_data='mines_start')],
        [InlineKeyboardButton(text='⬅️ К мини-играм', callback_data='games')],
    ])


async def start_mines(callback: CallbackQuery, pool: asyncpg.Pool) -> None:
    if callback.message is None:
        await callback.answer()
        return
    game_id = secrets.token_hex(5)
    mines = random.sample(range(25), 5)
    async with pool.acquire() as conn:
        balance = await conn.fetchval('SELECT balance FROM users WHERE telegram_id=$1', callback.from_user.id)
        if balance is None:
            await callback.answer('Сначала отправь /start.', show_alert=True)
            return
        premium = await conn.fetchval("SELECT premium_until > NOW() FROM users WHERE telegram_id=$1", callback.from_user.id)
        await conn.execute(
            'INSERT INTO mines_games (game_id, user_id, chat_id, mines) VALUES ($1,$2,$3,$4)',
            game_id, callback.from_user.id, callback.message.chat.id, mines
        )
    displayed_reward = (140 if premium else 70) + await channel_bonus(callback.bot, callback.from_user.id)
    msg = await callback.message.answer(
        '💣 <b>МИНЫ</b>\\nПоле 5×5, внутри спрятано 5 мин.\\n'
        f'Нажми на одну клетку. Безопасная клетка: <b>+{displayed_reward} BC</b>. Мина: <b>−{50 if premium else 100} BC</b>.\\n\\n'
        f'💷 Твой баланс: <b>{balance:,} BC</b>\\n'
        'Игра бесплатная: за начало раунда BC не списываются.',
        reply_markup=board_keyboard(game_id)
    )
    async with pool.acquire() as conn:
        await conn.execute('UPDATE mines_games SET message_id=$1 WHERE game_id=$2', msg.message_id, game_id)
    await callback.answer('Удачи!')


async def pick_mine(callback: CallbackQuery, pool: asyncpg.Pool) -> None:
    if callback.message is None:
        await callback.answer()
        return
    parts = (callback.data or '').split(':')
    if len(parts) != 3:
        await callback.answer('Некорректная клетка.', show_alert=True)
        return
    game_id = parts[1]
    try:
        cell = int(parts[2])
    except ValueError:
        await callback.answer('Некорректная клетка.', show_alert=True)
        return
    if not 0 <= cell < 25:
        await callback.answer('Такой клетки нет.', show_alert=True)
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            game = await conn.fetchrow(
                'SELECT user_id,chat_id,message_id,mines,status FROM mines_games WHERE game_id=$1 FOR UPDATE',
                game_id
            )
            if game is None or game['user_id'] != callback.from_user.id:
                await callback.answer('Это не твоя игра.', show_alert=True)
                return
            if game['chat_id'] != callback.message.chat.id or game['message_id'] != callback.message.message_id:
                await callback.answer('Эта доска уже недействительна.', show_alert=True)
                return
            if game['status'] != 'active':
                await callback.answer('Раунд уже завершён.', show_alert=True)
                return
            lost = cell in game['mines']
            current_balance = await conn.fetchval(
                'SELECT balance FROM users WHERE telegram_id=$1 FOR UPDATE',
                callback.from_user.id
            )
            premium = await conn.fetchval("SELECT premium_until > NOW() FROM users WHERE telegram_id=$1", callback.from_user.id)
            delta = -min(50 if premium else 100, current_balance) if lost else (140 if premium else 70) + await channel_bonus(callback.bot, callback.from_user.id)
            await conn.execute(
                'UPDATE mines_games SET status=$1 WHERE game_id=$2',
                'lost' if lost else 'won', game_id
            )
            await conn.execute(
                'UPDATE users SET balance=balance+$1 WHERE telegram_id=$2',
                delta, callback.from_user.id
            )
            await conn.execute(
                'INSERT INTO wallet_transactions (user_id, amount, reason) VALUES ($1,$2,$3)',
                callback.from_user.id, delta, 'Проигрыш в мини-игре «Мины»'
            )
            balance = await conn.fetchval(
                'SELECT balance FROM users WHERE telegram_id=$1',
                callback.from_user.id
            )
    rows = []
    for r in range(5):
        line = []
        for c in range(5):
            i = r * 5 + c
            if i in game['mines']:
                line.append('💣')
            elif i == cell and not lost:
                line.append('🟩')
            else:
                line.append('⬜')
        rows.append(' '.join(line))
    outcome = f'💥 <b>Попалась мина!</b> С баланса списано {abs(delta)} BC.' if lost else f'🎉 <b>Победа!</b> На баланс начислено {delta} BC.'
    await callback.message.edit_text(
        '💣 <b>МИНЫ — РАУНД ЗАВЕРШЁН</b>\\n\\n'
        + outcome + '\\n\\n<code>' + '\\n'.join(rows) + '</code>\\n\\n'
        + f'💷 Текущий баланс: <b>{balance:,} BC</b>',
        reply_markup=result_keyboard()
    )
    await callback.answer('Мина!' if lost else 'Победа!')
