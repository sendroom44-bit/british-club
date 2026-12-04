import logging

CHANNEL_USERNAME = "@cyg_y_AHTNBNOTNKA"
CHANNEL_URL = "https://t.me/cyg_y_AHTNBNOTNKA"
SUBSCRIPTION_REWARD = 100

log = logging.getLogger("british-club.subscription")


async def is_channel_subscriber(bot, user_id: int) -> bool:
    """Check current channel membership; the bot must be an administrator there."""
    try:
        member = await bot.get_chat_member(CHANNEL_USERNAME, user_id)
        return member.status in {"member", "administrator", "creator"}
    except Exception:
        log.exception("Could not verify channel membership for user %s", user_id)
        return False


async def channel_bonus(bot, user_id: int) -> int:
    """Return the extra reward only while the user is subscribed."""
    return SUBSCRIPTION_REWARD if await is_channel_subscriber(bot, user_id) else 0
