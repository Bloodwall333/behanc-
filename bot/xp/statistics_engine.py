"""Statistics computed only from observed, accepted events."""
from datetime import datetime, timezone
from .xp_engine import calculate_progress


def get_user_statistics(row, rank=None, global_messages=None):
    result = {**calculate_progress(int(row['messages'])), 'rank': rank,
              'global_messages': global_messages if global_messages is not None else int(row['messages']),
              'name': row['name'], 'username': row['username'], 'user_id': row['user_id'],
              'chat_id': row['chat_id'], 'media': int(row['media']),
              'first_at': row['first_at'], 'last_at': row['last_at']}
    return result


def get_chat_statistics(rows):
    return {'participants': len(rows), 'messages': sum(int(row['messages']) for row in rows),
            'xp': sum(int(row['xp']) for row in rows)}
