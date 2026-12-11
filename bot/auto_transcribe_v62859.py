"""BEHANC 6.28.59: automatic opt-in group audio transcription.

Does not modify any voice call, music playback, moderation, database or updates.
Does not log or persist transcripts or credentials. Hybrid mode may send audio to Groq.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
from collections import deque
from datetime import timedelta
import html
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import shutil
import tempfile
import time
import uuid

LOG = logging.getLogger('media_guard.auto_transcribe')
TAG = 'AT595'


def bounded(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default



def normalized_duration_seconds(value):
    """PTB 22.2+ Voice/Audio.duration can be int or datetime.timedelta.

    None remains unknown. Invalid values are rejected, not silently accepted.
    """
    if value is None:
        return None
    if isinstance(value, timedelta):
        value = value.total_seconds()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def allowed_ids(env=None):
    env = os.environ if env is None else env
    raw = env.get('AUTO_TRANSCRIBE_GROUP_IDS', '').strip()
    if not raw:
        raw = env.get('MEDIAGUARD_ALLOWED_GROUP_IDS', '').strip() or env.get('VOICE_CHAT_ID', '').strip()
    ids = [s for s in re.split(r'[;,\s]+', raw) if s]
    if not ids or len(ids) > 100 or any(not re.fullmatch(r'-\d{5,18}', s) for s in ids):
        return frozenset()
    return frozenset(map(int, ids))


def safe_segments(data):
    """Normalize model-supplied segments, discarding bad offsets instead of inventing them."""
    if not isinstance(data, dict):
        return []
    raw = data.get('segments')
    if raw is None:
        raw = data.get('transcription')
    out = []
    if not isinstance(raw, list):
        raw = []
    for seg in raw[:300]:
        if not isinstance(seg, dict):
            continue
        txt = re.sub(r'\s+', ' ', str(seg.get('text') or '')).strip()
        if not txt:
            continue
        start = seg.get('start', None)
        end = seg.get('end', None)
        # whisper.cpp -oj uses offsets in milliseconds + pretty-print timestamps.
        if start is None and isinstance(seg.get('offsets'), dict):
            offsets = seg['offsets']
            start, end = offsets.get('from'), offsets.get('to')
            if isinstance(start, (float, int)):
                start = start / 1000.0
            if isinstance(end, (float, int)):
                end = end / 1000.0
        if start is None and isinstance(seg.get('timestamps'), dict):
            start, end = seg['timestamps'].get('from'), seg['timestamps'].get('to')
        start, end = seconds(start), seconds(end)
        if start is not None and end is not None and 0 <= start <= end <= 7200:
            out.append((start, end, txt))
        else:
            out.append((None, None, txt))
    if out:
        return out
    txt = re.sub(r'\s+', ' ', str(data.get('text') or '')).strip()
    return [(None, None, txt)] if txt else []


def seconds(s):
    if isinstance(s, bool):
        return None
    if isinstance(s, (float, int)):
        return float(s) if 0 <= s <= 7200 else None
    if isinstance(s, str):
        s = s.strip().replace(',', '.')
        parts = s.split(':')
        try:
            if len(parts) == 3:
                return float(parts[0])*3600+float(parts[1])*60+float(parts[2])
            if len(parts) == 2:
                return float(parts[0])*60+float(parts[1])
        except ValueError:
            return None
    return None


def render(segments, *, mode='plain'):
    """Transcribed words only. No timestamps, indexes, labels or invented wording."""
    if mode not in ('plain', 'html'):
        raise ValueError('unsupported text mode')
    parts = [str(text).strip() for _start, _end, text in segments if str(text).strip()]
    out = re.sub(r'\s+', ' ', ' '.join(parts)).strip()
    # Whisper chunks may include extra whitespace before common punctuation.
    out = re.sub(r'\s+([,.!?;:])', r'\1', out)
    return html.escape(out, quote=False) if mode == 'html' else out


def transcript_text(segments, *, language=None, duration=None):
    """Plain text only, including fallback .txt content."""
    return render(segments)


def _failure_tag(exc):
    n = type(exc).__name__
    if n in ('TimeoutError', 'TimedOut'):
        return 'timeout'
    if n in ('FileNotFoundError', 'PermissionError'):
        return 'dependency'
    if 'HTTPStatus' in n or 'Connect' in n or 'Network' in n:
        return 'network'
    return 'processing'


class GroqThrottled(Exception):
    """Cloud budget, rate limit or transport failure; local fallback only."""


def cloud_audio_suffix(attachment, is_voice):
    if is_voice:
        return '.ogg'
    mime = str(getattr(attachment, 'mime_type', '') or '').lower().split(';', 1)[0]
    return {'audio/ogg': '.ogg', 'audio/opus': '.ogg', 'audio/mpeg': '.mp3',
            'audio/mp3': '.mp3', 'audio/wav': '.wav', 'audio/x-wav': '.wav',
            'audio/mp4': '.m4a', 'audio/x-m4a': '.m4a', 'audio/flac': '.flac',
            'audio/webm': '.webm'}.get(mime)


def transcript_credible(data):
    """Reject well-defined low-confidence segments, not semantic correctness claims."""
    segments = data.get('segments') if isinstance(data, dict) else None
    if isinstance(segments, list) and segments:
        scores = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            try:
                ns = float(seg.get('no_speech_prob', -1))
                lp = float(seg.get('avg_logprob', 0))
                if 0 <= ns <= 1 and math.isfinite(lp):
                    scores.append((ns, lp))
            except (TypeError, ValueError):
                pass
        if scores and len(scores) == len(segments) and all(ns > 0.85 and lp < -1 for ns, lp in scores):
            return False
    return bool(render(safe_segments(data)))


def cloud_budget_reserve(data_dir: Path, duration: float | None, *, max_calls=30, max_seconds=600):
    """Conservative durable allowance; reserves before request; never restores for failures."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if data_dir.is_symlink():
        raise GroqThrottled('unsafe_budget_path')
    dest = data_dir / 'auto_transcribe_cloud_budget.json'
    if dest.is_symlink():
        raise GroqThrottled('unsafe_budget_file')
    lockpath = data_dir / '.auto_transcribe_cloud_budget.lock'
    if lockpath.is_symlink():
        raise GroqThrottled('unsafe_budget_lock')
    with lockpath.open('a+b') as lock:
        os.chmod(lockpath, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        today = time.strftime('%Y-%m-%d', time.gmtime())
        try:
            rec = json.loads(dest.read_text('utf-8')) if dest.is_file() else {}
        except (ValueError, OSError):
            # fail-closed when counters can't be trusted
            raise GroqThrottled('budget_unreadable')
        if rec.get('date') != today:
            rec = {'date': today, 'calls': 0, 'seconds': 0}
        # Groq bills a minimum of 10 s; round up in 10-second slots
        used = max(10, math.ceil(max(0, duration or 30) / 10) * 10)
        if rec['calls'] >= max_calls or rec['seconds'] + used > max_seconds:
            return False
        rec['calls'] += 1
        rec['seconds'] += used
        temp = dest.parent / ('.at_budget_' + uuid.uuid4().hex)
        try:
            with temp.open('x', encoding='utf-8') as file:
                file.write(json.dumps(rec, sort_keys=True))
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, dest)
        finally:
            if temp.exists():
                temp.unlink()
    return True



