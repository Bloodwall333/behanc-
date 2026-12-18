"""Portable local configuration. Never prints credentials or starts network I/O."""
from __future__ import annotations
import os
import platform
import shutil
from pathlib import Path
from functools import lru_cache

ROOT = Path(__file__).resolve().parent.parent
LEGACY_ROOT = Path('/root/media_guard_v4_6')


def native_binary_usable(path):
    """Reject incompatible ELF executables; executable scripts are allowed."""
    p = Path(path)
    if not p.is_file() or not os.access(p, os.X_OK):
        return False
    try:
        with p.open('rb') as f:
            h = f.read(20)
        if h[:4] != b'\x7fELF':
            return h.startswith(b'#!')
        if len(h) < 20 or h[5] not in (1, 2):
            return False
        machine = int.from_bytes(h[18:20], 'little' if h[5] == 1 else 'big')
        expected = {'x86_64': 62, 'amd64': 62, 'aarch64': 183, 'arm64': 183,
                    'armv7l': 40, 'i386': 3, 'i686': 3}.get(platform.machine().lower())
        return expected is None or machine == expected
    except OSError:
        return False


def portable_path(value, *, base=ROOT):
    p = Path(value).expanduser()
    if not p.is_absolute():
        return base / p
    # Only relocate paths from the exact original installation, and only
    # when it no longer exists. Never replace valid external data paths.
    try:
        tail = p.relative_to(LEGACY_ROOT)
    except ValueError:
        return p
    if base != LEGACY_ROOT and not LEGACY_ROOT.is_dir():
        return base / tail
    return p


TERMUX_HOME = Path('/data/data/com.termux/files/home')


def env_candidates():
    # The Termux-side .env is the owner's original; the copy inside Ubuntu is the fallback.
    explicit = os.environ.get('BEHANC_ENV', '').strip()
    found = [Path(explicit)] if explicit else []
    return found + [TERMUX_HOME / 'behanc' / '.env', TERMUX_HOME / '.env', ROOT / '.env']


def env_file():
    for path in env_candidates():
        try:
            if path.is_file() and 'BOT_TOKEN' in path.read_text('utf8', 'replace'):
                return path
        except OSError:
            continue
    return None


def load_runtime_env():
    from dotenv import dotenv_values
    envfile = env_file()
    if envfile is None:
        raise ValueError('.env not found: ' + ', '.join(str(p) for p in env_candidates()))
    os.environ['BEHANC_ENV_FILE'] = str(envfile)
    # Credentials and storage locations must never inherit stale shell values.
    # No interpolation from the shell: this release expects literal .env values.
    declared = dotenv_values(envfile, interpolate=False)
    for key in ('API_ID', 'AUTO_TRANSCRIBE_GROQ_API_KEY', 'BEHANC_IMAGE_PINTEREST_TOKEN', 'BEHANC_KORDIX_API_KEY', 'BEHANC_REDDIT_CLIENT_SECRET', 'BEHANC_ZONE_API_KEY', 'BE_COGNITIVE_GROQ_KEY', 'BOT_TOKEN', 'BRAPI_TOKEN', 'BRAVE_SEARCH_API_KEY', 'DATA_DIR', 'GEMINI_API_KEY', 'GOOGLE_CSE_API_KEY', 'GROQ_API_KEY', 'XAI_API_KEY', 'GROK_API_KEY', 'LIBRETRANSLATE_API_KEY', 'LOG_DIR', 'MG_ROOT', 'OPENROUTER_API_KEY', 'PEXELS_API_KEY', 'PIXABAY_API_KEY', 'RESEARCH_TELEGRAPH_TOKEN', 'SCREEN_TELEGRAPH_TOKEN', 'TELEGRAM_API_HASH', 'TELEGRAM_API_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAPH_ACCESS_TOKEN', 'VOICE_API_HASH', 'VOICE_API_ID', 'VOICE_SESSION_STRING', 'XP_TELEGRAPH_TOKEN'):
        os.environ.pop(key, None)
    for key, value in declared.items():
        if value is not None:
            os.environ[key] = value
    for key in ('DATA_DIR', 'LOG_DIR', 'WELCOME_PHOTO', 'AUTO_TRANSCRIBE_WHISPER_MODEL',
                'AUTO_TRANSCRIBE_TMPDIR', 'MG53_DW_PYTHON'):
        value = os.environ.get(key, '').strip()
        if value:
            os.environ[key] = str(portable_path(value))
    os.environ['MG_ROOT'] = str(ROOT)
    os.environ.setdefault('DATA_DIR', str(ROOT / 'data'))
    os.environ.setdefault('LOG_DIR', str(ROOT / 'logs'))
    requested = os.environ.get('AUTO_TRANSCRIBE_WHISPER_BIN', '').strip()
    bundled = ROOT / '.tools/whisper_local/whisper.cpp/build/bin/whisper-cli'
    candidate = portable_path(requested) if requested else bundled
    system = shutil.which('whisper-cli')
    if native_binary_usable(candidate):
        os.environ['AUTO_TRANSCRIBE_WHISPER_BIN'] = str(candidate)
    elif system and native_binary_usable(system):
        os.environ['AUTO_TRANSCRIBE_WHISPER_BIN'] = system
    else:
        # Deliberately non-existent path: existing transcription logic will
        # report local inference unavailable rather than exec an ARM binary.
        os.environ['AUTO_TRANSCRIBE_WHISPER_BIN'] = str(ROOT / '.tools/whisper_local/.native-whisper-required')
    return ROOT
