"""Complete, paginated command directory based on registered Telegram handlers.

The catalogue contains usage + explanation; handler introspection filters out commands
not actually installed by this bot. An unlisted new extension is still shown.
No network calls, privilege escalations or group database lookups are required.
"""
from __future__ import annotations

from dataclasses import dataclass
import html

MAX_PAGE_CHARS = 2800
MAX_PAGE_ENTRIES = 11

@dataclass(frozen=True)
class Entry:
    name: str
    usage: str
    detail: str
    admin: bool = False


# A human-maintained explanation for every known registered command.
# Category grouping is presentation only. A live handler always decides access.
CATALOG: tuple[tuple[str, tuple[Entry, ...]], ...] = (
    ('ESSENTIALS', (
        Entry('start', '/start', 'Open the welcome screen and group setup.'),
        Entry('help', '/help [all|category|command]', 'Complete command directory, examples, and navigation.'),
        Entry('id', '/id', 'Show your Telegram user ID and the current chat ID.'),
        Entry('panel', '/panel', 'Open group or screen controls. Some actions require admin rights.'),
        Entry('groups', '/groups', 'Choose a group to configure in the private chat.', True),
        Entry('errors', '/errors [clear]', 'Show group errors or mark them resolved (clear: admin).', True),
        Entry('report', '/report', 'Show deletion totals and pending media jobs.', True),
        Entry('perf', '/perf', 'View event-loop, memory, queue and service performance.'),
    )),
    ('MUSIC & VOICE', (
        Entry('play', '/play song title | HTTPS_URL', 'Queue music from YouTube or SoundCloud for the group call.'),
        Entry('music', '/music song title | HTTPS_URL', 'Send MP3 audio with an album-cover image.'),
        Entry('queue', '/queue', 'List scheduled music tracks.'),
        Entry('nowplaying', '/nowplaying', 'Show the current music track.'),
        Entry('pause', '/pause', 'Pause playback in the group call.', True),
        Entry('resume', '/resume', 'Resume paused call music.', True),
        Entry('skip', '/skip', 'Skip the active track and play the next one.', True),
        Entry('stop', '/stop', 'Stop music and clear the current queue.', True),
        Entry('volume', '/volume 70', 'Adjust call output volume from 1 to 200.', True),
        Entry('playtime', '/playtime 30m | off', 'Set or disable the maximum duration per music track.', True),
        Entry('call', '/call join | auto | leave | status', 'Control the group voice companion and inspect connection.', True),
        Entry('callhealth', '/callhealth', 'Show call ownership and voice-worker health.'),
        Entry('shipcover', '/shipcover URL | remove | status', 'Owner-only bot icon for the ship result card.', True),
    )),
    ('VIDEO & SCREEN', (
        Entry('screen', '/screen URL | fast URL | photo URL 45 | upload | status | panel | forward 10 | back 10 | seek 01:30 | next | pause | resume | stop | optimize auto', 'Broadcast public media or an uploaded MP4 and control playback.'),
        Entry('download', '/download HTTPS_URL', 'Download public images/videos with progress and status.', True),
        Entry('screencover', '/screencover HTTPS_IMAGE_URL | status | off', 'Owner-only cover for the screen/Telegraph status page.', True),
    )),
    ('PVP ARENA', (
        Entry('bet', '/bet @player 50', 'Choose a game with vertical buttons using virtual points.'),
        Entry('duel', '/duel @player 50', 'Alias for /bet; reply or @username.'),
        Entry('betcover', '/betcover HTTPS_IMAGE_URL | status | off', 'Group-admin cover for the Telegraph game archive.'),
        Entry('betgames', '/betgames', 'Explore all 15 PvP game modes.'),
        Entry('betbalance', '/betbalance', 'View virtual balance and win/loss/draw record.'),
        Entry('bethistory', '/bethistory', 'View previous match IDs and results.'),
        Entry('betrank', '/betrank', 'Show the group PvP leaderboard.'),
        Entry('betcancel', '/betcancel MATCH_ID', 'Cancel your pending challenge and restore reserved points.'),
        Entry('betverify', '/betverify MATCH_ID', 'Check published game outcome against its revealed seed and SHA-256 commitment.'),
    )),
    ('PARTY & GAMES', (
        Entry('ttt', '/ttt', 'Start a two-player tic-tac-toe game.'),
        Entry('coin', '/coin', 'Flip a coin in the group.'),
        Entry('quiz', '/quiz easy | medium | hard | random | write', 'Reviewed reasoning questions or a written justification quiz.'),
        Entry('party', '/party pulse | challenge | pick A | B | mood cinematic | vote', 'Interactive party games and vote-to-skip activities.'),
        Entry('games', '/games on | off | status', 'Enable, disable or check group games.', True),
    )),
    ('MODERATION', (
        Entry('delc', '/delc 7m | off | status', 'Set timed deletion of selected media types.', True),
        Entry('types', '/types photo video sticker animation', 'Choose which media types are deleted.', True),
        Entry('antidelete', '/antidelete USER_ID on | off | list', 'Exempt a user from automatic media deletion.', True),
        Entry('reports', '/reports on | off | status', 'Enable or disable Arabic moderation reports.', True),
    )),
    ('PUBLICATIONS', (
        Entry('news', '/news 5m | now | off | status', 'Schedule or publish sourced news with article links.', True),
        Entry('videonews', '/videonews 30m | now | off', 'Publish short sourced news and technology videos.', True),
        Entry('headlines', '/headlines 15m | now | off', 'Publish short world news headlines.', True),
        Entry('cyber', '/cyber 20m | now | off', 'Publish cybersecurity briefings.', True),
        Entry('science', '/science 25m | now | off', 'Publish science and research headlines.', True),
        Entry('history', '/history 1h | now | off', 'Publish historical events from Wikimedia.', True),
        Entry('brain', '/brain 20m | now | off', 'Publish difficult trivia questions.', True),
        Entry('f', '/f now | 1h | off', 'Publicar ou programar citações filosóficas de fontes públicas.', True),
        Entry('fcover', '/fcover URL | status | off', 'Banner superior da filosofia; aceita responder à foto.', True),
        Entry('fportrait', '/fportrait URL | status | off', 'Retrato esquerdo da filosofia; aceita responder à foto.', True),
        Entry('ship','/ship @user1 @user2','Random compatibility image for known group members.'),
        Entry('ranking','/ranking','Top ten XP leaderboard.'),
        Entry('wcover', '/wcover HTTPS_IMAGE_URL | remove | status', 'Owner-only ranking header cover.', True),
        Entry('visualcover', '/visualcover xp|level|ranking|philosophy|admin URL|remove|status', 'Owner-only visual background cover manager.', True),
        Entry('xpcover', '/xpcover HTTPS_IMAGE_URL | remove | status', 'Owner-only Telegraph cover for XP pages.', True),
        Entry('shitpost', '/shitpost 15m | off', 'Schedule short cinematic video edits.', True),
        Entry('memes', '/memes 15m | off', 'Alias for /shitpost.', True),
        Entry('facts', '/facts 15m | off', 'Schedule sourced encyclopedic facts.', True),
        Entry('debate', '/debate 30m | off', 'Schedule discussion topics.', True),
        Entry('automation', '/automation status | off', 'Inspect or stop automated publication schedules.', True),
    )),
)


