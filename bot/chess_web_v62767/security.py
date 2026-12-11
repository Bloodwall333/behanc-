"""Official Telegram Mini App HMAC-SHA256 verification; no auth shortcuts."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

class InvalidInitData(ValueError):
    pass

def verify_init_data(raw: str, bot_token: str, *, now=None, max_age=43200):
    if not raw or len(raw)>8192 or not bot_token:
        raise InvalidInitData('Missing authorization')
    pairs=parse_qsl(raw,keep_blank_values=True,strict_parsing=True)
    data=dict(pairs)
    if len(data)!=len(pairs) or 'hash' not in data or 'auth_date' not in data:
        raise InvalidInitData('Invalid authentication fields')
    supplied=data.pop('hash')
    # Official bot-token HMAC excludes ONLY `hash`. When present, the
    # Telegram third-party `signature` field remains signed here.
    # Removing `signature` is correct only for Ed25519 third-party checks.
    check='\n'.join(f'{key}={value}' for key,value in sorted(data.items()))
    secret=hmac.new(b'WebAppData',bot_token.encode(),hashlib.sha256).digest()
    expected=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied,expected):
        raise InvalidInitData('Invalid authentication signature')
    now=int(time.time() if now is None else now)
    try: timestamp=int(data['auth_date'])
    except (TypeError,ValueError):raise InvalidInitData('Invalid authentication date')
    if timestamp>now+90 or now-timestamp>max_age:
        raise InvalidInitData('Authentication expired; reopen through Telegram')
    try: user=json.loads(data['user'])
    except (ValueError,TypeError,KeyError):raise InvalidInitData('No Telegram user')
    if not isinstance(user,dict) or type(user.get('id')) is not int or user['id']<=0:
        raise InvalidInitData('Invalid Telegram user')
    return user
