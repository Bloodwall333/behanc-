import asyncio
import json
from types import SimpleNamespace

import pytest

from bot import music_links, music_media
from bot.music_links import canonical, clean, describe, track_page
from bot.music_media import Track, download_args, learn_duration, refused

YT = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
SC = 'https://soundcloud.com/some-artist/some_track'


@pytest.mark.parametrize('pasted, page', [
    (YT, YT),
    ('https://youtu.be/dQw4w9WgXcQ?si=AbC_123', YT),
    ('https://youtu.be/dQw4w9WgXcQ?is=AbC_123', YT),
    ('youtu.be/dQw4w9WgXcQ', YT),
    ('http://youtube.com/watch?v=dQw4w9WgXcQ&t=42s', YT),
    ('https://m.youtube.com/watch?app=desktop&v=dQw4w9WgXcQ', YT),
    ('https://music.youtube.com/watch?v=dQw4w9WgXcQ&feature=share', YT),
    ('www.youtube.com/watch?v=dQw4w9WgXcQ', YT),
    ('https://www.youtube.com/shorts/dQw4w9WgXcQ?feature=share', YT),
    ('https://www.youtube.com/live/dQw4w9WgXcQ?si=x', YT),
    ('https://www.youtube.com/embed/dQw4w9WgXcQ', YT),
    ('https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ', YT),
    ('HTTPS://YouTu.be/dQw4w9WgXcQ#frag', YT),
    ('play this one: https://youtu.be/dQw4w9WgXcQ, please', YT),
    ('<https://youtu.be/dQw4w9WgXcQ>', YT),
    ('(https://youtu.be/dQw4w9WgXcQ).', YT),
    ('https://youtu.be/dQw4w9WgXcQ?list=PL12345678', YT + '&list=PL12345678'),
    ('youtube.com/playlist?list=PL12345678', 'https://www.youtube.com/playlist?list=PL12345678'),
    (SC, SC),
    (SC + '?si=abc&utm_source=clipboard&utm_medium=text', SC),
    ('https://m.soundcloud.com/some-artist/some_track?in=x/sets/y', SC),
    ('http://www.soundcloud.com/some-artist/some_track/', SC),
    ('soundcloud.com/some-artist/some_track', SC),
    (SC + '/s-AbCd1234', SC + '/s-AbCd1234'),
    (SC + '?secret_token=s-AbCd1234&si=1', SC + '?secret_token=s-AbCd1234'),
    ('https://soundcloud.com/a/sets/b?si=1', 'https://soundcloud.com/a/sets/b'),
    ('https://on.soundcloud.com/AbCdEf123?utm=1', 'https://on.soundcloud.com/AbCdEf123'),
])
def test_links(pasted, page):
    assert canonical(pasted) == page
    assert clean(pasted) == page


@pytest.mark.parametrize('text', [
    'never gonna give you up', 'Artist: Song', '', 'youtube.com', 'https://youtu.be/short',
    'https://evil.com/youtu.be/dQw4w9WgXcQ', 'https://notyoutube.com/watch?v=dQw4w9WgXcQ',
    'https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ', 'https://evil.youtube.com/watch?v=dQw4w9WgXcQ',
    'https://user:pw@youtube.com/watch?v=dQw4w9WgXcQ', 'https://youtube.com:8443/watch?v=dQw4w9WgXcQ',
    'https://soundcloud.com/artist', 'https://soundcloud.com/artist/likes',
    'https://soundcloud.com/artist/track/not-a-secret', 'https://api.soundcloud.com/tracks/123',
])
def test_not_links(text):
    assert canonical(text) is None
    assert clean(text) == text


def test_track_page_is_one_track_only():
    assert track_page(YT + '&list=RDdQw4w9WgXcQ') == YT
    assert track_page('https://www.youtube.com/playlist?list=PL12345678') is None
    assert track_page('https://soundcloud.com/a/sets/b') is None
    assert track_page('https://on.soundcloud.com/AbCdEf123') is None


class Web:
    def __init__(self, answer):
        self.answer, self.urls = answer, []

    async def bytes(self, url, **kwargs):
        self.urls.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        return json.dumps(self.answer).encode(), {}, 200


def test_describe_needs_one_request_and_no_duration():
    web = Web({'title': 'A Song', 'author_name': 'Artist - Topic'})
    track = asyncio.run(describe(web, 'https://youtu.be/dQw4w9WgXcQ?si=1', 7))
    assert (track.title, track.artist, track.duration, track.url, track.requester) == ('A Song', 'Artist', 0, YT, 7)
    assert track.thumbnail.endswith('/dQw4w9WgXcQ/hqdefault.jpg')
    assert web.urls == ['https://www.youtube.com/oembed?format=json&url='
                        'https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DdQw4w9WgXcQ']
    web = Web({'title': 'Tune by DJ', 'author_name': 'DJ', 'thumbnail_url': 'https://i1.sndcdn.com/a.jpg'})
    track = asyncio.run(describe(web, SC))
    assert (track.title, track.artist, track.source) == ('Tune', 'DJ', 'SoundCloud')