def local_budget_status(data_dir: Path, *, max_calls=30, max_seconds=600):
    """Read-only local reservation counters, never claims provider quota."""
    dest = data_dir / 'auto_transcribe_cloud_budget.json'
    if data_dir.is_symlink() or dest.is_symlink():
        return {'valid': False, 'reason': 'unsafe_path'}
    today = time.strftime('%Y-%m-%d', time.gmtime())
    try:
        if dest.is_file():
            rec = json.loads(dest.read_text('utf-8'))
            if not isinstance(rec, dict):
                raise ValueError('invalid object')
            if rec.get('date') == today:
                calls = rec['calls']
                seconds_used = rec['seconds']
                if isinstance(calls, bool) or isinstance(seconds_used, bool) or not isinstance(calls, int) or not isinstance(seconds_used, int) or calls < 0 or seconds_used < 0:
                    raise ValueError('invalid counters')
            else:
                calls = seconds_used = 0
        else:
            calls = seconds_used = 0
    except (ValueError, OSError, KeyError, TypeError):
        return {'valid': False, 'reason': 'invalid_budget'}
    return {'valid': True, 'calls': calls, 'seconds': seconds_used,
            'remaining_calls': max(0, max_calls - calls),
            'remaining_seconds': max(0, max_seconds - seconds_used),
            'date_utc': today}


