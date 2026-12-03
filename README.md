# BRITISH CLUB

Telegram bot built with Python, aiogram 3 and PostgreSQL. Designed to run as a Render Background Worker.

## Current MVP

- Telegram registration and profile
- British Checks (BC) wallet; new accounts start with 2,000 BC
- Optional BC top-ups via Telegram Stars (10,000 BC for 25 Stars, with larger discounted packs)
- BC top-ups are recorded in a separate PostgreSQL ledger and credited only once per confirmed Telegram payment
- Owner-only user count and wallet issuance
- Private support inbox: users message the owner through the bot; only configured admins receive messages and can reply
- PostgreSQL persistence

The initial wallet is intended for non-wagering in-bot features and purchases. This starter does not implement betting, roulette, mines wagering, or paid chance-based play.

## Required environment variables

- `BOT_TOKEN`: token created with Telegram's official BotFather
- `DATABASE_URL`: PostgreSQL connection string
- `ADMIN_IDS`: comma-separated Telegram numeric user IDs allowed to use owner commands

Never commit real tokens, database passwords, or other secrets.

## Local run

1. Create a virtual environment.
2. Install dependencies: `pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill in the values.
4. Export the variables in your shell (or use a local dotenv loader if you add one).
5. Run: `python main.py`

## Render deployment

Create the Render PostgreSQL database and Background Worker from `render.yaml`. Set `BOT_TOKEN` and `ADMIN_IDS` in the worker's environment. The worker needs a paid always-on plan; a free sleeping web service is not a reliable polling host.

## Owner commands

- `/admin` — overview
- `/credit USER_ID AMOUNT` — issue BC to a registered user
- Use the inline **Ответить** button on a support message to reply privately through the bot.


## Mines mini-game

- Free 5x5 Mines game with five hidden mines.
- One pick per round: a safe cell awards 30 game points; a mine deducts 15 points (never below zero).
- Starting a round costs nothing. Game points are stored separately from the BC wallet, cannot be purchased, and have no cash value.
- Round state is stored in PostgreSQL, and completed rounds cannot be replayed from old buttons.
