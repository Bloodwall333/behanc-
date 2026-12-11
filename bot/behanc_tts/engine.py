"""Synthesis runs in a separate, low-priority process, outside the bot loop."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import time

try:
    from .languages import VOICES, ALTERNATES, clean_text, plan
except ImportError:
    from languages import VOICES, ALTERNATES, clean_text, plan

MAX_INPUT = 65_536
MAX_MEDIA = 24_000_000  # Safely below the public Bot API's 50 MB voice limit.


class Unavailable(Exception):
    pass


def trust_configured_ca():
    # Edge explicitly uses certifi; add a configured corporate CA without
    # disabling certificate/hostname verification or changing proxy routing.
    import edge_tts.communicate as communicate
    import edge_tts.voices as voices
    for key in ('SSL_CERT_FILE','REQUESTS_CA_BUNDLE'):
        path = os.environ.get(key)
        if path and Path(path).is_file():
            for context in {communicate._SSL_CTX,voices._SSL_CTX}:
                context.load_verify_locations(cafile=path)
    path = os.environ.get('SSL_CERT_FILE')
    if path and Path(path).is_file():
        os.environ.setdefault('REQUESTS_CA_BUNDLE',path)


async def execute(args, *, timeout=90, input=None):
    process = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(timeout):
            output, _ = await process.communicate(input)
        if process.returncode:
            raise Unavailable('media_process_failed')
        return output
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


class Engine:
    def __init__(self):
        self.catalog = None
        self.edge_offline = False
        self.edge_slots = asyncio.Semaphore(1)
        self.edge_voice_failed = set()
        self.used = set()

    async def voice(self, language, *, refresh=False,exclude=None):
        if not refresh and language in VOICES:
            return VOICES[language]
        if self.catalog is None:
            import edge_tts
            async with asyncio.timeout(7):
                self.catalog = await edge_tts.list_voices()
        locales = {'pt':'pt-BR', 'en':'en-US', 'zh':'zh-CN', 'zh-tw':'zh-TW', 'nb':'nb-NO'}
        desired = locales.get(language, language)
        candidates = [v for v in self.catalog if str(v.get('Locale','')).lower().startswith(desired.lower())
                      and v.get('ShortName')!=exclude]
        if not candidates:
            raise Unavailable('language_unavailable')
        candidates.sort(key=lambda row:(row.get('Gender')!='Female',row.get('ShortName','')))
        return candidates[0]['ShortName']

    async def edge(self, text, language, path):
        import edge_tts
        trust_configured_ca()
        voice = await self.voice(language)
        last = None
        for attempt in range(2):
            try:
                size = 0
                # An outer deadline also covers WebSocket stalls in releases
                # where receive_timeout alone does not terminate every read.
                async with asyncio.timeout(28):
                    communication = edge_tts.Communicate(text,voice=voice,connect_timeout=6,receive_timeout=12)
                    with path.open('wb') as output:
                        async for message in communication.stream():
                            if message.get('type')!='audio':
                                continue
                            data = message['data']
                            size += len(data)
                            if size>MAX_MEDIA:
                                raise Unavailable('synthesis_too_large')
                            output.write(data)
                if size<256:
                    raise Unavailable('empty_audio')
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last = type(exc).__name__
                path.unlink(missing_ok=True)
                status = getattr(exc,'status',None)
                if status in (401,403,429) or isinstance(exc,(TimeoutError,OSError)):
                    # Switch provider promptly, rather than flood a denied API.
                    self.edge_offline = True
                    break
                if attempt==0:
                    # One bounded retry covers intermittent empty responses;
                    # a new Communicate is essential (streams are single-use).
                    await asyncio.sleep(.2)
                    if language not in self.edge_voice_failed:
                        self.edge_voice_failed.add(language)
                        try:
                            voice = ALTERNATES.get(language) or await self.voice(language,refresh=True,exclude=voice)
                        except Exception:
                            pass
        raise Unavailable('edge_'+str(last)) from None

    def google(self, text, language, path):
        from gtts import gTTS
        from gtts.lang import tts_langs
        codes = {'fil':'tl','nb':'no','zh':'zh-CN','zh-tw':'zh-TW','he':'iw'}
        lang = codes.get(language,language)
        supported = tts_langs()
        if lang not in supported:
            raise Unavailable('language_unavailable')
        size = 0
        with path.open('wb') as output:
            for data in gTTS(text=text,lang=lang,lang_check=False,timeout=(5,10)).stream():
                size += len(data)
                if size>MAX_MEDIA:
                    raise Unavailable('synthesis_too_large')
                output.write(data)
        if size<256:
            raise Unavailable('empty_audio')

    async def part(self, language, text, path):
        async with self.edge_slots:
            if not self.edge_offline:
                try:
                    await self.edge(text,language,path)
                    self.used.add('edge')
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    path.unlink(missing_ok=True)
            # Blocking Google requests remain in THIS disposable process.
            # Parent cancellation kills the entire process group and threads.
            try:
                await asyncio.to_thread(self.google,text,language,path)
                self.used.add('google')
            except Exception:
                path.unlink(missing_ok=True)
                raise Unavailable('all_providers_unavailable') from None

    async def render(self, text, directory, hint='pt'):
        text = clean_text(text)
        if not text or len(text)>MAX_INPUT:
            raise Unavailable('input_out_of_range')
        directory = Path(directory)
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        pieces = plan(text,hint)
        if not pieces:
            raise Unavailable('empty_text')
        paths = [directory/f'part_{i:04d}.mp3' for i in range(len(pieces))]
        # Only two tasks at a time; do not create hundreds of waiting tasks.
        for index in range(0,len(pieces),2):
            tasks = [asyncio.create_task(self.part(*pieces[i],paths[i])) for i in range(index,min(index+2,len(pieces)))]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)
                raise
        if sum(p.stat().st_size for p in paths)>MAX_MEDIA:
            raise Unavailable('synthesis_too_large')
        # Files have generated ASCII basenames; original text never becomes a
        # path, shell argument, FFmpeg option, URL, log or caption.
        listing = directory/'parts.ffconcat'
        listing.write_text('ffconcat version 1.0\n'+''.join("file '"+p.name+"'\n" for p in paths),encoding='utf-8')
        output = directory/'voice.ogg'
        ffmpeg, ffprobe = shutil.which('ffmpeg'),shutil.which('ffprobe')
        if not ffmpeg or not ffprobe:
            raise Unavailable('ffmpeg_missing')
        await execute([ffmpeg,'-nostdin','-hide_banner','-loglevel','error','-y',
            '-threads','1','-filter_threads','1','-f','concat','-safe','1','-i',str(listing),
            '-map','0:a:0','-vn','-map_metadata','-1','-ac','1','-ar','48000',
            '-c:a','libopus','-b:a','32k','-application','voip','-threads','1',str(output)],timeout=120)
        if not 256<=output.stat().st_size<=MAX_MEDIA:
            raise Unavailable('invalid_audio_size')
        info = json.loads(await execute([ffprobe,'-v','error','-show_entries',
            'stream=codec_name,codec_type:format=duration','-of','json',str(output)],timeout=10))
        audio = [row for row in info.get('streams',[]) if row.get('codec_type')=='audio']
        duration = float(info.get('format',{}).get('duration',0))
        if not audio or audio[0].get('codec_name')!='opus' or duration<=0:
            raise Unavailable('invalid_voice_format')
        return {'ok':True,'file':output.name,'duration':duration,
                'providers':sorted(self.used),'languages':sorted({lang for lang,_ in pieces}),
                'chunks':len(pieces),'bytes':output.stat().st_size}