def read_trs_state(path: Path):
    """Default enabled for an existing working installation; corrupt is fail-closed."""
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('unsafe_state_path')
    if not path.is_file():
        return {}
    if path.stat().st_size > 65536:
        raise ValueError('oversized_state')
    doc = json.loads(path.read_text('utf-8'))
    if not isinstance(doc, dict) or doc.get('version') != 1 or not isinstance(doc.get('groups'), dict):
        raise ValueError('invalid_state_schema')
    result = {}
    for k,v in doc['groups'].items():
        if not isinstance(k, str) or not re.fullmatch(r'-\d{5,18}',k) or not isinstance(v, bool):
            raise ValueError('invalid_state_entry')
        result[k] = v
    if len(result)>100:
        raise ValueError('excessive_groups')
    return result


def save_trs_state(path: Path, groups):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('unsafe_state_path')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('unsafe_state_path')
    raw = json.dumps({'version': 1, 'groups': groups}, sort_keys=True).encode('utf-8')
    temp = path.parent / ('.trs_state_' + uuid.uuid4().hex)
    if len(raw)>65536:
        raise ValueError('oversized_state')
    try:
        with temp.open('xb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if temp.exists():
            temp.unlink()


class AutoTranscriber:
    def __init__(self, app):
        self.app = app
        self.enabled = os.environ.get('AUTO_TRANSCRIBE_ENABLED', '0').lower() in ('1', 'true', 'yes', 'on')
        self.provider = os.environ.get('AUTO_TRANSCRIBE_PROVIDER', 'local').strip().lower()
        self.cloud_key = (os.environ.get('AUTO_TRANSCRIBE_GROQ_API_KEY') or os.environ.get('GROQ_API_KEY') or '').strip()
        self.cloud_model = os.environ.get('AUTO_TRANSCRIBE_GROQ_MODEL', 'whisper-large-v3-turbo').strip()
        if self.cloud_model not in ('whisper-large-v3-turbo', 'whisper-large-v3'):
            self.cloud_model = 'whisper-large-v3-turbo'
        self.cloud_max_calls = bounded('AUTO_TRANSCRIBE_CLOUD_MAX_CALLS_DAY', 30, 1, 200)
        self.cloud_max_seconds = bounded('AUTO_TRANSCRIBE_CLOUD_MAX_SECONDS_DAY', 600, 60, 7200)
        self.cloud_pause_until = 0.0
        self.cloud_budget_lock = asyncio.Lock()
        self.allowed = allowed_ids()
        self.data_dir = Path(os.environ.get('DATA_DIR', str(Path(__file__).resolve().parent.parent / 'data')))
        self.trs_state_path = self.data_dir / 'auto_transcribe_trs_state.json'
        self.trs_lock = asyncio.Lock()
        self._trs_broken_state = False
        try:
            self.trs_groups = read_trs_state(self.trs_state_path)
        except (ValueError, OSError, TypeError) as exc:
            self.trs_groups = {}
            self._trs_broken_state = True
            LOG.error('%s control_state_unreadable | class=%s | transcription disabled until repair', TAG, type(exc).__name__)
        self.max_seconds = bounded('AUTO_TRANSCRIBE_MAX_SECONDS', 90, 5, 180)
        self.max_bytes = bounded('AUTO_TRANSCRIBE_MAX_MB', 8, 1, 19)*1024*1024
        self.max_pending = bounded('AUTO_TRANSCRIBE_MAX_PENDING', 4, 1, 12)
        # Network stages overlap, but CPU-heavy local Whisper remains exclusive.
        # These defaults are conservative for an Android + Ubuntu PRoot host.
        self.download_slots = bounded('AUTO_TRANSCRIBE_DOWNLOAD_SLOTS', 2, 1, 3)
        self.cloud_slots = bounded('AUTO_TRANSCRIBE_CLOUD_SLOTS', 2, 1, 2)
        self.download_semaphore = asyncio.Semaphore(self.download_slots)
        self.cloud_semaphore = asyncio.Semaphore(self.cloud_slots)
        self.semaphore = asyncio.Semaphore(1)  # one local Whisper inference
        self.threads = bounded('AUTO_TRANSCRIBE_THREADS', 1, 1, 2)
        self.pending = 0
        self._last_skip = {}
        self._seen = set()
        self._seen_order = deque()
        self.tmp_dir = Path(os.environ.get('AUTO_TRANSCRIBE_TMPDIR', str(Path(os.environ.get('DATA_DIR', str(Path(__file__).resolve().parent.parent / 'data'))) / 'auto_transcribe_tmp')))
        default_prefix = Path(__file__).resolve().parent.parent / '.tools' / 'whisper_local'
        self.bin = os.environ.get('AUTO_TRANSCRIBE_WHISPER_BIN', str(default_prefix / 'whisper.cpp' / 'build' / 'bin' / 'whisper-cli')).strip()
        self.model = os.environ.get('AUTO_TRANSCRIBE_WHISPER_MODEL', str(default_prefix / 'models' / 'ggml-tiny-q5_1.bin')).strip()
        self.ffmpeg = shutil.which('ffmpeg')
        self.language = os.environ.get('AUTO_TRANSCRIBE_LANGUAGE', 'pt').strip().lower()
        self.timeout = bounded('AUTO_TRANSCRIBE_TIMEOUT_SEC', 180, 20, 300)
        self.ready = bool(self.enabled and self.provider in ('local', 'hybrid') and self.allowed and self.ffmpeg
                          and Path(self.bin).is_file() and os.access(self.bin, os.X_OK)
                          and Path(self.model).is_file() and Path(self.model).stat().st_size > 10_000_000)

    def install(self):
        # Separate priority group: never replace other handlers or stop propagation.
        from telegram.ext import MessageHandler, CommandHandler, filters
        # Command group is independent from the media handler and other bot modules.
        self.app.add_handler(CommandHandler('trs', self.on_trs_command), group=-21)
        self.app.add_handler(CommandHandler('trs1', self.on_trs_command), group=-21)
        self.app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self.on_message_guarded), group=-20)
        LOG.info('%s registration | enabled=%s ready=%s provider=%s groups=%d local_workers=1 download_slots=%d cloud_slots=%d | group=-20',
                 TAG, self.enabled, bool(self.ready), self.provider, len(self.allowed),
                 self.download_slots, self.cloud_slots)
        if self.enabled and not self.ready:
            LOG.error('%s NOT READY | local binary/model, ffmpeg or authorized group missing', TAG)

    def trs_is_on(self, chat_id):
        return bool(not self._trs_broken_state and self.enabled and self.ready and
                    int(chat_id) in self.allowed and self.trs_groups.get(str(chat_id), True))

    async def on_trs_command(self, update, context):
        msg = getattr(update, 'effective_message', None)
        chat = getattr(update, 'effective_chat', None)
        user = getattr(update, 'effective_user', None)
        if not msg or not chat or not user or chat.id not in self.allowed or getattr(chat, 'type', '') not in ('group','supergroup'):
            return
        # Telegram administrator/owner check; no identity based on nicknames.
        try:
            member = await asyncio.wait_for(context.bot.get_chat_member(chat.id, user.id), timeout=8)
            role = str(getattr(member, 'status', '')).lower()
        except Exception as exc:
            LOG.warning('%s control_auth_failure | type=%s', TAG, type(exc).__name__)
            await msg.reply_text('Não foi possível verificar sua permissão.', do_quote=True)
            return
        if role not in ('administrator', 'creator', 'owner'):
            await msg.reply_text('Comando reservado aos administradores do grupo.', do_quote=True)
            return
        text = (getattr(msg,'text',None) or '').split(maxsplit=1)
        name = text[0].split('@',1)[0].casefold()
        param = text[1].strip().casefold() if len(text)>1 else 'status'
        param = 'on' if name == '/trs1' else param
        if param in ('1','ligar','ativar'): param='on'
        if param in ('0','desligar','desativar'): param='off'
        if param in ('on', 'off'):
            if param == 'on' and not self.ready:
                await msg.reply_text('Transcrição indisponível: verifique a configuração e o modelo.', do_quote=True)
                return
            async with self.trs_lock:
                new_state = dict(self.trs_groups)
                new_state[str(chat.id)] = param == 'on'
                try:
                    await asyncio.to_thread(save_trs_state, self.trs_state_path, new_state)
                except (OSError, ValueError, TypeError) as exc:
                    LOG.error('%s control_save_failed | class=%s',TAG,type(exc).__name__)
                    await msg.reply_text('Erro ao salvar o estado da transcrição.',do_quote=True)
                    return
                self.trs_groups = new_state
                self._trs_broken_state = False
            LOG.info('%s control | mode=%s chat=%s', TAG, param, chat.id)
            await msg.reply_text('Transcrição automática ativada.' if param == 'on' else
                                 'Transcrição automática desativada. Nenhuma nova transcrição será iniciada.',
                                 do_quote=True)
            return
        if param in ('status','quota','cota','limites'):
            status = 'ativada' if self.trs_is_on(chat.id) else 'desativada'
            budget = await asyncio.to_thread(local_budget_status, self.data_dir,
                max_calls=self.cloud_max_calls, max_seconds=self.cloud_max_seconds)
            reset_seconds = int(86400 - (time.time() % 86400))
            h, rem = divmod(reset_seconds,3600)
            m = rem//60
            budget_text = (f"Orçamento local: {budget['remaining_calls']}/{self.cloud_max_calls} requisições, "
                           f"{budget['remaining_seconds']}/{self.cloud_max_seconds} segundos reserváveis."
                           if budget['valid'] else 'Orçamento local: leitura indisponível.')
            cooldown = max(0, int(self.cloud_pause_until - time.monotonic()))
            reply = (f'Transcrição: {status}.\n'
                     f'Provedor: {self.provider}.\n'
                     f'{budget_text}\n'
                     f'Renovação do contador local: aproximadamente {h}h{m:02d}min (00:00 UTC).\n'
                     f'Cooldown local da Groq: {cooldown}s.\n'
                     'A cota real da Groq é controlada pelo provedor; desligar não a reinicia.')
            await msg.reply_text(reply,do_quote=True)
            return
        await msg.reply_text('Use /trs1, /trs on, /trs off ou /trs status.',do_quote=True)

    def _skip(self, reason: str, chat_id: int, *, duration=None, size=None):
        # Debugging without storing sender identity, content, URLs or credentials.
        # Bound the log volume of repeated reasons per group.
        now = time.monotonic()
        key = (reason, int(chat_id))
        if now - self._last_skip.get(key, -1e9) > 120:
            self._last_skip[key] = now
            LOG.info('%s skip | reason=%s chat=%d duration=%s size=%s',
                     TAG, reason, chat_id, duration, size)
        if len(self._last_skip) > 300:
            self._last_skip.clear()

    async def on_message_guarded(self, update, context):
        try:
            await self.on_message(update, context)
        except Exception as exc:
            # Record actual failure rather than generic TypeError in global error handler.
            import traceback
            tb = traceback.extract_tb(exc.__traceback__)
            last = tb[-1] if tb else None
            LOG.error('%s handler_error | class=%s site=%s:%s', TAG,
                      type(exc).__name__, Path(last.filename).name if last else '?',
                      last.lineno if last else '?')

    async def on_message(self, update, context):
        if getattr(update, 'edited_message', None) is not None:
            return
        msg = getattr(update, 'effective_message', None)
        chat = getattr(update, 'effective_chat', None)
        if not msg or not chat or getattr(chat, 'type', '') not in ('group', 'supergroup'):
            return
        attachment = getattr(msg, 'voice', None) or getattr(msg, 'audio', None)
        if attachment is None or not getattr(attachment, 'file_id', None):
            return
        if not self.ready:
            self._skip('module_not_ready', chat.id)
            return
        if chat.id not in self.allowed:
            self._skip('group_not_authorized', chat.id)
            return
        if not self.trs_is_on(chat.id):
            return
        if getattr(getattr(msg, 'from_user', None), 'is_bot', False):
            return
        original_duration = getattr(attachment, 'duration', None)
        duration = normalized_duration_seconds(original_duration)
        size = getattr(attachment, 'file_size', None)
        # PTB_TIMEDELTA and PTB 22.2+ may return datetime.timedelta.
        # Zero seconds is possible for very short voice messages; only reject
        # invalid metadata and durations strictly exceeding the configured cap.
        if original_duration is not None and (duration is None or duration > self.max_seconds):
            self._skip('duration_limit', chat.id, duration=original_duration, size=size)
            return
        if size is not None and (not isinstance(size, int) or size > self.max_bytes):
            self._skip('size_limit', chat.id, duration=duration, size=size)
            return
        key = (int(chat.id), int(msg.message_id))
        if key in self._seen:
            return
        if self.pending >= self.max_pending:
            self._skip('queue_full', chat.id, duration=duration, size=size)
            return
        self._seen.add(key)
        self._seen_order.append(key)
        if len(self._seen_order) > 2048:
            self._seen.discard(self._seen_order.popleft())
        self.pending += 1
        LOG.info('%s accepted | chat=%d message=%d kind=%s duration=%s bytes=%s queue=%d',
                 TAG, chat.id, msg.message_id, 'voice' if getattr(msg, 'voice', None) else 'audio',
                 duration, size, self.pending)
        try:
            self.app.create_task(self._process(msg, attachment, duration),
                                 name=f'autotranscribe:{chat.id}:{msg.message_id}')
        except Exception as exc:
            self.pending = max(0, self.pending-1)
            self._seen.discard(key)
            LOG.error('%s task_create_failed | class=%s', TAG, type(exc).__name__)
            raise

    async def _process(self, msg, attachment, duration):
        """Bounded two-stage pipeline: parallel Telegram downloads / Groq;
        local CPU-bound inference stays single-worker and off the event loop.
        The text reply is sent exactly once and is never logged.
        """
        t0 = time.monotonic()
        stage = 'queued'
        queue_wait = fetch_elapsed = infer_elapsed = reply_elapsed = 0.0
        try:
            if not self.trs_is_on(msg.chat_id):
                LOG.info('%s aborted_off | stage=%s message=%d', TAG, stage, msg.message_id)
                return
            if self.tmp_dir.is_symlink():
                raise RuntimeError('temporary directory is symlink')
            self.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(prefix='at594_', dir=self.tmp_dir) as tmp:
                suffix = cloud_audio_suffix(attachment, bool(getattr(msg, 'voice', None)))
                path = Path(tmp) / ('source' + (suffix or '.bin'))
                stage = 'download_wait'
                async with self.download_semaphore:
                    queue_wait = time.monotonic() - t0
                    fetch_started = time.monotonic()
                    stage = 'get_file'
                    botfile = await asyncio.wait_for(self.app.bot.get_file(attachment.file_id), timeout=25)
                    remote_size = getattr(botfile, 'file_size', None)
                    if remote_size and remote_size > self.max_bytes:
                        self._skip('remote_size_limit', msg.chat_id, size=remote_size)
                        return
                    stage = 'download'
                    await asyncio.wait_for(botfile.download_to_drive(custom_path=path), timeout=60)
                    fetch_elapsed = time.monotonic() - fetch_started
                    actual = path.stat().st_size
                    if not actual or actual > self.max_bytes:
                        self._skip('downloaded_size_invalid', msg.chat_id, size=actual)
                        return
                LOG.info('%s downloaded | message=%d bytes=%d queue_wait=%.2fs fetch=%.2fs elapsed=%.2fs',
                         TAG, msg.message_id, actual, queue_wait, fetch_elapsed, time.monotonic() - t0)
                if not self.trs_is_on(msg.chat_id):
                    LOG.info('%s aborted_off | stage=downloaded message=%d', TAG, msg.message_id)
                    return
                stage = 'inference'
                provider_used = 'local'
                data = None
                infer_started = time.monotonic()
                if (self.provider == 'hybrid' and self.cloud_key and suffix
                        and time.monotonic() >= self.cloud_pause_until):
                    try:
                        async with self.cloud_semaphore:
                            # A concurrent request may have opened a 429/auth circuit.
                            if self.trs_is_on(msg.chat_id) and time.monotonic() >= self.cloud_pause_until:
                                data = await self._cloud(path, duration)
                                provider_used = 'groq'
                    except GroqThrottled as exc:
                        LOG.warning('%s cloud_fallback | reason=%s message=%d', TAG, str(exc), msg.message_id)
                    except Exception as exc:
                        LOG.warning('%s cloud_fallback | class=%s message=%d', TAG, type(exc).__name__, msg.message_id)
                if data is None:
                    if not self.trs_is_on(msg.chat_id):
                        LOG.info('%s aborted_off | stage=local_wait message=%d', TAG, msg.message_id)
                        return
                    stage = 'local_wait'
                    async with self.semaphore:
                        if not self.trs_is_on(msg.chat_id):
                            LOG.info('%s aborted_off | stage=local_queue message=%d', TAG, msg.message_id)
                            return
                        stage = 'local_inference'
                        data = await self._local(path, Path(tmp))
                infer_elapsed = time.monotonic() - infer_started
                if not transcript_credible(data):
                    LOG.warning('%s rejected_low_confidence | message=%d provider=%s', TAG, msg.message_id, provider_used)
                    return
                segments = safe_segments(data)
                if not segments:
                    LOG.info('%s no_speech | message=%d elapsed=%.2fs', TAG, msg.message_id, time.monotonic()-t0)
                    return
                if not self.trs_is_on(msg.chat_id):
                    LOG.info('%s aborted_off | stage=reply message=%d', TAG, msg.message_id)
                    return
                stage = 'reply'
                reply_started = time.monotonic()
                result = await self._deliver(msg, segments, None, duration)
                reply_elapsed = time.monotonic() - reply_started
                LOG.info('%s done | message=%d elapsed=%.2fs queue_wait=%.2fs fetch=%.2fs inference=%.2fs reply_elapsed=%.2fs segments=%d reply=%s provider=%s',
                         TAG, msg.message_id, time.monotonic()-t0, queue_wait, fetch_elapsed,
                         infer_elapsed, reply_elapsed, len(segments), result, provider_used)
        except asyncio.CancelledError:
            LOG.warning('%s cancelled | stage=%s message=%d', TAG, stage, msg.message_id)
            raise
        except Exception as exc:
            LOG.warning('%s failed | stage=%s class=%s area=%s chat=%s message=%s elapsed=%.2fs',
                        TAG, stage, type(exc).__name__, _failure_tag(exc),
                        msg.chat_id, msg.message_id, time.monotonic()-t0)
        finally:
            self.pending = max(0, self.pending - 1)

    async def _cloud(self, path, duration):
        if not self.cloud_key:
            raise GroqThrottled('no_key')
        async with self.cloud_budget_lock:
            ok = await asyncio.to_thread(
                cloud_budget_reserve,
                self.tmp_dir.parent,
                duration,
                max_calls=self.cloud_max_calls,
                max_seconds=self.cloud_max_seconds,
            )
        if not ok:
            raise GroqThrottled('daily_budget')
        import httpx
        t0 = time.monotonic()
        # No remote service ever receives a transcript or group ID, only the audio.
        # Filename and contents have size caps and do not contain user identifiers.
        raw = await asyncio.to_thread(path.read_bytes)
        if not raw or len(raw) > self.max_bytes:
            raise GroqThrottled('audio_size')
        form = {'model': self.cloud_model, 'response_format': 'verbose_json', 'temperature': '0'}
        if re.fullmatch(r'[a-z]{2}', self.language):
            form['language'] = self.language
        timeout = httpx.Timeout(14.0, connect=3.0, read=11.0, write=8.0, pool=2.0)
        LOG.info('%s cloud_request | bytes=%d model=%s', TAG, len(raw), self.cloud_model)
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(
                    'https://api.groq.com/openai/v1/audio/transcriptions',
                    headers={'Authorization': 'Bearer ' + self.cloud_key},
                    data=form,
                    files={'file': ('voice' + path.suffix, raw, 'application/octet-stream')},
                )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise GroqThrottled('transport_' + type(exc).__name__) from None
        if response.status_code == 429:
            self.cloud_pause_until = time.monotonic() + 900
            raise GroqThrottled('http429_cooldown')
        if response.status_code in (401, 403):
            self.cloud_pause_until = time.monotonic() + 3600
            raise GroqThrottled('http_auth')
        if not response.is_success:
            raise GroqThrottled('http_' + str(response.status_code))
        if len(response.content) > 4 * 1024 * 1024:
            raise GroqThrottled('oversized_response')
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise GroqThrottled('invalid_json') from None
        if not isinstance(data, dict):
            raise GroqThrottled('invalid_format')
        LOG.info('%s process_ok | stage=groq elapsed=%.2fs', TAG, time.monotonic()-t0)
        if not transcript_credible(data):
            # No local fallback here: no speech/low confidence should not be guessed.
            return {'segments': []}
        return data

    async def _local(self, path, tmp):
        wav = tmp / 'speech.wav'
        await self._command([self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
                             '-threads', '1', '-i', str(path), '-t', str(self.max_seconds + 1), '-vn',
                             '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(wav)],
                            timeout=min(65, self.timeout), stage='ffmpeg')
        if not wav.is_file() or wav.stat().st_size <= 44:
            raise RuntimeError('no decoded audio bytes')
        LOG.info('%s decoded | wav_bytes=%d', TAG, wav.stat().st_size)
        out = tmp / 'whisper_result'
        lang = self.language if re.fullmatch('[a-z]{2}', self.language) else 'auto'
        prefix = [shutil.which('nice'), '-n', '10'] if shutil.which('nice') else []
        await self._command(prefix + [self.bin, '-m', self.model, '-f', str(wav),
                             '-t', str(self.threads), '-l', lang, '-nf', '-sns', '-tp', '0', '-oj', '-otxt',
                             '-of', str(out), '-np'], timeout=self.timeout, stage='whisper')
        fp = out.with_suffix('.json')
        if fp.is_file() and 0 < fp.stat().st_size <= 4 * 1024 * 1024:
            data = json.loads(await asyncio.to_thread(fp.read_text, 'utf-8'))
            if safe_segments(data):
                return data
        # Some whisper.cpp releases/outputs differ. The plain text is generated
        # by the same recognizer; it is not synthesized or guessed.
        text_path = out.with_suffix('.txt')
        if text_path.is_file() and 0 < text_path.stat().st_size <= 4 * 1024 * 1024:
            raw = await asyncio.to_thread(text_path.read_text, 'utf-8')
            raw = raw.strip()
            if raw:
                return {'text': raw}
        return {'segments': []}

    async def _command(self, args, timeout, *, stage):
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                     stderr=asyncio.subprocess.PIPE,
                                                     start_new_session=True)
        started = time.monotonic()
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except (TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
            await proc.communicate()
            LOG.warning('%s process_timeout_or_cancel | stage=%s timeout=%ss', TAG, stage, timeout)
            raise
        if proc.returncode:
            # Keep stderr private: tool output may echo sensitive audio metadata.
            LOG.warning('%s subprocess_failure | stage=%s returncode=%d stderr_bytes=%d elapsed=%.2fs',
                        TAG, stage, proc.returncode, len(stderr or b''), time.monotonic()-started)
            raise RuntimeError(f'{stage} exit={proc.returncode}')
        LOG.info('%s process_ok | stage=%s elapsed=%.2fs', TAG, stage, time.monotonic()-started)

    async def _deliver(self, message, segments, language, duration):
        full = render(segments)
        if not full:
            return 'empty'
        if len(full.encode('utf-16-le')) // 2 <= 3800:
            await message.reply_text(full, do_quote=True, read_timeout=25, write_timeout=25)
            return 'text'
        stream = io.BytesIO(full.encode('utf-8'))
        stream.name = f'Transcricao_{message.chat_id}_{message.message_id}.txt'
        await message.reply_document(document=stream, filename=stream.name, do_quote=True,
                                     read_timeout=25, write_timeout=40)
        return 'document'


def install_auto_transcribe(app):
    agent = AutoTranscriber(app)
    agent.install()
    return agent
