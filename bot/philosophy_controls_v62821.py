"""Independent /fcover and /fportrait with owner-only, validated images.

No arbitrary URL fetch beyond the existing HTTPS/SSRF-safe Web service.
All operations are confined to data/philosophy_v62821; never touch /dcover.
"""
from __future__ import annotations

import asyncio
import io
import os
import tempfile
import logging
from pathlib import Path
from urllib.parse import urlsplit
from PIL import Image, ImageOps
from telegram.ext import CommandHandler
from .link_media import safe_link
from .philosophy_v62821 import cover_path, portrait_path
from .profile_brand_v616 import _owner_id

LOG=logging.getLogger('media_guard.philosophy62821')
MAX_TRANSFER=4_000_000
MAX_SAVED=2_500_000


def encode_image(data,kind):
    if not 100<=len(data)<=MAX_TRANSFER:raise ValueError('Arquivo inválido ou maior que 4 MB.')
    with Image.open(io.BytesIO(data)) as src:
        if src.format not in ('JPEG','PNG','WEBP'):
            raise ValueError('Utilize JPEG, PNG ou WEBP.')
        if src.width*src.height>20_000_000 or min(src.size)<180:
            raise ValueError('Dimensões incompatíveis.')
        im=ImageOps.exif_transpose(src).convert('RGB')
        if kind=='cover':
            if im.width / max(1,im.height)<1.2:
                raise ValueError('O banner deve ser horizontal.')
            im.thumbnail((1700,1000),Image.Resampling.LANCZOS)
        else:
            im.thumbnail((1400,1400),Image.Resampling.LANCZOS)
        b=io.BytesIO();im.save(b,'JPEG',quality=86,optimize=True)
        body=b.getvalue()
        if not 500<len(body)<=MAX_SAVED:raise ValueError('A imagem processada é muito grande.')
        return body


def atomic_write(p,data):
    if p.is_symlink() or p.parent.is_symlink():raise ValueError('Destino inseguro.')
    p.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.philo-',suffix='.tmp',dir=str(p.parent))
    try:
        with os.fdopen(fd,'wb') as out:
            out.write(data);out.flush();os.fsync(out.fileno())
        os.chmod(name,0o600)
        os.replace(name,p)
    finally:
        if os.path.exists(name):os.unlink(name)


class PhilosophyControls:
    def __init__(self,service):self.service=service

    async def _respond(self,context,message,value):
        kwargs={'chat_id':message.chat_id,'text':value}
        thread=getattr(message,'message_thread_id',None)
        if thread is not None:kwargs['message_thread_id']=thread
        try:await context.bot.send_message(**kwargs)
        except Exception as exc:LOG.warning('Could not confirm philosophy config: %s',type(exc).__name__)

    async def _handle(self,update,context,kind):
        msg=update.effective_message
        user=update.effective_user
        if msg is None or user is None:return
        if user.id!=_owner_id():
            await self._respond(context,msg,'Apenas o proprietário pode alterar essa imagem.');return
        path=(cover_path if kind=='cover' else portrait_path)(self.service.config.data_dir,msg.chat_id)
        title='Banner' if kind=='cover' else 'Retrato'
        arg=' '.join(context.args or []).strip()
        if not arg:arg='set' if getattr(getattr(msg,'reply_to_message',None),'photo',None) else 'status'
        if arg.casefold() in ('off','remove','clear'):
            try:
                if path.is_symlink():raise ValueError('Destino inseguro.')
                await asyncio.to_thread(path.unlink,missing_ok=True)
                await self._respond(context,msg,f'{title} removido.')
            except (OSError,ValueError):await self._respond(context,msg,'Não foi possível remover a imagem.')
            return
        if arg.casefold() in ('status','show'):
            if path.is_file():value=f'{title} configurado para este grupo.'
            else:value=('Sem banner personalizado.' if kind=='cover' else 'Retrato padrão ativo.')
            await self._respond(context,msg,value)
            return
        try:
            async with asyncio.timeout(40):
                if arg.casefold()=='set':
                    reply=getattr(msg,'reply_to_message',None)
                    photos=getattr(reply,'photo',None)
                    if not photos:raise ValueError('Responda a uma fotografia com o comando.')
                    chosen=photos[-1]
                    if chosen.file_size and chosen.file_size>MAX_TRANSFER:
                        raise ValueError('Fotografia maior que 4 MB.')
                    f=await context.bot.get_file(chosen.file_id,read_timeout=18)
                    raw=bytes(await f.download_as_bytearray(read_timeout=20))
                else:
                    url=safe_link(arg)
                    if urlsplit(url).scheme!='https':raise ValueError('Use HTTPS público.')
                    raw,_,code=await self.service.web.bytes(url,limit=MAX_TRANSFER)
                    if code!=200:raise ValueError('Imagem indisponível.')
                result=await asyncio.to_thread(encode_image,raw,kind)
                await asyncio.to_thread(atomic_write,path,result)
        except (ValueError,OSError,TimeoutError) as exc:
            await self._respond(context,msg,str(exc)[:180]);return
        except Exception as exc:
            LOG.warning('Philosophy image update failed: %s',type(exc).__name__)
            await self._respond(context,msg,'Não foi possível obter a imagem. Verifique a conexão.');return
        await self._respond(context,msg,f'{title} atualizado.')

    async def fcover(self,update,context):await self._handle(update,context,'cover')
    async def fportrait(self,update,context):await self._handle(update,context,'portrait')


def install(app,service):
    controller=PhilosophyControls(service)
    app.add_handler(CommandHandler('fcover',controller.fcover))
    app.add_handler(CommandHandler('fportrait',controller.fportrait))
    LOG.info('Philosophy 6.28.21 registered: /fcover /fportrait')
    return controller
