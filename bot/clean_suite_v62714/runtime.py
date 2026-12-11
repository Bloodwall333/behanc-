"""Media Guard clean extension: safe command catalogue, local quiz, OCR, Telegraph cover."""
from __future__ import annotations
import asyncio
import html
import json
import logging
import os
from collections import Counter
from pathlib import Path
from telegram.ext import CommandHandler
from . import ocr

LOG=logging.getLogger('media_guard.clean62714')
BANK_PATH=Path(__file__).with_name('quiz_bank.json')
HIDE_ALIASES=frozenset({'bot','filosofia','memes','profile','rank','ranking'})
COVER_DESCRIPTIONS={
    'tcover':'Capa do guia /help no Telegraph; na DM define padrão global.',
    'panelcover':'Capa da página Telegraph do Control Center (grupo selecionado).',
    'xpcover':'Capa de perfil XP no Telegraph; NÃO é a notificação de subida.',
    'xplevelbg':'Fundo da imagem fixa de subida de nível XP.',
    'wcover':'Banner do ranking /w (restrito ao proprietário autorizado).',
    'screencover':'Capa da prévia e dos relatórios de /screen.',
    'dorkcover':'Capa da página de pesquisa OSINT/dork no Telegraph.',
    'dcover':'Capa definida pelo módulo visual /d, se presente.',
    'acover':'Capa do módulo de atividade, se presente.',
    'cover':'Capa adicional de outro módulo, se presente.',
}


def registered_commands(app):
    names=set()
    for handlers in getattr(app,'handlers',{}).values():
        for h in handlers:
            if h.__class__.__name__=='CommandHandler':
                names.update(str(c).lower() for c in getattr(h,'commands',()))
    return names


def _setup_quiz():
    from .. import quiz_cognitive as quiz
    if getattr(quiz,'_MG_QUIZ_62714',False):return 0
    data=json.loads(BANK_PATH.read_text('utf8'))
    keys={item[2].casefold().strip() for item in quiz.OBJECTIVE}
    total=0
    for tier,subject,q,options,answer in data:
        if (tier not in ('easy','medium','hard') or not 4<=len(q)<=280 or
            len(options)!=4 or any(not 1<=len(o)<=95 for o in options) or
            not 0<=answer<=3 or q.casefold().strip() in keys):
            raise ValueError('quiz data validation error')
        quiz.OBJECTIVE.append((tier,subject,q,tuple(options),answer))
        keys.add(q.casefold().strip());total+=1
    # New default progression is accessible and cyclic, unlike hard-only after 12 quizzes.
    quiz.difficulty_for=lambda number: ('easy','easy','medium','easy','medium','easy','hard','easy','medium','easy','medium','easy')[int(number)%12]
    quiz._MG_QUIZ_62714=True
    return total


def _hide_obsolete_menu_aliases():
    from .. import handlers
    hidden=HIDE_ALIASES
    handlers.COMMON[:]=[(k,v) for k,v in handlers.COMMON if k not in hidden]
    handlers.ADMIN[:]=[(k,v) for k,v in handlers.ADMIN if k not in hidden]
    try:
        from .. import command_directory as directory
        if not getattr(directory,'_mg_clean_62714',False):
            orig=directory.registered_commands
            directory.registered_commands=lambda app: frozenset(orig(app)-hidden)
            directory._mg_clean_62714=True
    except ImportError:
        pass


class CoverManager:
    def __init__(self,service):
        self.s=service
        self.folder=Path(service.config.data_dir)/'panel_telegraph_covers'

    def _path(self,chat_id):
        return self.folder / (str(int(chat_id))+'.json')

    def get(self,chat_id):
        for cid in (int(chat_id),0):
            path=self._path(cid)
            try:
                data=json.loads(path.read_text('utf8'))
                if isinstance(data,dict) and isinstance(data.get('url'),str):
                    return data['url']
            except (OSError,ValueError):
                pass
        return ''

    async def set(self,chat_id,raw):
        from ..xp.xp_cover_manager import verify_cover
        url=await verify_cover(self.s,raw)
        self.folder.mkdir(parents=True,exist_ok=True)
        import tempfile
        fd,temp=tempfile.mkstemp(dir=self.folder,prefix='.pc62714_')
        try:
            with os.fdopen(fd,'w',encoding='utf8') as f:
                json.dump({'url':url},f);f.flush();os.fsync(f.fileno())
            os.replace(temp,self._path(chat_id))
        finally:
            if os.path.exists(temp):os.unlink(temp)

    def remove(self,chat_id):
        self._path(chat_id).unlink(missing_ok=True)

    def decorate(self, chat_id, user_id, kind, title, nodes):
        """Limit to Control Center pages; do not leak a group cover into other pages."""
        identity=(str(kind)+' '+str(title)).casefold()
        is_panel=('control center' in identity or 'control_center' in identity or
            ('panel' in identity and ('control' in identity or 'painel' in identity)))
        if not is_panel or not isinstance(nodes,list):
            return nodes
        url=self.get(chat_id)
        if not url:return nodes
        from ..xp.telegraph_manager import cover_node
        rendered=cover_node(url)
        # Prevent duplicating identical cover when other modules already supply one.
        if nodes and nodes[0]==rendered:return nodes
        return [rendered, *nodes]