def registered_commands(application) -> frozenset[str]:
    """Read the actual PTB CommandHandler.commands sets without importing PTB."""
    result = set()
    groups = getattr(application, 'handlers', {})
    values = groups.values() if isinstance(groups, dict) else ()
    for handlers in values:
        for handler in handlers:
            if handler.__class__.__name__ != 'CommandHandler':
                continue
            for command in getattr(handler, 'commands', ()):
                if isinstance(command, str):
                    result.add(command.lower())
    return frozenset(result)


def catalog_groups(application):
    names = registered_commands(application)
    found = set()
    result = []
    for title, entries in CATALOG:
        matches = [entry for entry in entries if entry.name in names]
        if matches:
            result.append((title, tuple(matches)))
            found.update(entry.name for entry in matches)
    extras = sorted(names - found)
    if extras:
        result.append(('ADDITIONAL COMMANDS', tuple(
            Entry(name, '/' + name, 'Extension command registered by the running bot; usage depends on its module.')
            for name in extras)))
    return tuple(result)


def _entry(entry):
    safe_usage = html.escape(entry.usage, quote=False)
    safe_detail = html.escape(entry.detail, quote=False)
    admin = '  <i>[Admin]</i>' if entry.admin else ''
    return f'<b>{safe_usage}</b>{admin}\n{safe_detail}'


def build_pages(application, *, max_chars=MAX_PAGE_CHARS, max_entries=MAX_PAGE_ENTRIES):
    """Return numbered HTML pages, respecting Telegram's strict 4096-char cap."""
    groups = catalog_groups(application)
    lines_pages = []
    lines, count, size = [], 0, 0
    def flush():
        nonlocal lines, count, size
        if lines:
            lines_pages.append('\n\n'.join(lines))
            lines, count, size = [], 0, 0
    for title, entries in groups:
        title_line = f'<b>{html.escape(title)}</b>'
        for i, entry in enumerate(entries):
            chunk = (_entry(entry) if i else title_line + '\n\n' + _entry(entry))
            # New page inherits its own section header.
            if (count >= max_entries or (size + len(chunk) + 3 > max_chars and count)):
                flush()
                chunk = title_line + ' <i>(continued)</i>\n\n' + _entry(entry)
            lines.append(chunk)
            count += 1
            size += len(chunk) + 2
    flush()
    if not lines_pages:
        lines_pages = ['No commands are registered.']
    total = len(lines_pages)
    total_cmd = len(registered_commands(application))
    pages = []
    for index, body in enumerate(lines_pages):
        top = (f'<b>MEDIA GUARD  |  COMMAND CENTER</b>\n'
               f'<code>DIRECTORY {index + 1:02d}/{total:02d}    COMMANDS {total_cmd}</code>\n'
               '━━━━━━━━━━━━━━━━━━━━\n\n')
        footer = ('\n\n<i>Admin = group administrator permission required for the described action. '
                  'Use /help all for the full directory.</i>')
        content = top + body + footer
        if len(content) > 4096:
            raise ValueError('Command directory page exceeds Telegram text limit')
        pages.append(content)
    return tuple(pages)


def find_page(application, key):
    """Find page for a category title or command name."""
    key = str(key or '').strip().lower().lstrip('/')
    if not key:
        return 0
    groups = catalog_groups(application)
    chosen = next((x for x in groups if x[0].lower() == key or
                   x[0].lower().replace(' & ', '').replace(' ', '') == key or
                   any(e.name == key for e in x[1])), None)
    if chosen is None:
        raise ValueError('Unknown command or category. Use /help to browse all commands.')
    target = chosen[1][0].usage if key not in {x.name for x in chosen[1]} else next(
        e.usage for e in chosen[1] if e.name == key)
    needle = '<b>' + html.escape(target, quote=False) + '</b>'
    for index, page in enumerate(build_pages(application)):
        if needle in page:
            return index
    return 0
