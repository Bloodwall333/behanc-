"""The one command table: name, category, one-line description, admin flag.

/help, the Telegram command menus and the description lookups all read this
list. Category 'Owner' commands are admin-only and shown to the owner alone.
Hidden aliases (bot, erros, modules, z, trs1, quizmedium, memes, messages, cf,
staff) are deliberately not listed.
"""
from __future__ import annotations

from typing import NamedTuple


class C(NamedTuple):
    name: str
    category: str
    description: str
    admin: bool = False


CATEGORIES = ('General', 'Voice', 'Media', 'Stats', 'Fun', 'Games', 'Mod', 'Feeds', 'Covers', 'Owner')

COMMANDS: tuple[C, ...] = (
    # General
    C('start', 'General', 'Open the bot', False),
    C('help', 'General', 'Show this command list', False),
    C('id', 'General', 'Show chat and user IDs', False),
    # Voice
    C('play', 'Voice', 'Play a song or link in the voice chat', False),
    C('queue', 'Voice', 'Show the music queue', False),
    C('nowplaying', 'Voice', 'Show the current track', False),
    C('playlistinfo', 'Voice', 'Show playlist details', False),
    C('remove', 'Voice', 'Remove a pending track from the queue', False),
    C('skip', 'Voice', 'Skip the current track', False),
    C('find', 'Voice', 'Identify a song from replied audio, video or a YouTube link', False),
    C('screen', 'Voice', 'Broadcast a video or photo in the voice chat', False),
    C('callhealth', 'Voice', 'Show the voice worker status', False),
    C('pause', 'Voice', 'Pause playback', True),
    C('resume', 'Voice', 'Resume playback', True),
    C('stop', 'Voice', 'Stop playback and clear the queue', True),
    C('volume', 'Voice', 'Set the call volume from 1 to 200', True),
    C('playtime', 'Voice', 'Set the maximum length per track', True),
    C('call', 'Voice', 'Join, leave or check the voice chat', True),
    C('screenhelp', 'Voice', 'Help for /screen', False),
    C('playhelp', 'Voice', 'Help for music commands', False),
    # Media
    C('music', 'Media', 'Download a song as MP3 with cover art', False),
    C('str', 'Media', 'Extract MP3 audio from a replied video', False),
    C('tts', 'Media', 'Turn text into a voice note', False),
    C('trs', 'Media', 'Transcribe a replied voice note', False),
    C('gen', 'Media', 'Edit a replied image with an AI prompt', False),
    C('fig', 'Media', 'Build a sticker collection from group media', False),
    C('download', 'Media', 'Download a public media link', True),
    C('via', 'Media', 'Download a link with a live percent', False),
    C('dw', 'Media', 'Download public media with the second downloader', True),
    C('strstatus', 'Media', 'Show the status of the MP3 extraction job', True),
    C('strcancel', 'Media', 'Cancel the MP3 extraction job', True),
    C('trscheck', 'Media', 'Check that transcription works', True),
    # Stats
    C('w', 'Stats', 'Message ranking of the group', False),
    C('d', 'Stats', 'Top 3 podium of the group', False),
    C('cw', 'Stats', 'Time in calls: yours, @someone, or top', False),
    C('qw', 'Stats', 'Quiz score: yours, @someone, or top', False),
    C('gc', 'Stats', 'Group statistics card', False),
    C('actv', 'Stats', 'Group activity card', False),
    C('msg', 'Stats', 'Messages seen today', False),
    C('im', 'Stats', 'Your XP and level card', False),
    C('profile', 'Stats', 'Profile card of a member', False),
    C('ivm', 'Stats', 'Inspect a Telegram profile you can access', False),
    C('v', 'Stats', "Send a member's profile photo", False),
    C('stats', 'Stats', 'Group dashboard', False),
    C('streak', 'Stats', 'Your activity streak', False),
    C('recap', 'Stats', 'Weekly recap of the group', False),
    C('achievements', 'Stats', 'Your badges: streaks, night owl, DJ and more', False),
    C('topmusic', 'Stats', 'Most requested tracks and requesters this week', False),
    C('onthisday', 'Stats', 'Your first message and one year ago today', False),
    C('rep', 'Stats', 'Give +1 reputation to a member', False),
    C('reps', 'Stats', 'Reputation board', False),
    C('repstatus', 'Stats', 'Your reputation and daily progress', False),
    C('ginfo', 'Stats', 'Group information card', False),
    C('admins', 'Stats', 'List the group administrators', False),
    C('reppolicy', 'Stats', 'Turn the reputation system on or off', True),
    C('status', 'Stats', 'Bot health for admins', True),
    # Fun
    C('ship', 'Fun', 'Compatibility card for two members', False),
    C('ney', 'Fun', 'Random image from the Zone API', False),
    C('afk', 'Fun', 'Set an away status with an auto reply', False),
    C('tap', 'Fun', "Point to a member's latest message", False),
    C('pick', 'Fun', 'Pick one of several options (a | b | c)', False),
    C('q', 'Fun', 'Quote card of the replied message', False),
    C('who', 'Fun', 'Pokemon draw for a member', False),
    C('meow', 'Fun', 'Random cat picture', False),
    C('ws', 'Fun', 'Send a private one-time whisper', False),
    C('vote', 'Fun', 'Create an anonymous poll', False),
    C('note', 'Fun', 'Save or show a group note', False),
    C('party', 'Fun', 'Party games for the group', False),
    C('truth', 'Fun', 'Truth prompt', False),
    C('dare', 'Fun', 'Dare prompt', False),
    C('wyr', 'Fun', 'Would you rather', False),
    C('nhie', 'Fun', 'Never have I ever', False),
    C('icebreaker', 'Fun', 'Conversation starter', False),
    # Games
    C('quiz', 'Games', 'Post a quiz', False),
    C('quizeasy', 'Games', 'Easy quiz poll', False),
    C('quizmed', 'Games', 'Medium quiz poll', False),
    C('quizhard', 'Games', 'Hard quiz poll', False),
    C('quiztopics', 'Games', 'List the quiz subjects', False),
    C('quizstats', 'Games', 'Quiz statistics', False),
    C('write', 'Games', 'Written-answer reasoning quiz', False),
    C('riddle', 'Games', 'Logic riddle poll', False),
    C('chess', 'Games', 'Invite someone to a chess game', False),
    C('css', 'Games', 'Top 10 chess ratings of the group', False),
    C('bet', 'Games', 'Bet virtual points against another member', False),
    C('betstats', 'Games', 'Bet match statistics', False),
    C('ttt', 'Games', 'Tic-tac-toe', False),
    C('coin', 'Games', 'Flip a coin', False),
    # Mod
    C('warn', 'Mod', 'Warn a member', True),
    C('unwarn', 'Mod', 'Remove the latest warning', True),
    C('warnings', 'Mod', "List a member's warnings", True),
    C('k', 'Mod', 'Ban a member, same as /ban', True),
    C('kick', 'Mod', 'Remove a member who may come back', True),
    C('unban', 'Mod', 'Lift a ban', True),
    C('m', 'Mod', 'Mute a member, same as /mute', True),
    C('unmute', 'Mod', 'Lift a mute', True),
    C('free', 'Mod', 'Lift a member restriction', True),
    C('locks', 'Mod', "Show a member's restriction", True),
    C('rm', 'Mod', 'Delete the replied message', True),
    C('pin', 'Mod', 'Pin the replied message', True),
    C('unpin', 'Mod', 'Unpin the replied message', True),
    C('adm', 'Mod', 'Promote a member with a video-chat right and title', True),
    C('unadm', 'Mod', 'Demote a promoted admin', True),
    C('g', 'Mod', 'Give a member mute, ban, warn, delete or staff', True),
    C('ung', 'Mod', 'Take those rights back', True),
    C('glock', 'Mod', 'Restrict media, links or polls group-wide', True),
    C('gunlock', 'Mod', 'Restore a saved group restriction', True),
    C('guard', 'Mod', 'Sentinel moderation mode and risk', True),
    C('scan', 'Mod', 'Scan history for flagged content', True),
    C('sweep', 'Mod', 'Sweep flagged content', True),
    C('case', 'Mod', 'Sentinel case journal', True),
    C('vault', 'Mod', 'Sentinel evidence vault', True),
    C('probe', 'Mod', 'Sentinel self-test', True),
    C('audit', 'Mod', 'Recent administration actions', True),
    C('rights', 'Mod', 'Check administrator permissions', True),
    C('rules', 'Mod', 'Show or edit the group rules', False),
    C('types', 'Mod', 'Media types for auto-delete', True),
    C('antidelete', 'Mod', 'Exempt a member from auto-delete', True),
    C('delc', 'Mod', 'Timed auto-deletion of media', True),
    C('report', 'Mod', 'Deletion totals and media jobs', True),
    C('reports', 'Mod', 'Turn moderation reports on or off', True),
    C('games', 'Mod', 'Turn group games on or off', True),
    C('mod', 'Mod', 'Moderation settings panel', True),
    C('panel', 'Mod', 'Group settings dashboard', True),
    C('groups', 'Mod', 'Pick a group to configure', True),
    C('xpsettings', 'Mod', 'XP settings', True),
    C('xplevelbg', 'Mod', 'Level card background', True),
    C('access', 'Mod', 'Check which modules a group can use', True),
    C('welcomecheck', 'Mod', 'Check the welcome message setup', True),
    C('welcometest', 'Mod', 'Send a test welcome message', True),
    # Feeds
    C('news', 'Feeds', 'News feed', True),
    C('videonews', 'Feeds', 'Short news videos feed', True),
    C('headlines', 'Feeds', 'Headlines feed', True),
    C('cyber', 'Feeds', 'Cybersecurity feed', True),
    C('science', 'Feeds', 'Science feed', True),
    C('history', 'Feeds', 'History feed', True),
    C('brain', 'Feeds', 'Trivia feed', True),
    C('debate', 'Feeds', 'Debate topics feed', True),
    C('facts', 'Feeds', 'Facts feed', True),
    C('shitpost', 'Feeds', 'Memes and short videos feed', True),
    C('f', 'Feeds', 'Philosophy quote cards feed', True),
    C('automation', 'Feeds', 'Status or stop of all feeds', True),
    C('snews', 'Feeds', 'Post news now', True),
    C('svideonews', 'Feeds', 'Post video news now', True),
    C('sheadlines', 'Feeds', 'Post headlines now', True),
    C('scyber', 'Feeds', 'Post cybersecurity now', True),
    C('sscience', 'Feeds', 'Post science now', True),
    C('shistory', 'Feeds', 'Post history now', True),
    C('sbrain', 'Feeds', 'Post trivia now', True),
    C('sdebate', 'Feeds', 'Post a debate now', True),
    C('sfacts', 'Feeds', 'Post facts now', True),
    C('smemes', 'Feeds', 'Post a meme now', True),
    C('sphilosophy', 'Feeds', 'Post a quote card now', True),
    C('squiz', 'Feeds', 'Post a quiz now', True),
    # Covers
    C('acover', 'Covers', 'Cover for the activity card', True),
    C('dcover', 'Covers', 'Cover for the /d podium', True),
    C('icover', 'Covers', 'Cover for the individual card', True),
    C('mcover', 'Covers', 'Cover for the podium', True),
    C('scover', 'Covers', 'Cover for instant posts', True),
    C('fcover', 'Covers', 'Philosophy banner', True),
    C('fportrait', 'Covers', 'Philosophy portrait', True),
    C('dsymbol', 'Covers', 'Symbol image on /d', True),
    C('covers', 'Covers', 'List configured covers', True),
    C('panelcover', 'Covers', 'Cover for the settings panel', True),
    C('strcapa', 'Covers', 'Cover art for extracted MP3 files', True),
    # Owner
    C('p', 'Owner', 'Authorize or inspect a group', True),
    C('clear', 'Owner', 'Purge recent messages', True),
    C('beconfig', 'Owner', 'Private settings summary', True),
    C('cache', 'Owner', 'Cache report and cleanup', True),
    C('cleanup', 'Owner', 'Run storage cleanup', True),
    C('storage', 'Owner', 'Disk usage report', True),
    C('countcheck', 'Owner', 'Message-count check', True),
    C('integrity', 'Owner', 'Message-count integrity check', True),
    C('filecheck', 'Owner', 'File integrity check', True),
    C('errors', 'Owner', 'Error and slowness report', True),
    C('incident', 'Owner', 'Inspect one incident reference', True),
    C('incidents', 'Owner', 'Local incident index', True),
    C('log', 'Owner', 'Export the log file', True),
    C('logs', 'Owner', 'Last incident with location', True),
    C('medialimits', 'Owner', 'Media size limits', True),
    C('musicdiag', 'Owner', 'Music diagnostics', True),
    C('perf', 'Owner', 'Event-loop and memory performance', True),
    C('pulse', 'Owner', 'Runtime pulse report', True),
    C('gcstatus', 'Owner', 'Message tracker status', True),
    C('source', 'Owner', 'Show the bot source identity', True),
    C('screencover', 'Owner', 'Cover for the screen status page', True),
    C('shipcover', 'Owner', 'Icon for the ship card', True),
    C('tcover', 'Owner', 'Cover for the command page', True),
    C('wcover', 'Owner', 'Cover for the /w header', True),
    C('xpcover', 'Owner', 'Cover for the XP page', True),
    C('flogo', 'Owner', 'Logo on /f cards', True),
    C('visualcover', 'Owner', 'Background manager for cards', True),
)

BY_NAME = {c.name: c for c in COMMANDS}


def describe(name: str, default: str = '') -> str:
    row = BY_NAME.get(name)
    return row.description if row else default


def visible(*, admin: bool = False, owner: bool = False, available=None) -> list[C]:
    """Rows a viewer may see. 'available' limits to registered command names."""
    rows = []
    for c in COMMANDS:
        if available is not None and c.name not in available:
            continue
        if c.category == 'Owner' and not owner:
            continue
        if c.admin and not (admin or owner):
            continue
        rows.append(c)
    return rows