@pytest.mark.parametrize('answer', [RuntimeError('down'), {}, []])
def test_describe_falls_back(answer):
    assert asyncio.run(describe(Web(answer), YT)) is None


def test_lookup_of_a_link_starts_no_process(monkeypatch):
    from bot import music_fastpath_v62828 as fast

    async def no_process(*a, **k):
        raise AssertionError('yt-dlp started')
    monkeypatch.setattr(music_media, 'command', no_process)
    track = asyncio.run(fast._fast_lookup(YT, 1, 600, Web({'title': 'x', 'author_name': 'y'})))
    assert track.url == YT and track.duration == 0


def test_lookup_uses_ytdlp_when_oembed_is_down(monkeypatch):
    from bot import music_fastpath_v62828 as fast

    async def process(args, *, timeout, cwd=None):
        assert timeout >= 40
        return json.dumps({'id': 'dQw4w9WgXcQ', 'title': 'full', 'duration': 100, 'webpage_url': YT}).encode()
    monkeypatch.setattr(music_media, 'command', process)
    track = asyncio.run(fast._fast_lookup(YT, 1, 600, Web(OSError('x'))))
    assert (track.title, track.duration) == ('full', 100)


def test_download_policy_is_understood_by_ytdlp():
    yt_dlp = pytest.importorskip('yt_dlp')
    args = download_args(600, 45 * 1024 * 1024)
    opts = yt_dlp.parse_options([*args, YT]).ydl_opts
    accept = opts['match_filter']
    assert opts['skip_unavailable_fragments'] is False and opts['continuedl'] is True
    assert accept({'duration': 599, 'title': 'a'}) is None and accept({'title': 'a'}) is None
    assert 'does not pass filter' in accept({'duration': 601, 'title': 'a'})
    assert 'does not pass filter' in accept({'duration': 5, 'is_live': True, 'title': 'a'})
    token = music_media.BACKGROUND.set(True)
    try:
        opts = yt_dlp.parse_options([*download_args(600, 1 << 20), YT]).ydl_opts
        assert opts['ratelimit'] == 600 * 1024 and opts['concurrent_fragment_downloads'] == 1
    finally:
        music_media.BACKGROUND.reset(token)


def test_refusals_have_a_reason():
    assert refused(b'[download] x does not pass filter (duration<=?600), skipping ..', 600).code == 'TOO_LONG'
    assert refused(b'File is larger than max-filesize (9 bytes > 1 bytes). Aborting.', 600).code == 'TOO_LARGE'
    assert refused(b'', 600) is None


def test_length_comes_from_the_file_and_keeps_identity():
    track = Track('t', 'a', 0, YT, '', 'YouTube')
    same = track
    assert learn_duration(track, {'format': {'duration': '181.4'}}) == 181 and same.duration == 181
    assert learn_duration(track, {'format': {}}) == 181


def player(duration):
    from bot.music import Music
    music = Music.__new__(Music)
    music.media = SimpleNamespace(max_duration=600)
    music._limit, music.state, music._request_skip, music._audio_file = 0, 'playing', False, 'f'
    music.current = Track('Name', 'Who', duration, YT, '', 'YouTube')
    music.queue, music._next_prefetch_task = [music.current], None
    music._started, music._played, music._pause_at = __import__('time').monotonic() - 30, 0.0, 0.0
    music._audio_recover_attempts, music._audio_recover_limit = 0, 1
    music._audio_resume_pending, music._mg51_last_recovery_at, music._audio_recover_after = False, 0.0, 0.0
    music.s = SimpleNamespace(voice=SimpleNamespace(cfg=SimpleNamespace(chat_id=-1)))
    return music


def test_unknown_length_plays_until_the_file_ends():
    music = player(0)
    assert music._play_duration(music.current) == 600  # never "already over" at 0 s
    assert '0:00' not in music.queue_text() and '/' not in music.status().split('\n')[2]
    music.stream_ended(-1)
    assert music._request_skip and not music._audio_resume_pending


def test_known_length_still_recovers_an_early_end():
    music = player(200)
    assert '3:20' in music.queue_text()
    music.stream_ended(-1)
    assert music._audio_resume_pending and not music._request_skip
