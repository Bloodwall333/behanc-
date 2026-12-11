"""BEHANC 6.28.05 | /log: recent actionable events + measured latency summary.

One document in the invoking authorized group; only the owner's clickable mention
in the caption. The scanner executes in a worker thread, doesn't mutate logs,
and never reads sessions, DB, or .env. No intermediate Telegram messages.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from html import escape
import gzip
import logging
import os
from pathlib import Path
import re
import tempfile
from time import monotonic
from zoneinfo import ZoneInfo

from telegram import InputFile
from telegram.constants import ParseMode
from telegram.ext import CommandHandler

LOG = logging.getLogger("media_guard.log101")
TZ = ZoneInfo("America/Bahia")
OWNER_MIN_INTERVAL = 15.0
DEFAULT_HOURS = 24
MAX_HOURS = 168
MAX_FILES = 100
MAX_TOTAL_READ = 64 * 1024 * 1024
MAX_PER_FILE = 16 * 1024 * 1024
MAX_GZ_DECODE = 16 * 1024 * 1024
MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_EVENT_BYTES = 8_000
MAX_EXAMPLES_PER_CATEGORY = 40
MAX_LATENCY_SAMPLES_PER_STAGE = 10_000

FILE_PATTERN = re.compile(r"(?:\.log(?:\.\d+)?|\.log\.gz)$", re.I)
ENTRY = re.compile(r"^(?P<dt>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:[,.]\d{1,6})?\s*\|\s*(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*\|\s*(?P<body>.*)$", re.I)
MS = re.compile(r"\b(?:ms|latency_ms|elapsed_ms|duration_ms)\s*=\s*(\d+(?:\.\d+)?)\b", re.I)
SLOW = re.compile(r"\bSLOW\s+([\w.\-/:]+)", re.I)
STAGE = re.compile(r"\bstage\s*=\s*([\w.\-/:]+)", re.I)
TIME_S = re.compile(r"\b(?:source_wait|elapsed)\s*=\s*(\d+(?:\.\d+)?)s\b", re.I)
READY = re.compile(r"\bsource ready after\s+(\d+(?:\.\d+)?)s\b", re.I)

# Masks used before any logged text becomes part of the exported report.
BOT_TOKEN = re.compile(r"(?<!\w)\d{5,15}:[A-Za-z0-9_-]{25,}")
API_TOKEN = re.compile(r"(?<![\w-])(?:sk-or-v1-|sk-proj-|sk-|gsk_|AIza|AQ\.)[A-Za-z0-9_\-]{14,}")
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{8,}\b")
SECRET = re.compile(r"(?i)(\b[\w-]*(?:api_?key|token|password|passwd|secret|api_?hash|authorization|session_string|session_token|client_secret)[\w-]*\b\s*[=:]\s*)(?:[\"']?)([^\s,;&}\"']+)")
BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9_.+\-/=]{10,}")
URL_SECRET = re.compile(r"(?i)([?&](?:token|api_key|key|secret|auth|signature|access_token)=)[^&#\s]+")
JSON_SECRET = re.compile(r'''(?i)(["'](?:api_?key|token|password|secret|authorization|session_string)["']\s*:\s*["'])[^"']+(["'])''')

CATEGORIES = (
    ("CODIGO", "EXCECOES E ERROS DE CODIGO"),
    ("CHAMADAS", "CHAMADAS / SCREEN / VOZ"),
    ("IA", "INTELIGENCIA ARTIFICIAL / PROVEDORES"),
    ("EXTERNOS", "REDE / APIS / SERVICOS EXTERNOS"),
    ("INTERNOS", "ERROS INTERNOS / TELEGRAM"),
    ("LATENCIA", "LATENCIA / TEMPOS ELEVADOS"),
    ("AVISOS", "OUTROS AVISOS RELEVANTES"),
)


def redact_line(line: str) -> str:
    line = BOT_TOKEN.sub("[TOKEN_OCULTO]", line)
    line = API_TOKEN.sub("[CHAVE_OCULTA]", line)
    line = JWT.sub("[JWT_OCULTO]", line)
    line = BEARER.sub(r"\1 [AUTORIZACAO_OCULTA]", line)
    line = URL_SECRET.sub(r"\1[OCULTO]", line)
    line = SECRET.sub(r"\1[OCULTO]", line)
    line = JSON_SECRET.sub(r"\1[OCULTO]\2", line)
    return line.replace("\x00", "")


def enumerate_logs(root: Path, log_dir: Path) -> list[Path]:
    root = root.resolve()
    candidates: dict[str, Path] = {}
    bases = [root / "logs"]
    if log_dir.resolve().is_relative_to(root):
        bases.insert(0, log_dir.resolve())
    for base in bases:
        if not base.is_dir() or base.is_symlink():
            continue
        stream = (p for p in base.rglob("*") if len(p.relative_to(base).parts) <= 5)
        for path in stream:
            try:
                rel = path.relative_to(root)
                if (path.is_file() and not path.is_symlink()
                        and not any(part.startswith(".") for part in rel.parts)
                        and not any(part in {"venv", ".venv", "node_modules", "sessions", "secrets", "__pycache__"} for part in rel.parts)
                        and FILE_PATTERN.search(path.name)):
                    candidates[str(path)] = path
            except (OSError, ValueError):
                continue
    def safe_mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0
    return sorted(candidates.values(), key=lambda p: (safe_mtime(p), str(p)))[-MAX_FILES:]


def _iter_lines(path: Path, cap: int, totals: Counter):
    """Read a bounded binary *tail* of text, or bounded decompressed gzip input."""
    if path.name.lower().endswith(".gz"):
        # Refuse large archives; old compressed logs shouldn't monopolize the bot.
        if path.stat().st_size > MAX_PER_FILE:
            totals["archives_skipped"] += 1
            return
        decoded = 0
        with gzip.open(path, "rb") as f:
            while decoded < min(cap, MAX_GZ_DECODE):
                chunk = f.readline(min(65_536, cap - decoded))
                if not chunk:
                    return
                decoded += len(chunk)
                totals["bytes_scanned"] += len(chunk)
                if chunk.endswith(b"\n"):
                    yield chunk.decode("utf-8", errors="replace")
            totals["inputs_partial"] += 1
        return
    size = path.stat().st_size
    with path.open("rb") as f:
        skipped = max(0, size - cap)
        if skipped:
            f.seek(skipped)
            f.readline()  # skip incomplete first line
            totals["inputs_partial"] += 1
        read = 0
        while read < cap:
            chunk = f.readline(min(65_536, cap - read))
            if not chunk:
                break
            read += len(chunk)
            totals["bytes_scanned"] += len(chunk)
            if chunk.endswith(b"\n"):
                yield chunk.decode("utf-8", errors="replace")


def _category(header: str, event: str, level: str) -> str | None:
    lo = event.lower()
    if ("traceback (most recent call last)" in lo or "attributeerror:" in lo
            or "typeerror:" in lo or "syntaxerror:" in lo or "indentationerror:" in lo
            or "nameerror:" in lo or "unhandled exception" in lo
            or "exception in callback" in lo or "exception was never retrieved" in lo):
        return "CODIGO"
    if any(x in lo for x in ("call engine stopped", "workerunavailable", "exit=139", "screen restore failed",
                            "could not restore listener audio", "voice join failed", "call_disconnected",
                            "publication=not_advertised", "screen | recovery_failed", "no playable video")):
        return "CHAMADAS"
    if ("ai request" in lo and ("http_" in lo or "status=output_" in lo or "status=error" in lo)) or (
            any(x in lo for x in ("groq", "openrouter", "gemini")) and any(x in lo for x in ("http_404", "http_429", "output_truncated", "exhausted", "timeout", "failed"))):
        return "IA"
    if any(x in lo for x in ("http 403", "http 404", "http 429", "request timed out", "connection reset", "dns error",
                            "networkerror", "network error", "readtimeout", "connecttimeout", "rss", "wikimedia")) and (
            level in ("ERROR", "CRITICAL", "WARNING") or any(x in lo for x in ("failed", "denied", "blocked", "http 403", "http 404", "http 429"))):
        return "EXTERNOS"
    if level in ("ERROR", "CRITICAL") or "issue recorded" in lo:
        return "INTERNOS"
    if "slow " in lo or "media timing" in lo or "source ready after" in lo or "latency_ms=" in lo:
        return "LATENCIA"
    if level == "WARNING":
        return "AVISOS"
    return None


def _metric(header: str) -> tuple[str, float] | None:
    # A successful long-poll is waiting for updates, not evidence of latency.
    low = header.lower()
    if "telegram/getupdates" in low and "failed=0" in low:
        return None
    slow = SLOW.search(header)
    if slow:
        match = MS.search(header)
        return (slow.group(1), float(match.group(1))) if match else None
    stage = STAGE.search(header)
    sec = TIME_S.search(header)
    if stage and sec:
        return ("media/" + stage.group(1), float(sec.group(1)) * 1000)
    ready = READY.search(header)
    if ready:
        return ("screen/source_ready", float(ready.group(1)) * 1000)
    match = re.search(r"\blatency_ms=(\d+(?:\.\d+)?)", header, re.I)
    if match:
        prefix = header.split(" | ")[-1][:64]
        return ("handler/" + re.sub(r"[^A-Za-z0-9_./-]", "_", prefix.split(" | ")[0])[:40], float(match.group(1)))
    return None


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = (len(ordered) - 1) * p
    left = int(index)
    fraction = index - left
    return ordered[left] * (1 - fraction) + ordered[min(left + 1, len(ordered) - 1)] * fraction


def collect(root: Path, log_dir: Path, destination: Path, *, hours: int = DEFAULT_HOURS,
            now: datetime | None = None) -> dict:
    """Bounded recent-only event report; no arbitrary INFO line history."""
    if not 1 <= hours <= MAX_HOURS:
        raise ValueError("hours must be in 1..168")
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)
    since = now - timedelta(hours=hours)
    totals = Counter()
    by_cat = Counter()
    examples = {cat: deque(maxlen=MAX_EXAMPLES_PER_CATEGORY) for cat, _ in CATEGORIES}
    latencies: dict[str, list[float]] = defaultdict(list)
    lat_counts = Counter()
    lat_sums = Counter()
    lat_max = defaultdict(float)
    perf_last = None
    filelist = enumerate_logs(root, log_dir)
    budget_total = MAX_TOTAL_READ
    seen = set()

    def handle(ts, header, lines, source):
        nonlocal perf_last
        if ts is None or not (since <= ts <= now + timedelta(minutes=2)):
            return
        safe_head = redact_line(header.rstrip())
        content = redact_line("".join(lines).rstrip())[:MAX_EVENT_BYTES]
        # Match duplicate exports and overlapping rotations without duplicating counts.
        fingerprint = (ts.isoformat(), safe_head, content[:200])
        if fingerprint in seen:
            totals["duplicates_ignored"] += 1
            return
        if len(seen) < 150_000:
            seen.add(fingerprint)
        totals["dated_events_in_window"] += 1
        perf = re.search(r"\bPERF63\s*\|\s*events=(\d+).*?tracked_handlers=(\d+)", safe_head)
        if perf and (perf_last is None or ts > perf_last[0]):
            perf_last = (ts, int(perf.group(1)), int(perf.group(2)))
        metric = _metric(safe_head)
        if metric:
            stage, ms = metric
            if ms < 0 or ms > 7 * 24 * 3600 * 1000:
                metric = None
            else:
                lat_counts[stage] += 1
                lat_sums[stage] += ms
                lat_max[stage] = max(lat_max[stage], ms)
                if len(latencies[stage]) < MAX_LATENCY_SAMPLES_PER_STAGE:
                    latencies[stage].append(ms)
                else:
                    totals["latency_samples_capped"] += 1
                totals["latency_measures"] += 1
        level_match = ENTRY.match(safe_head)
        level = level_match.group("level").upper() if level_match else "INFO"
        # Do not include noise from successful getUpdates in report or warning count.
        if "telegram/getupdates" in safe_head.lower() and "failed=0" in safe_head.lower():
            totals["long_poll_normal_ignored"] += 1
            return
        category = _category(safe_head, content, level)
        if not category:
            return
        by_cat[category] += 1
        record = (ts, source, content)
        examples[category].append(record)

    for path in filelist:
        if budget_total <= 0:
            totals["inputs_partial"] += 1
            break
        try:
            cap = min(MAX_PER_FILE, budget_total)
            mtime = path.stat().st_mtime
            # Do not skip old rotations solely by mtime: copied logs may have recent events.
            ts = None
            head = ""
            parts = []
            size_event = 0
            for line in _iter_lines(path, cap, totals):
                m = ENTRY.match(line)
                if m:
                    if head:
                        handle(ts, head, parts, path.relative_to(root).as_posix())
                    head = line
                    try:
                        ts = datetime.fromisoformat(m.group("dt")).replace(tzinfo=TZ)
                    except ValueError:
                        ts = None
                    parts = [line[:MAX_EVENT_BYTES]]
                    size_event = len(parts[0])
                elif head and size_event < MAX_EVENT_BYTES:
                    snippet = line[:MAX_EVENT_BYTES - size_event]
                    parts.append(snippet)
                    size_event += len(snippet)
            if head:
                handle(ts, head, parts, path.relative_to(root).as_posix())
            # Cap applied to each file and total, even if a file is tiny.
            budget_total -= min(cap, path.stat().st_size)
            totals["files_scanned"] += 1
        except (OSError, ValueError, EOFError, UnicodeError) as exc:
            totals["files_unreadable"] += 1
            LOG.warning("MG105 LOG | input_unreadable type=%s", type(exc).__name__)

    totals["source_files"] = len(filelist)
    output = [
        "BEHANC | DIAGNOSTICO SELETIVO DE EVENTOS RECENTES",
        f"Gerado: {now.isoformat(timespec='seconds')}",
        f"Janela: ultimas {hours}h | Inicio: {since.isoformat(timespec='seconds')}",
        "Escopo: erros internos/externos, excecoes, chamadas, IA, latencia e avisos relevantes.",
        "Este arquivo NAO exporta todo o historico ou INFO rotineiros.",
        "p50/p95 usam somente tempos efetivamente registrados (predominam alertas SLOW).",
        "Nao representam todas as requisicoes, FPS remoto ou latencia WebRTC.",
        "Credenciais conhecidas mascaradas (best effort); arquivo enviado ao grupo visivel aos membros.",
        "=" * 82,
        "RESUMO",
        f"Fontes localizadas: {len(filelist)} | lidas: {totals['files_scanned']} | parciais: {totals['inputs_partial']}",
        f"Eventos com data na janela: {totals['dated_events_in_window']}",
        f"Eventos relevantes: {sum(by_cat.values())} | medidas de latencia: {totals['latency_measures']}",
        f"Long polling normal ignorado: {totals['long_poll_normal_ignored']}",
    ]
    for cat, title in CATEGORIES:
        output.append(f"{title}: {by_cat[cat]}")
    if totals['files_unreadable']:
        output.append(f"Arquivos ilegíveis: {totals['files_unreadable']}")
    if totals['duplicates_ignored']:
        output.append(f"Eventos duplicados descartados: {totals['duplicates_ignored']}")
    if perf_last:
        output.append(f"Ultimo snapshot PERF63: {perf_last[1]} eventos desde o reinicio | {perf_last[2]} handlers (em {perf_last[0].strftime('%d/%m %H:%M')})")
    output += ["", "=" * 82, "LATENCIA | CONTAGEM E DISTRIBUICAO POR OPERACAO (ms)"]
    if not lat_counts:
        output.append("Nenhuma medida de latencia registrada na janela selecionada.")
    else:
        output.append("Operacao | N | media | p50 | p95 | max | >=2s | >=5s")
        for stage, n in sorted(lat_counts.items(), key=lambda x: (-x[1], x[0]))[:35]:
            sample = latencies[stage]
            p50 = _percentile(sample, .5)
            p95 = _percentile(sample, .95)
            ge2 = sum(v >= 2000 for v in sample)
            ge5 = sum(v >= 5000 for v in sample)
            approx = "*" if n > len(sample) else ""
            output.append(f"{stage[:43]} | {n} | {lat_sums[stage]/n:.0f} | {p50:.0f}{approx} | {p95:.0f}{approx} | {lat_max[stage]:.0f} | {ge2}{approx} | {ge5}{approx}")
        if totals['latency_samples_capped']:
            output.append("* p50/p95 e limiares calculados sobre amostra limitada; N/media/max sao dos eventos lidos.")
        if len(lat_counts) > 35:
            output.append(f"Outras operacoes omitidas: {len(lat_counts) - 35} (contagens gerais preservadas)")

    for cat, title in CATEGORIES:
        output += ["", "=" * 82, f"{title} | TOTAL={by_cat[cat]}"]
        items = sorted(examples[cat], key=lambda x: x[0], reverse=True)
        if not items:
            output.append("Nenhum registro relevante nesta janela.")
        for ts, source, event in items:
            output.append(f"[{ts.strftime('%Y-%m-%d %H:%M:%S')}] {source}")
            output.append(event)
            output.append("-" * 50)
        if by_cat[cat] > len(items):
            output.append(f"[EXIBIDOS {len(items)} EVENTOS MAIS RECENTES DE {by_cat[cat]}; TOTAL ACIMA INCLUI OS DEMAIS]")

    content = "\n".join(output) + "\n"
    raw = content.encode("utf-8", "replace")
    if len(raw) > MAX_REPORT_BYTES:
        # Prefer a complete recent summary over an oversized attachment.
        marker = "\n[RELATORIO TRUNCADO PELO LIMITE DE 2 MiB; CONTAGENS DA JANELA PRESERVADAS NO RESUMO]\n".encode()
        raw = raw[:MAX_REPORT_BYTES - len(marker)]
        # Remove partial UTF-8 and end at prior newline.
        raw = raw[:raw.rfind(b"\n") + 1] + marker
    with destination.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(raw)
        # MG110: ephemeral report; avoid high-latency fsync on PRoot storage.
    return {"files": totals['files_scanned'], "lines": totals['dated_events_in_window'],
            "events": sum(by_cat.values()), "bytes": len(raw), "counts": dict(by_cat),
            "latencies": totals['latency_measures'], "partial": totals['inputs_partial'] > 0}


class LogExporter:
    def __init__(self, service):
        self.service = service
        self.lock = asyncio.Lock()
        self.last_started = 0.0

    @staticmethod
    def owner() -> int:
        from . import handlers
        return int(handlers.OWNER_ID)

    async def command(self, update, context):
        user = update.effective_user
        chat = update.effective_chat
        if user is None or user.id != self.owner() or chat is None or chat.type not in ("group", "supergroup"):
            return
        try:
            row = await self.service.db.query("SELECT active FROM groups WHERE chat_id=?", (chat.id,), one=True)
            if not row or not row["active"]:
                return
        except Exception as exc:
            LOG.warning("MG105 LOG | auth_unavailable type=%s", type(exc).__name__)
            return
        if self.lock.locked() or monotonic() - self.last_started < OWNER_MIN_INTERVAL:
            return
        async with self.lock:
            self.last_started = monotonic()
            root = Path(__file__).resolve().parent.parent
            cfg = getattr(self.service, "config", None)
            configured = getattr(cfg, "log_dir", None)
            log_dir = Path(configured).resolve() if configured else root / "logs"
            try:
                raw_hours = os.environ.get("MG_LOG_WINDOW_HOURS", str(DEFAULT_HOURS))
                try:
                    hours = max(1, min(MAX_HOURS, int(raw_hours)))
                except (TypeError, ValueError):
                    hours = DEFAULT_HOURS
                (root / "data").mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix="mg105_", dir=str(root / "data")) as directory:
                    name = "BEHANC_EVENTOS_RECENTES_" + datetime.now(TZ).strftime("%Y%m%d_%H%M%S") + ".log"
                    output = Path(directory) / name
                    meta = await asyncio.to_thread(collect, root, log_dir, output, hours=hours)
                    owner_id = self.owner()
                    label = ("@" + user.username) if user.username else str(owner_id)
                    caption = f'<a href="tg://user?id={owner_id}">{escape(label)}</a>'
                    with output.open("rb") as stream:
                        await context.bot.send_document(
                            chat_id=chat.id, document=InputFile(stream, filename=name),
                            caption=caption, parse_mode=ParseMode.HTML,
                            disable_content_type_detection=True,
                            read_timeout=100, write_timeout=120, connect_timeout=20, pool_timeout=30,
                        )
                    LOG.info("MG105 LOG | delivered group=%s files=%s relevant=%s latency=%s bytes=%s",
                             chat.id, meta["files"], meta["events"], meta["latencies"], meta["bytes"])
            except Exception as exc:
                LOG.warning("MG105 LOG | delivery_failed type=%s", type(exc).__name__)


def install(app, service):
    exporter = LogExporter(service)
    app.add_handler(CommandHandler("log", exporter.command))
    return exporter
