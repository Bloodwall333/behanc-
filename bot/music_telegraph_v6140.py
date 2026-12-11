"""Publish song metadata to official Telegraph, without blocking voice playback."""
from __future__ import annotations
import asyncio,html,json,logging,time
from pathlib import Path
from urllib.parse import urlsplit
from telegram import LinkPreviewOptions
from .xp.telegraph_manager import node
from .music_media import duration_label
LOG=logging.getLogger('media_guard.music.telegraph')

class MusicTelegraph:
    def __init__(self,service):
        self.service=service
        self.lock=asyncio.Lock()
        self.last_publish=0.0

    async def announce(self,track):
        # Keep provider failure out of the real-time playback path.
        async with self.lock:
            pub=self.service.xp.publisher
            pause=max(0,2.5-(time.monotonic()-self.last_publish))
            if pause:await asyncio.sleep(pause)
            self.last_publish=time.monotonic()
            pic=track.thumbnail if isinstance(track.thumbnail,str) else ''
            url=urlsplit(pic)
            if url.scheme!='https' or not url.netloc or '@' in url.netloc or len(pic)>1000:pic=''
            elements=[]
            if pic:elements.append(node('figure',node('img',src=pic)))
            elements.extend([node('h3',str(track.title)[:180]),node('p','Artist: '+str(track.artist)[:140]),
                             node('p','Duration: '+duration_label(track.duration)),
                             node('p','Source: '+str(track.source)[:80]),node('p','Status: playing when published')])
            try:
                token=await pub.access_token()
                data={'access_token':token,'title':str(track.title)[:180],
                      'content':json.dumps(elements,ensure_ascii=False),'return_content':'false'}
                result=await asyncio.wait_for(pub.request('createPage',data),timeout=17)
                link=result['url']
                if not link.startswith('https://telegra.ph/'):
                    raise RuntimeError('untrusted telegraph URL')
                options=LinkPreviewOptions(is_disabled=False,url=link,prefer_large_media=True,show_above_text=True)
                # MG112_TELEGRAPH_MESSAGE: link preview is the only play session notice.
                message = await self.service.bot.send_message(self.service.voice.cfg.chat_id,
                         '<a href="'+html.escape(link,quote=True)+'">x</a>',parse_mode='HTML',
                         link_preview_options=options,read_timeout=13,write_timeout=13)
                pins = getattr(self.service, 'mg99_pin', None)
                if pins is not None and hasattr(pins, 'note_music_telegraph'):
                    await pins.note_music_telegraph(track, message)
            except Exception as exc:
                LOG.warning('Music Telegraph unavailable | category=%s',type(exc).__name__)
                # The audio continues if Telegraph is unavailable. No separate cover image.