def _wrap_publisher(service,mgr):
    publisher=getattr(getattr(service,'xp',None),'publisher',None)
    if publisher is None or getattr(publisher,'_mg_panelcover_62714',False):return False
    original=publisher.publish
    async def patched(chat_id,user_id,kind,title,nodes):
        nodes=mgr.decorate(chat_id,user_id,kind,title,nodes)
        return await original(chat_id,user_id,kind,title,nodes)
    publisher.publish=patched
    publisher._mg_panelcover_62714=True
    return True


def _wrap_ocr():
    try:
        from ..trs_v6277 import runtime as trs
        trs.extract_reply_text=ocr.extract_reply_text
        if getattr(trs,'TRS',None) is not None and not getattr(trs.TRS,'_mg_ocr_help_62714',False):
            previous=trs.TRS._send
            async def diagnostic(self,bot,message,text):
                reply=getattr(message,'reply_to_message',None)
                if (text=='Não encontrei texto para traduzir.' and reply is not None and
                    getattr(reply,'sticker',None)):
                    present=await ocr.langs_available()
                    if not present:
                        text=('Não consegui ler o texto da figurinha. OCR indisponível; '
                              'o administrador pode consultar /trscheck.')
                    elif 'rus' not in present:
                        text=('Não consegui ler o texto da figurinha. Para russo, '
                              'instale tesseract-ocr-rus e consulte /trscheck.')
                    else:
                        text=('Não foi possível reconhecer texto legível nesta figurinha. '
                              'Tente uma imagem estática mais nítida.')
                return await previous(self,bot,message,text)
            trs.TRS._send=diagnostic
            trs.TRS._mg_ocr_help_62714=True
        return True
    except ImportError:
        return False


