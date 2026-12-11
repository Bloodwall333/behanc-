"""Download public video into a private temporary folder and produce a short MP4."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from .translation import clean
from .web import public_url, SourceUnavailable
from .workload import media_slot

@dataclass
class Clip:
    path: Path
    source_url: str
    credit: str
    illustrative: bool
    duration: int
    related: bool = False

@dataclass
class Candidate:
    url: str
    source_url: str
    credit: str
    illustrative: bool = False

class Videos:
    def __init__(self, service, web):
        self.s, self.web = service, web
        self.slot = asyncio.Semaphore(1)
        self.directory = service.config.data_dir / 'temporary_video'
        # Off by default: a stock clip is not evidence of a real news event.
        self.allow_illustrative = os.getenv('NEWS_ALLOW_ILLUSTRATIVE_VIDEO', '0').strip() == '1'

    def open(self):
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            raise RuntimeError('Instale FFmpeg: no Termux, execute pkg install ffmpeg.')
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The process lock guarantees that these folders belong to a stopped instance.
        for path in self.directory.glob('mg-*'):
            if path.is_dir(): shutil.rmtree(path)

    async def page_candidates(self, article):
        values = [Candidate(u, article.link, article.source) for u in article.video_urls if public_url(u)]
        if values: return values
        try:
            raw, _, _ = await self.web.bytes(article.link, limit=2_000_000)
            soup = BeautifulSoup(raw, 'html.parser')
            urls = []
            for tag in soup.select('video[src], video source[src]'):
                urls.append(tag.get('src', ''))
            for tag in soup.select('meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"]'):
                urls.append(tag.get('content', ''))
            def scan(item):
                if isinstance(item, dict):
                    if item.get('@type') == 'VideoObject':
                        value = item.get('contentUrl')
                        if isinstance(value, str): urls.append(value)
                    for value in item.values(): scan(value)
                elif isinstance(item, list):
                    for value in item: scan(value)
            for script in soup.select('script[type="application/ld+json"]')[:8]:
                try: scan(json.loads(script.get_text()))
                except (ValueError, TypeError): pass
            for url in urls:
                url = urljoin(article.link, url)
                if public_url(url) and urlsplit(url).path.lower().endswith(('.mp4', '.webm', '.ogv', '.ogg')):
                    values.append(Candidate(url, article.link, article.source))
        except Exception as exc:
            logging.getLogger('media_guard').info('Vídeo direto indisponível | fonte=%s | motivo=%s', article.source, type(exc).__name__)
        return values[:3]

    def theme(self, article):
        text = (article.title+' '+article.summary).casefold()
        for words, theme in (
            (('space', 'nasa', 'espaco', 'espaço', 'satellite', 'astronom'), 'space Earth'),
            (('clima', 'climate', 'nature', 'ambient', 'chuva', 'rain'), 'nature landscape'),
            (('econom', 'finance', 'mercado', 'market'), 'city skyline'),
            (('technolog', 'tecnolog', 'digital', 'inteligência'), 'technology'),
            (('sport', 'esporte', 'futebol', 'football'), 'sports'),
        ):
            if any(w in text for w in words): return theme
        return 'Earth rotation'

    async def commons(self, theme):
        response = await self.web.json('https://commons.wikimedia.org/w/api.php', params={
            'action':'query', 'format':'json', 'formatversion':2,
            'generator':'search', 'gsrsearch':theme+' filetype:video', 'gsrnamespace':6, 'gsrlimit':6,
            'prop':'videoinfo', 'viprop':'url|size|mime|extmetadata|derivatives',
            'viextmetadatafilter':'Artist|LicenseShortName|LicenseUrl', 'viextmetadatalanguage':'pt'})
        candidates = []
        pages = response.get('query', {}).get('pages', [])
        if isinstance(pages, dict): pages = pages.values()
        for page in pages:
            infos = page.get('videoinfo', [])
            if not infos: continue
            info = infos[0]
            meta = info.get('extmetadata', {})
            license_name = clean(meta.get('LicenseShortName', {}).get('value', ''))
            if not re.search(r'CC|Public domain|Domínio público|PD|Attribution', license_name, re.I): continue
            author = clean(meta.get('Artist', {}).get('value', 'Wikimedia Commons'))[:100]
            source = info.get('descriptionurl', '')
            if not public_url(source): continue
            files = []
            for derivative in info.get('derivatives', []):
                mime = derivative.get('type', '')
                if mime.startswith('video/'):
                    width = int(derivative.get('width') or 10000)
                    files.append((abs(width-480), derivative.get('src', '')))
            if info.get('mime', '').startswith('video/') and info.get('size', 0) <= self.s.config.video_max_mb*1024*1024:
                files.append((20000, info.get('url', '')))
            for _, url in sorted(files)[:2]:
                if url.startswith('//'): url = 'https:'+url
                if public_url(url):
                    candidates.append(Candidate(url, source, f'{author} | {license_name}', True))
        return candidates[:4]

    async def pexels(self, theme):
        if not self.s.config.pexels_key: return []
        response = await self.web.json('https://api.pexels.com/v1/videos/search', params={'query':theme, 'per_page':3, 'orientation':'landscape'}, headers={'Authorization':self.s.config.pexels_key})
        values = []
        for item in response.get('videos', []):
            files = [f for f in item.get('video_files', []) if f.get('file_type') == 'video/mp4' and 320 <= f.get('width', 0) <= 1280]
            files.sort(key=lambda f: abs(f.get('width', 0)-640))
            if files:
                values.append(Candidate(files[0]['link'], item.get('url', 'https://www.pexels.com'), 'Pexels | '+clean(item.get('user', {}).get('name', '')), True))
        return values

    async def article_youtube(self, article, directory):
        """Find a real, short YouTube report tied to a recent article headline.

        Strict overlap minimizes unrelated visual content; never use a generic
        'Earth rotation' clip in place of article coverage.
        """
        if os.getenv('NEWS_ARTICLE_YOUTUBE', '1').strip() != '1':
            return None
        try:
            import yt_dlp  # noqa: F401
            from .online_content import OnlineContent
            from .video_quality import headline_terms
            if len(headline_terms(article.title)) < 3:
                return None
            queries = [article.title[:125] + ' news report shorts']
            matches = await asyncio.wait_for(asyncio.to_thread(
                OnlineContent._yt_search_sync, queries, 'news', article.title), timeout=50)
            for item in matches[:2]:
                try:
                    video = await asyncio.wait_for(asyncio.to_thread(
                        OnlineContent._yt_download_sync, item['url'],
                        self.s.config.video_max_mb*1024*1024, 'news'), timeout=190)
                    original = directory / 'youtube_source.mp4'
                    output = directory / 'article_youtube.mp4'
                    await asyncio.to_thread(original.write_bytes, video)
                    await self.convert(original, output)
                    original.unlink(missing_ok=True)
                    return Clip(output, item['post'], 'YouTube | '+item['title'][:100], False,
                                self.s.config.video_clip_seconds, related=True)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logging.getLogger('media_guard').info('Publisher-related YouTube video rejected | %s', type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger('media_guard').info('Article video search unavailable | %s', type(exc).__name__)
        return None

    async def convert(self, source, output):
        cfg = self.s.config
        with source.open('rb') as stream:
            signature = stream.read(32)
        if not (signature.startswith((b'\x1a\x45\xdf\xa3', b'OggS')) or signature[4:8] == b'ftyp'):
            raise SourceUnavailable('A fonte não forneceu um contêiner de vídeo válido.')
        command = ['ffmpeg' , '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
            '-protocol_whitelist', 'file,pipe', '-format_whitelist', 'mov,matroska,webm,ogg', '-i', str(source), '-t', str(cfg.video_clip_seconds),
            '-map', '0:v:0', '-map', '0:a:0?', '-vf', "scale='min(640,iw)':-2,setsar=1",
            '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', '-b:v', '650k',
            '-maxrate', '800k', '-bufsize', '1600k', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-b:a', '64k', '-ac', '2', '-movflags', '+faststart', str(output)]
        proc = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, error = await asyncio.wait_for(proc.communicate(), timeout=50)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode or not output.is_file() or output.stat().st_size < 100:
            raise SourceUnavailable('O vídeo não pôde ser convertido em MP4 compatível.')
        if output.stat().st_size > cfg.video_max_mb*1024*1024:
            raise SourceUnavailable('O MP4 convertido excedeu o limite permitido.')
        # Verify a real video stream; a renamed file is never accepted as MP4.
        probe = await asyncio.create_subprocess_exec('ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', str(output), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await asyncio.wait_for(probe.communicate(), timeout=8)
        except BaseException:
            if probe.returncode is None:
                probe.kill()
                await probe.wait()
            raise
        if probe.returncode or b'h264' not in stdout:
            raise SourceUnavailable('O arquivo não contém vídeo H.264 válido.')

    @asynccontextmanager
    async def prepare(self, article):
        async with self.slot, media_slot(self.s):
            with tempfile.TemporaryDirectory(prefix='mg-', dir=self.directory) as name:
                directory = Path(name)
                candidates = await self.page_candidates(article)
                theme = self.theme(article)
                attempted = set()
                # Lazy fallback avoids calls to stock sources when the article already has a video.
                providers = ('article', 'pexels', 'commons') if self.allow_illustrative else ('article',)
                for provider in providers:
                    if provider != 'article':
                        try:
                            candidates = await self.pexels(theme) if provider == 'pexels' else await self.commons(theme)
                        except Exception as exc:
                            logging.getLogger('media_guard').info('Fonte de vídeo indisponível | fonte=%s | motivo=%s', provider, type(exc).__name__)
                            continue
                    for candidate in candidates[:3]:
                        if candidate.url in attempted: continue
                        attempted.add(candidate.url)
                        source, output = directory/'source.bin', directory/'clip.mp4'
                        try:
                            await asyncio.wait_for(self.web.download(candidate.url, source, self.s.config.video_max_mb*1024*1024), timeout=45)
                            await self.convert(source, output)
                        except Exception as exc:
                            logging.getLogger('media_guard').info('Vídeo rejeitado | motivo=%s', type(exc).__name__)
                            source.unlink(missing_ok=True)
                            output.unlink(missing_ok=True)
                            continue
                        source.unlink(missing_ok=True)
                        try:
                            yield Clip(output, candidate.source_url, candidate.credit, candidate.illustrative, self.s.config.video_clip_seconds)
                        finally:
                            output.unlink(missing_ok=True)
                        return
                related = await self.article_youtube(article, directory)
                if related is not None:
                    try:
                        yield related
                    finally:
                        related.path.unlink(missing_ok=True)
                    return
                raise SourceUnavailable('No relevant publisher video was available; the previous news post was preserved. '
                                        'Enable NEWS_ALLOW_ILLUSTRATIVE_VIDEO=1 to allow clearly labeled stock video.')
