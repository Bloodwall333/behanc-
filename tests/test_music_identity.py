"""What members see for /play: message, Telegraph page, and quiet failures."""
import asyncio
import json
from collections import deque
from types import SimpleNamespace as NS

from telegram.error import TimedOut

from bot.behanc_v62864.music import Music
from bot.behanc_v62864.play95 import PlayControl
from bot.music_media import Track
from bot.music_telegraph_v6140 import MusicTelegraph, message, names, page

URL = 'https://www.youtube.com/watch?v=dX3k_QDnzHE'
COVER = 'https://i.ytimg.com/vi/dX3k_QDnzHE/maxresdefault.jpg'


def song(title='Midnight City', artist='M83', duration=243, **kw):
    return Track(title, artist, duration, URL, COVER, 'YouTube', kw.get('requester', 5))


def test_names_drop_uploader_noise():
    assert names(song('M83 - Midnight City (Official Video)', 'M83 - Topic')) == ('Midnight City', 'M83')
    assert names(song('Hello', 'AdeleVEVO')) == ('Hello', 'Adele')
    assert names(song('Song', 'YouTube')) == ('Song', '')
    assert names(song('(Official Video)', 'x'))[0]


def test_message():
    text = message(song(), 'https://telegra.ph/a', 'ana <3', song('Wait'))
    assert text == ('now playing <a href="https://telegra.ph/a">Midnight City</a> · M83 · 4:03'
                    '\n\nasked by ana &lt;3\n\nnext up: Wait by M83')
    assert message(song(duration=0, artist=''), URL) == f'now playing <a href="{URL}">Midnight City</a>'


def test_page_has_cover_first_and_skips_unknown_duration():
    data = page(song(), COVER, 'ana', song('Wait'))
    body = json.loads(data['content'])
    assert body[0] == {'tag': 'figure', 'children': [{'tag': 'img', 'attrs': {'src': COVER}}]}
    assert data['title'] == 'Midnight City' and data['author_name'] == 'M83'
    text = json.dumps(body)
    for part in ('4:03', 'asked by ana', 'open on YouTube', 'next up', 'Wait by M83'):
        assert part in text or part in json.dumps(body, ensure_ascii=False)
    assert '0:00' not in page(song(duration=0), COVER)['content']
    assert 'M83' in page(song(duration=0), COVER)['content']


class Bot:
    def __init__(self):
        self.sent, self.edits, self.fail = [], [], False

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)
        return NS(message_id=9, chat_id=chat_id)

    async def edit_message_text(self, **kw):
        if self.fail:
            raise TimedOut()
        self.edits.append(kw['text'])


def control(bot, track, queue=()):
    music = NS(chat_id=-1, current=track, queue=deque(queue), _elapsed=lambda: 0)
    host = NS(r=NS(bot=bot), m=music, names={5: 'ana'})
    host.context = lambda t: Music.context(host, t)
    c = PlayControl(host)
    c.prefetch = lambda t: None
    return c


def test_card_shows_song_then_page_and_survives_a_dead_network():
    async def go():
        bot, track = Bot(), song()
        c = control(bot, track, [song('Wait')])
        assert await c.new_card(track)
        assert 'Midnight City' in bot.sent[0] and 'asked by ana' in bot.sent[0] and 'next up: Wait' in bot.sent[0]
        assert await c.set_page(track, 'https://telegra.ph/a') is True
        assert 'telegra.ph/a' in bot.edits[0]
        bot.fail = True
        assert await c.set_page(track, 'https://telegra.ph/b') is False
    asyncio.run(go())


def test_plain_announcer_is_quiet_when_telegraph_is_down():
    class Publisher:
        async def access_token(self):
            raise RuntimeError('provider_failure')
    asyncio.run(MusicTelegraph(NS(xp=NS(publisher=Publisher()), bot=None)).announce(song()))
