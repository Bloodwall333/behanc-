"""Offline checks before Behanc connects to Telegram. Never prints secrets."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent


def say(text, error=False):
    mark = '✕' if error else '›'
    color = '\x1b[1;91m' if error else '\x1b[97m'
    tty = (sys.stderr if error else sys.stdout).isatty()
    line = f'{color}{mark}  {text}\x1b[0m' if tty else f'{mark}  {text}'
    print(line, file=sys.stderr if error else sys.stdout, flush=True)


def check(allow_new_data=False) -> int:
    os.chdir(ROOT)
    os.umask(0o077)
    if sys.version_info < (3, 11):
        say('Python 3.11 ou mais novo é necessário', True)
        return 2
    envfile = ROOT / '.env'
    if not envfile.is_file():
        say('Arquivo .env não encontrado · rode bash install.sh', True)
        return 2
    try:
        envfile.chmod(0o600)
    except OSError:
        say('Não consegui restringir as permissões do .env')
    if importlib.util.find_spec('dotenv') is None:
        say('Dependências ausentes · rode bash install.sh', True)
        return 2
    from bot.portable_env import load_runtime_env, native_binary_usable
    load_runtime_env()
    # Defaults only: values in .env always win.
    for key, value in {'MG_THREAD_WORKERS': '6', 'MG_CONCURRENT_UPDATES': '12',
                       'MG_CONNECTION_POOL': '32', 'BEHANC57_IMAGE_SLOTS': '1',
                       'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1',
                       'MKL_NUM_THREADS': '1', 'PYTHONUNBUFFERED': '1',
                       'PYTHONFAULTHANDLER': '1'}.items():
        os.environ.setdefault(key, value)
    from bot.config import Config
    try:
        cfg = Config.load()
    except Exception as exc:
        say('Configuração inválida · ' + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__), True)
        return 2
    missing = [m for m in ('telegram', 'aiosqlite', 'httpx', 'httpcore', 'PIL', 'mutagen',
                           'yt_dlp', 'chess', 'aiohttp', 'bs4', 'defusedxml', 'langdetect')
               if importlib.util.find_spec(m) is None]
    if os.environ.get('VOICE_SESSION_STRING', '').strip():
        missing += [m for m in ('pyrogram', 'pytgcalls', 'ntgcalls') if importlib.util.find_spec(m) is None]
    tools = [m for m in ('ffmpeg', 'ffprobe') if shutil.which(m) is None]
    if missing or tools:
        say('Faltando · ' + ', '.join(missing + tools) + ' · rode bash install.sh', True)
        return 2
    if os.environ.get('VOICE_SESSION_STRING', '').strip() and importlib.util.find_spec('tgcrypto') is None:
        say('TgCrypto ausente · MTProto vai funcionar, só que mais lento')
    if os.environ.get('AUTO_TRANSCRIBE_ENABLED', '').lower() in ('1', 'true', 'yes', 'on'):
        binary = os.environ.get('AUTO_TRANSCRIBE_WHISPER_BIN', '')
        model = os.environ.get('AUTO_TRANSCRIBE_WHISPER_MODEL', '')
        if not binary or not native_binary_usable(binary) or not model or not Path(model).is_file():
            say('Whisper local indisponível · transcrição automática desligada')
    if shutil.which('node') is None or not (ROOT / 'node_modules' / 'megajs').is_dir():
        say('Ponte MEGA opcional não instalada')
    db = cfg.data_dir / 'bot.db'
    allow_new = allow_new_data or os.getenv('BEHANC_ALLOW_EMPTY_DATA', '') == '1'
    if not db.is_file() or db.stat().st_size == 0:
        if not allow_new:
            say('bot.db não encontrado · migre os dados antigos (bash install.sh faz isso)', True)
            return 3
        say('Banco novo autorizado')
    else:
        try:
            with sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=5) as con:
                result = con.execute('PRAGMA quick_check(1)').fetchone()
                if not result or result[0] != 'ok':
                    raise ValueError('integrity')
                if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='groups'").fetchone():
                    raise ValueError('schema')
        except (OSError, sqlite3.Error, ValueError):
            say('Banco de dados falhou na verificação de integridade', True)
            return 3
    say('Verificação local ok · segredos ocultos')
    return 0
