"""Profile access strictly scoped to a chat monitored by the bot."""
from .statistics_engine import get_user_statistics

async def get_profile(database,chat_id,user_id):
    row=await database.user(chat_id,user_id)
    if row is None:return None
    rank=await database.rank(chat_id,user_id)
    global_messages=await database.global_messages(user_id)
    return get_user_statistics(row,rank,global_messages)
