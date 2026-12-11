"""Generate an MTProto session string locally. NEVER share the output."""
import asyncio
import getpass
import os
from pathlib import Path
from dotenv import load_dotenv
import asyncio
asyncio.set_event_loop(asyncio.new_event_loop())
from pyrogram import Client
ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / '.env')
async def main():
    api_id = int(os.environ.get('VOICE_API_ID') or input('API ID: '))
    api_hash = os.environ.get('VOICE_API_HASH') or getpass.getpass('API hash: ')
    async with Client('session_setup', api_id=api_id, api_hash=api_hash, in_memory=True) as client:
        session = await client.export_session_string()
        target = ROOT / 'data' / 'voice_session_secret.txt'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('VOICE_SESSION_STRING='+session+'\n')
        target.chmod(0o600)
        print('Saved local secret at data/voice_session_secret.txt. Copy into .env then delete the text file.')
asyncio.run(main())
