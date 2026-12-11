"""Deterministic ranks: awarded XP, then messages, then ascending Telegram user ID."""
async def get_top_users(database,chat_id,limit=10):
    return await database.top(chat_id,limit)

async def get_user_rank(database,chat_id,user_id):
    return await database.rank(chat_id,user_id)