def install(app,service,handlers):
    """Called after XP setup; requires no modification of existing business files."""
    if getattr(service,'_mg_clean_62714',False):return
    additions=_setup_quiz()
    _hide_obsolete_menu_aliases()
    mgr=CoverManager(service)
    service._mg_panel_cover_manager=mgr
    _wrap_publisher(service,mgr)
    ocr_active=_wrap_ocr()

    async def _can_manage(update):
        user=update.effective_user
        if not user:raise PermissionError('Identificação do usuário indisponível.')
        chat=update.effective_chat
        if chat and chat.type in ('group','supergroup'):
            cid=chat.id
        else:
            cid=await service.db.selected_group(user.id)
            if cid is None:raise ValueError('Selecione o grupo na DM usando /panel.')
        await service.require_admin(user.id,cid)
        return cid

    async def panelcover(update,context):
        try:
            cid=await _can_manage(update)
            args=context.args or []
            if len(args)>1:raise ValueError('Use /panelcover URL | status | remover')
            op=args[0] if args else 'status'
            if op.casefold() in ('status','show'):
                message='Capa do Control Center: '+('configurada' if mgr.get(cid) else 'não configurada')
            elif op.casefold() in ('remove','remover','off','clear'):
                mgr.remove(cid);message='Capa do Control Center removida.'
            else:
                await mgr.set(cid,op)
                message='Capa do Control Center salva. A próxima publicação Telegraph compatível usará a nova capa.'
        except (ValueError,PermissionError) as exc:
            message=str(exc)
        except Exception as exc:
            LOG.warning('panelcover failed: %s',type(exc).__name__)
            message='Não foi possível validar a URL da imagem.'
        return await service.bot.send_message(chat_id=update.effective_chat.id,text=message)

    async def covers(update,context):
        names=registered_commands(app)
        lines=['<b>CAPAS DISPONÍVEIS | MEDIA GUARD</b>']
        listed=set()
        for name,desc in COVER_DESCRIPTIONS.items():
            if name in names:
                lines.append(f'<b>/{html.escape(name)}</b> · {html.escape(desc)}')
                listed.add(name)
        for name in sorted(names-listed):
            if name.endswith('cover') or name.endswith('banner'):
                lines.append(f'<b>/{html.escape(name)}</b> · Capa opcional registrada por outro módulo; consulte /help.')
        lines.append('Use <code>/panelcover URL</code> para a capa do Control Center.')
        lines.append('Comandos não instalados não são listados.')
        return await service.bot.send_message(chat_id=update.effective_chat.id,text='\n'.join(lines),parse_mode='HTML')

    async def quiztopics(update,context):
        # MG_QUIZ_ENGINE_62758
        new_engine = getattr(service, "quiz_engine_v62757", None)
        if new_engine is not None:
            info = await asyncio.to_thread(new_engine.info)
            counts = info["counts"]
            pictures = info["visual"]
            lines = ["QUIZ | MATÉRIAS",
                f"{sum(counts.values())} questões revisadas no catálogo fixo",
                f"Fácil: {counts.get('easy',0)} | Médio: {counts.get('medium',0)} | Difícil: {counts.get('hard',0)}",
                f"Imagens em médio: {pictures.get('medium',0)}/{counts.get('medium',0)}",
                f"Imagens em difícil: {pictures.get('hard',0)}/{counts.get('hard',0)}",
                "Mais 30 modelos paramétricos sob demanda, sem reciclagem",
                "Comandos: /quizeasy /quizmed /quizhard",
                "Compatíveis: /quiz easy|medium|hard|random",
                "", "MATÉRIAS DO CATÁLOGO:"]
            lines.extend(f"{category}: {amount}" for category,amount in sorted(info["subjects"].items()))
            return await service.bot.send_message(chat_id=update.effective_chat.id, text="\n".join(lines)[:3900],
                message_thread_id=getattr(update.effective_message,"message_thread_id",None))
        from ..quiz_cognitive import OBJECTIVE
        counts=Counter(row[1] for row in OBJECTIVE)
        lines=['<b>QUIZ | MATÉRIAS</b>',f'{len(OBJECTIVE)} perguntas disponíveis']
        lines.extend(f'{html.escape(sub)}: {qty}' for sub,qty in sorted(counts.items()))
        lines.append('Modos: /quiz easy, /quiz medium, /quiz hard, /quiz random.')
        return await service.bot.send_message(chat_id=update.effective_chat.id,text='\n'.join(lines),parse_mode='HTML')

    async def trscheck(update,context):
        try:
            await _can_manage(update)
        except (ValueError,PermissionError):
            return
        available=await ocr.langs_available()
        configured=ocr.languages(available)
        text=('TRS OCR | Tesseract: '+ ('ativo' if available else 'indisponível') +
              '\nIdiomas instalados: '+ (', '.join(available) if available else 'nenhum')+
              '\nIdiomas utilizados: '+ (configured or 'nenhum')+
              '\nRusso precisa de tesseract-ocr-rus; inglês de tesseract-ocr-eng.'+
              '\nWEBP e WEBM: OCR. TGS: prévia estática, quando disponível.')
        return await service.bot.send_message(chat_id=update.effective_chat.id,text=text)

    app.add_handler(CommandHandler('panelcover',panelcover))
    app.add_handler(CommandHandler('covers',covers))
    app.add_handler(CommandHandler('quiztopics',quiztopics))
    app.add_handler(CommandHandler('trscheck',trscheck))
    from .. import handlers as handlers_mod
    for name,description in (
        ('covers','Lista capas e funções realmente disponíveis'),
        ('quiztopics','Lista as matérias do quiz'),
        ('panelcover','Configura a capa do Control Center no Telegraph'),
        ('trscheck','Diagnóstico dos idiomas OCR das figurinhas')):
        target=handlers_mod.ADMIN if name in ('panelcover','trscheck') else handlers_mod.COMMON
        if not any(k==name for k,_ in target):target.append((name,description))
    service._mg_clean_62714=True
    LOG.info('CLEAN SUITE 62714 | quiz_added=%d | OCR=%s | panelcover=yes | aliases_hidden=%s',
        additions,ocr_active,','.join(sorted(HIDE_ALIASES)))
