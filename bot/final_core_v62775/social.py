"""Family-safe, online-only social prompts for BEHANC groups.

Commands are opt-in. An optional third-party API is bounded to ~3 seconds;
strict PG and online filters prevent physical dares and credential requests.
A built-in bank keeps the feature available during outages. SQLite tracks the
current message and recent prompts independently for every chat.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from collections import defaultdict
import hashlib
import html
import logging
from pathlib import Path
import secrets
import sqlite3
import time
import re

from .utils import is_valid_prompt

LOG=logging.getLogger('media_guard.final75.social')
BASE='https://api.truthordarebot.xyz/v1/'
KINDS=('truth','dare','wyr','nhie','icebreaker')
# No physical, adult, humiliating, financial or privacy-invasive activities.
LOCAL={
 'truth':(
  'Which online community helped you learn something genuinely useful?',
  'Which internet myth did you once believe before checking the facts?',
  'What is the most useful shortcut you learned for your phone or browser?',
  'Which movie character would you choose as your chat avatar, and why?',
  'What kind of message always makes your day better?',
  'Which forgotten website would you like to bring back?',
  'What was your favorite online discovery this month?',
  'Which playlist best describes your current mood?',
  'What internet trend do you find overrated?',
  'Which science topic have you recently searched out of curiosity?',
  'Which free app do you consider unexpectedly useful?',
  'Which language would you like to learn from online communities?',
  'Which fact shared in this chat changed your opinion?',
  'Which digital skill took you the longest to master?',
  'Which fictional universe would make the best group chat?',
  'Which video essay or documentary taught you something surprising?',
  'If you could redesign one chat feature, what would you change?',
  'Which emoji do you overuse in messages?',
  'Which online hobby are you curious about trying?',
  'Which movie or series would you recommend to this group?',
 ),
 'dare':(
  'Describe your favorite movie using only three emoji in this chat.',
  'Invent a fictional social network and post its slogan in one sentence.',
  'Write a movie review in exactly seven words in this chat.',
  'Create a harmless riddle and ask the group to solve it.',
  'Describe a game or app without naming it; let others guess.',
  'Post a two-line poem about the internet, without using the word internet.',
  'Invent a funny but respectful nickname for a fictional chatbot.',
  'Write a headline about an imaginary technology discovery.',
  'Summarize your favorite film without revealing a single character name.',
  'Share a keyboard shortcut and explain what it does.',
  'Invent a fictional podcast title and a ten-word description.',
  'Write an inspirational line using only words beginning with different letters.',
  'Pitch a fictional short video concept in one sentence.',
  'Invent a harmless browser extension and explain its purpose.',
  'Ask a thought-provoking question about technology ethics in the chat.',
  'Create a three-word name for a fictional online community.',
  'Translate a simple greeting into another language and explain it.',
  'Write a two-sentence sci-fi opening, then invite the group to continue it.',
  'Describe your dream workspace using only five words in a message.',
  'Invent an original quiz question about a public-domain historical fact.',
 ),
 'wyr':(
  'Would you rather have perfect subtitles for every video or instant translation for every chat?',
  'Would you rather explore the ocean through live cameras or explore space through telescopes?',
  'Would you rather have a private online library or a personal documentary archive?',
  'Would you rather master video editing or learn three programming languages?',
  'Would you rather watch only classic films or only new films for one year?',
  'Would you rather have unlimited digital storage or an instant file search?',
  'Would you rather design a video game world or create a film soundtrack?',
  'Would you rather read ten fascinating articles or watch one great documentary?',
  'Would you rather communicate by emoji for one day or only by voice messages?',
  'Would you rather discover a forgotten website or an unknown music artist?',
  'Would you rather make a collaborative comic or a collaborative playlist?',
  'Would you rather have a perfectly organized chat history or a searchable photo library?',
 ),
 'nhie':(
  'Never have I ever discovered a favorite song through a random online recommendation.',
  'Never have I ever learned something useful from a group chat.',
  'Never have I ever saved an article to read later and then forgotten about it.',
  'Never have I ever changed my profile picture three times in one day.',
  'Never have I ever watched an entire online lecture by accident.',
  'Never have I ever lost a draft because I closed a browser tab.',
  'Never have I ever joined an online community solely for one topic.',
  'Never have I ever spent an hour looking for the perfect playlist.',
  'Never have I ever made a custom wallpaper for my phone.',
  'Never have I ever found an old digital photo that brought back memories.',
  'Never have I ever discovered a movie through a short clip.',
  'Never have I ever used a keyboard shortcut that felt like magic.',
 ),
 'icebreaker':(
  'If this group published a digital magazine, what would its first cover story be?',
  'Which underrated website deserves more attention?',
  'What fictional character would make the best moderator of this group?',
  'If you could preserve one online service forever, which would it be?',
  'Which film deserves a sequel that still has not been made?',
  'What is the most interesting thing you saw on the web this week?',
  'If this chat were a film, what would its title be?',
  'Which historical mystery would you turn into a documentary series?',
  'What topic should our next group discussion explore?',
  'What would make online conversations more thoughtful?',
  'If you could teach everyone one digital skill, which would you choose?',
  'What is one clever accessibility feature all apps should have?',
 ),
}
# Carefully curated PT prompts; main Brazilian group never waits for translation.
LOCAL_PT={
 'truth':(
  'Qual comunidade online mais ajudou você a aprender algo útil?',
  'Qual filme você recomendaria para quem participa deste grupo?',
  'Qual recurso do navegador você gostaria que mais pessoas conhecessem?',
  'Qual descoberta na internet mais surpreendeu você neste mês?',
  'Qual música representa melhor o clima desta conversa?',
  'Qual habilidade digital você gostaria de dominar?',
  'Qual personagem fictício administraria bem este grupo?',
  'Qual documentário você indicaria para todos aqui?',
  'Qual aplicativo gratuito você considera indispensável?',
  'Que função você adicionaria a um aplicativo de mensagens?',
 ),
 'dare':(
  'Descreva seu filme favorito usando apenas três emojis nesta conversa.',
  'Invente uma rede social fictícia e publique seu slogan em uma frase.',
  'Escreva uma avaliação de filme em exatamente sete palavras no chat.',
  'Crie uma charada inofensiva e convide o grupo a resolvê-la.',
  'Descreva um aplicativo sem revelar o nome; deixe o grupo adivinhar.',
  'Escreva um poema de duas linhas sobre tecnologia nesta conversa.',
  'Invente um título para um podcast fictício e explique sua proposta.',
  'Crie uma manchete sobre uma descoberta científica imaginária.',
  'Compartilhe um atalho de teclado e explique sua utilidade.',
  'Crie uma pergunta criativa para um quiz de cultura digital.',
 ),
 'wyr':(
  'Você prefere legendas perfeitas para todos os vídeos ou tradução instantânea para todos os chats?',
  'Você prefere explorar o oceano por câmeras online ou o espaço por telescópios?',
  'Você prefere ter uma biblioteca digital ilimitada ou uma ferramenta de busca perfeita?',
  'Você prefere aprender edição de vídeo ou dominar três linguagens de programação?',
  'Você prefere assistir só a filmes clássicos ou só a lançamentos durante um ano?',
  'Você prefere criar a trilha sonora de um filme ou desenhar seu universo?',
  'Você prefere ter um arquivo pessoal de documentários ou uma coleção de livros digitais?',
  'Você prefere organizar o histórico inteiro do chat ou todas as suas fotografias?',
 ),
 'nhie':(
  'Eu nunca descobri uma música favorita por uma recomendação da internet.',
  'Eu nunca aprendi algo importante em uma conversa de grupo.',
  'Eu nunca salvei um artigo online para ler depois e acabei esquecendo.',
  'Eu nunca mudei a foto do perfil três vezes no mesmo dia.',
  'Eu nunca fechei uma aba do navegador e perdi um texto que estava escrevendo.',
  'Eu nunca entrei em uma comunidade online por causa de um único assunto.',
  'Eu nunca passei uma hora procurando a playlist perfeita.',
  'Eu nunca descobri um filme interessante por meio de um vídeo curto.',
 ),
 'icebreaker':(
  'Se este grupo publicasse uma revista digital, qual seria a primeira capa?',
  'Qual site pouco conhecido merece receber mais atenção?',
  'Que personagem fictício seria o melhor moderador deste grupo?',
  'Se você pudesse preservar um serviço online para sempre, qual seria?',
  'Qual assunto deveria entrar na próxima discussão do grupo?',
  'Qual foi a coisa mais curiosa que você encontrou na internet esta semana?',
  'Se esta conversa virasse um filme, qual seria seu título?',
  'Qual habilidade digital você ensinaria para todo mundo?',
 ),
}

ONLINE_TERMS=re.compile(r'\b(?:online|chat|group|telegram|web|website|internet|browser|app|emoji|avatar|playlist|movie|film|video|comment|message|profile|post|digital|search|song|meme|username|fictional|technology|software|download|screen|gif|music|story|text)\b',re.I)

class SocialStore:
    def __init__(self,data_dir):
        self.path=Path(data_dir)/'be_social_v62775.sqlite3'
        self.path.parent.mkdir(parents=True,exist_ok=True)
        if self.path.is_symlink():raise OSError('Refusing symlinked social DB')
        self._bootstrap()
    @contextmanager
    def _connect(self):
        db=sqlite3.connect(self.path,timeout=3)
        try:
            db.execute('PRAGMA busy_timeout=3000')
            with db:
                yield db
        finally:
            db.close()
    def _bootstrap(self):
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS messages (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, kind TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(chat_id,message_id))')
            db.execute('CREATE TABLE IF NOT EXISTS seen (chat_id INTEGER NOT NULL, kind TEXT NOT NULL, digest TEXT NOT NULL, stamp REAL NOT NULL, PRIMARY KEY(chat_id,kind,digest))')
        self.path.chmod(0o600)
    def record(self,chat_id,message_id,kind,text):
        now=time.time();hash_=hashlib.sha256(text.encode()).hexdigest()
        with self._connect() as db:
            db.execute('INSERT OR REPLACE INTO messages VALUES(?,?,?,?)',(chat_id,message_id,kind,now))
            db.execute('INSERT OR REPLACE INTO seen VALUES(?,?,?,?)',(chat_id,kind,hash_,now))
            db.execute('DELETE FROM messages WHERE updated<?',(now-2*86400,))
            db.execute('DELETE FROM seen WHERE stamp<?',(now-7*86400,))
    def known(self,chat_id,message_id):
        with self._connect() as db:
            row=db.execute('SELECT kind FROM messages WHERE chat_id=? AND message_id=? AND updated>?',(chat_id,message_id,time.time()-2*86400)).fetchone()
            return row[0] if row else None
    def previous(self,chat_id,kind):
        with self._connect() as db:
            rows=db.execute('SELECT digest FROM seen WHERE chat_id=? AND kind=? ORDER BY stamp DESC LIMIT 30',(chat_id,kind)).fetchall()
            return {x[0] for x in rows}

class Social:
    def __init__(self,service):
        self.s=service
        self.store=SocialStore(service.config.data_dir)
        self.sem=asyncio.Semaphore(2)
        self.locks=defaultdict(asyncio.Lock)
        self.user_times={}
        self.group_times={}
        self.backoff=0.0
    def _throttle(self,chat_id,user_id):
        now=time.monotonic();key=(chat_id,user_id)
        if now-self.user_times.get(key,-1e9)<4.5:return False
        if now-self.group_times.get(chat_id,-1e9)<1.5:return False
        if len(self.user_times)>2500:self.user_times.clear()
        if len(self.group_times)>500:self.group_times.clear()
        self.user_times[key]=now;self.group_times[chat_id]=now
        return True
    async def _remote(self,kind):
        if kind=='icebreaker' or time.monotonic()<self.backoff:return None
        try:
            async with self.sem:
                async with asyncio.timeout(3.2):
                    data=await self.s.web.json(BASE+kind+'?rating=pg')
            if not isinstance(data,dict) or str(data.get('rating','')).upper()!='PG':return None
            prompt=data.get('question')
            if is_valid_prompt(prompt) and ONLINE_TERMS.search(prompt):
                return prompt.strip()
            return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.backoff=time.monotonic()+45
            LOG.debug('Online prompt provider unavailable: %s',type(exc).__name__)
            return None
    def _local(self,kind,previous,language='en'):
        pool=LOCAL_PT[kind] if language=='pt' else LOCAL[kind]
        options=[p for p in pool if hashlib.sha256(p.encode()).hexdigest() not in previous]
        return secrets.choice(options if options else pool)
    def _locale(self,chat_id):
        multi=getattr(self.s,'multigroup',None)
        try:return multi.language(chat_id) if multi else 'pt'
        except Exception:return 'pt'
    async def generate(self,chat_id,kind):
        previous=await asyncio.to_thread(self.store.previous,chat_id,kind)
        lang=self._locale(chat_id)
        # Brazilian groups use carefully curated translated prompts instantly.
        # English groups may query the PG provider with a short deadline.
        remote=await self._remote(kind) if lang=='en' else None
        if remote and hashlib.sha256(remote.encode()).hexdigest() not in previous:
            return remote,'internet'
        return self._local(kind,previous,lang),'local'
    @staticmethod
    def _view(kind,text,lang='en'):
        """Exactly one unformatted, single-paragraph user-visible sentence."""
        # Remove accidental line breaks and text-format wrappers from provider payload.
        cleaned=re.sub(r'\s+',' ',str(text or '').strip()).strip()
        cleaned=cleaned.strip('\"\'“”‘’` ')
        if not cleaned:
            cleaned='Qual assunto você gostaria de discutir?' if lang=='pt' else 'What would you like to discuss?'
        return cleaned[0].upper()+cleaned[1:]

    async def command(self,update,context):
        chat=update.effective_chat;msg=update.effective_message;user=update.effective_user
        if not chat or not msg or not user or chat.type not in ('group','supergroup'):return
        kind=msg.text.split()[0].split('@')[0].lstrip('/').lower()
        if kind not in KINDS:return
        if not self._throttle(chat.id,user.id):return
        async with self.locks[chat.id]:
            prompt,source=await self.generate(chat.id,kind)
            try:
                posted=await self.s.bot.send_message(chat_id=chat.id,text=self._view(kind,prompt,self._locale(chat.id)),
                    message_thread_id=getattr(msg,'message_thread_id',None))
            except Exception as exc:
                LOG.warning('Social send failed: %s',type(exc).__name__);return
            await asyncio.to_thread(self.store.record,chat.id,posted.message_id,kind,prompt)
    async def callback(self,update,context):
        q=update.callback_query
        if not q:return
        chat=update.effective_chat;user=update.effective_user
        if not chat or not user or chat.type not in ('group','supergroup') or not q.message:
            await q.answer();return
        action=(q.data or '').rsplit(':',1)[-1]
        if action not in ('next','change'):
            await q.answer();return
        if not self._throttle(chat.id,user.id):
            await q.answer('Try again shortly.');return
        async with self.locks[chat.id]:
            original=await asyncio.to_thread(self.store.known,chat.id,q.message.message_id)
            if original not in KINDS:
                await q.answer('This prompt has expired.');return
            kind=original
            if action=='change':
                kind=KINDS[(KINDS.index(kind)+1)%len(KINDS)]
            # Acknowledge before accessing the network.
            await q.answer()
            prompt,source=await self.generate(chat.id,kind)
            try:
                await q.edit_message_text(self._view(kind,prompt,self._locale(chat.id)),reply_markup=None)
            except Exception as exc:
                if 'not modified' not in str(exc).lower():
                    LOG.warning('Social edit failed: %s',type(exc).__name__)
                return
            await asyncio.to_thread(self.store.record,chat.id,q.message.message_id,kind,prompt)
