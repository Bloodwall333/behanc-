"""Deterministic, offline checks for Research v5.9: evidence relevance/media."""
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace

from bot.research_hub.relevance import interpret, score_article, search_phrase
from bot.research_hub.sources import Sources, article_metadata, parse_feed
from bot.research_hub.publishing import news_nodes
from bot.research_hub.transport import Unavailable
try:
    from bot.research_hub.runtime import Hub
except ImportError:  # Development sandbox may lack Telegram dependencies.
    Hub = None


class Relevance(unittest.TestCase):
    def test_named_entity_and_event_are_both_required(self):
        topic = interpret('soltura do Daniel vorcaro')
        accepted = [
            ('Defesa de Daniel Vorcaro pede soltura à Justiça', 'Advogados solicitaram liberdade.'),
            ('Vorcaro tem habeas corpus analisado no STJ', 'Pedido da defesa de Daniel Vorcaro.'),
            ('Vorcaro pode obter liberdade após decisão', 'O empresário Daniel Vorcaro continua no processo.'),
        ]
        rejected = [
            ('Grupo Globo anuncia saída de executivo', 'Daniel Vorcaro foi citado em outra reportagem.'),
            ('Daniel Vorcaro negocia aquisição de banco', 'Banco Master no mercado financeiro.'),
            ('Justiça concede soltura a réu em outro país', 'Processo envolve empresário estrangeiro.'),
            ('Soltura de investidor estrangeiro é debatida', 'Outro julgamento foi noticiado.'),
        ]
        for title, summary in accepted:
            self.assertGreater(score_article(topic, {'title': title, 'summary': summary})[0], 0, title)
        for title, summary in rejected:
            self.assertEqual(score_article(topic, {'title': title, 'summary': summary})[0], 0, title)
        self.assertIn('soltura OR solto', search_phrase(topic))
        self.assertIn('"daniel vorcaro"', search_phrase(topic))

    def test_accent_and_topic_only_search(self):
        topic = interpret('últimas notícias sobre Bitcoin')
        self.assertGreater(score_article(topic, {'title': 'Bitcoin dispara hoje', 'summary': ''})[0], 0)
        self.assertEqual(score_article(topic, {'title': 'Bolsas americanas sobem', 'summary': 'Bitcoin foi mencionado.'})[0], 0)

    def test_publisher_video_preferred_image_fallback(self):
        row = {'title': 'Vorcaro tem pedido de soltura', 'url': 'https://jornal.example/1',
               'source': 'Jornal', 'video': 'https://cdn.example/video.mp4',
               'video_kind': 'video', 'image': 'https://cdn.example/image.jpg'}
        nodes = news_nodes(row)
        self.assertEqual(nodes[0]['children'][0]['tag'], 'video')
        nodes_without = news_nodes(row, include_video=False)
        self.assertEqual(nodes_without[0]['children'][0]['tag'], 'img')
        row['video_kind'] = 'iframe'
        self.assertEqual(news_nodes(row)[0]['children'][0]['tag'], 'iframe')

    def test_html_article_video_from_same_publisher(self):
        html = b'''<html><head><meta property="og:image" content="https://news.example/photo.jpg">
        <meta property="og:video" content="https://news.example/clip.mp4">
        <meta property="og:video:type" content="video/mp4"></head></html>'''
        info = article_metadata(html, 'https://news.example/article')
        self.assertEqual(info['video'], 'https://news.example/clip.mp4')
        self.assertEqual(info['video_kind'], 'video')
        self.assertEqual(info['image'], 'https://news.example/photo.jpg')

    def test_article_without_image_does_not_embed_html_as_image(self):
        info = article_metadata(b'<html><head><title>News</title></head></html>', 'https://news.example/article')
        self.assertEqual(info['image'], '')
        self.assertEqual(info['video'], '')

    def test_json_ld_video_discovery(self):
        html = b'''<html><script type="application/ld+json">{"@type":"VideoObject","contentUrl":"https://cdn.example/report.mp4"}</script></html>'''
        self.assertEqual(article_metadata(html, 'https://news.example/article')['video'], 'https://cdn.example/report.mp4')


class AsyncSearch(unittest.IsolatedAsyncioTestCase):
    async def test_generic_rss_noise_discarded_and_query_constrained(self):
        seen = []
        feed = '''<rss><channel>
        <item><title>Grupo Globo comunica desligamento de diretor</title><link>https://example.org/one</link><description>Daniel Vorcaro foi citado em outro contexto.</description></item>
        <item><title>Vorcaro tem habeas corpus analisado no tribunal</title><link>https://example.org/two</link><description>A defesa de Daniel Vorcaro pede soltura.</description></item>
        <item><title>Justica solta empresário no exterior</title><link>https://example.org/three</link><description>Um caso alheio.</description></item>
        </channel></rss>'''.encode('utf-8')
        class HTTP:
            async def request(self, url, **kwargs):
                seen.append(url)
                if 'rss' in url or 'format=rss' in url:
                    return SimpleNamespace(status=200, body=feed, url=url, headers={'content-type': 'application/xml'})
                return SimpleNamespace(status=200, body=b'<html></html>', url=url, headers={'content-type': 'text/html'})
        class Store:
            async def cache_get(self, key): return None
            async def cache_put(self, key, value, seconds): pass
        instance = Sources(HTTP(), Store(), SimpleNamespace(news_limit=20, cache_seconds=300), Path('/no/feeds'))
        result = await instance.news('soltura do Daniel vorcaro')
        self.assertEqual(len(result['items']), 1)
        self.assertIn('habeas corpus', result['items'][0]['title'])
        self.assertTrue(any('daniel+vorcaro' in url.lower() for url in seen))


if __name__ == '__main__': unittest.main()


@unittest.skipUnless(Hub is not None, 'python-telegram-bot not available in this environment')
class IsolatedPublications(unittest.IsolatedAsyncioTestCase):
    async def test_bad_article_does_not_block_later_pages(self):
        calls = []
        saved = []
        class Publisher:
            cover = ''
            async def publish(self, title, nodes):
                calls.append((title, nodes))
                if title == 'first' and len([k for k, _ in calls if k == title]) == 1:
                    raise Unavailable('publication_content_rejected')
                if title == 'second':
                    raise Unavailable('publication_unavailable')
                return 'https://telegra.ph/' + title + '-page'
        class Store:
            async def save_session(self, *args):
                saved.append(args)
        hub = object.__new__(Hub)
        hub.publisher = Publisher()
        hub.store = Store()
        async def deliver(*args, **kwargs): pass
        hub.deliver = deliver
        rows = [
            {'title': 'first', 'url': 'https://example.org/1', 'video': 'https://example.org/1.mp4',
             'video_kind': 'video', 'image': 'https://example.org/1.jpg', 'page_url': ''},
            {'title': 'second', 'url': 'https://example.org/2', 'page_url': ''},
            {'title': 'third', 'url': 'https://example.org/3', 'page_url': ''},
        ]
        session = {'owner': 1, 'chat': -2, 'id': 'abc', 'payload': {'items': rows}}
        await hub.publish_news(session, {'payload': {'mention': '@user'}})
        self.assertEqual(rows[0]['published_media'], 'image')
        self.assertTrue(rows[0]['page_url'].startswith('https://telegra.ph/'))
        self.assertEqual(rows[1]['page_url'], '')
        self.assertEqual(rows[1]['page_error'], 'publication_unavailable')
        self.assertTrue(rows[2]['page_url'].startswith('https://telegra.ph/'))
        self.assertGreaterEqual(len(saved), 3)
