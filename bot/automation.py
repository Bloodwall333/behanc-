"""Persistent, independent group schedules and one current publication per module."""
from .source_guard_v62841 import guard as source_guard41, delay as source_delay41
import asyncio
from collections import defaultdict
import json
import logging
import time
from telegram import InputFile, LinkPreviewOptions
from telegram.error import BadRequest
from .content_config import KINDS, DEFAULTS, DIFFICULTIES, Interval
from .service import escaped
from .web import SourceUnavailable

UNSET = object()

class Automation:
    def __init__(self, service, content):
        self.s, self.content = service, content
        self.jobs = {}
        self.slots = asyncio.Semaphore(3)
        self.news_slot = asyncio.Semaphore(1)
        self.module_locks = defaultdict(asyncio.Lock)
        self.failures = defaultdict(int)
        # MG_LATENCY_62728_CHAT: only in-memory cooldown, not a database change.
        self._unreachable_until = {}

    async def settings(self, chat_id, kind):
        if kind not in KINDS: raise ValueError('Unknown publication module.')
        row = await self.s.db.query('SELECT * FROM content_settings WHERE chat_id=? AND kind=?', (chat_id,kind), one=True)
        if not row:
            group = await self.s.db.group(chat_id)
            if not group: raise ValueError('Register this group through /panel first.')
            seconds = DEFAULTS[kind]
            enabled = int(group['news_enabled']) if kind == 'news' else 0
            await self.s.db.execute('INSERT OR IGNORE INTO content_settings VALUES(?,?,?,?,?,?,?,?)', (chat_id,kind,enabled,seconds,seconds,time.time()+seconds,'{}',None))
            row = await self.s.db.query('SELECT * FROM content_settings WHERE chat_id=? AND kind=?', (chat_id,kind), one=True)
        row['options'] = json.loads(row['options'])
        return row

    async def configure(self, user_id, chat_id, kind, *, interval=None, enabled=None, difficulty=None, thread_id=UNSET):
        if kind not in KINDS: raise ValueError('Unknown publication module.')
        if difficulty is not None and (kind != 'quiz' or difficulty not in DIFFICULTIES):
            raise ValueError('Quiz difficulty: random, easy, medium, hard.')
        await self.s.require_admin(user_id, chat_id, need_delete=enabled is not False)
        async with self.s.locks[chat_id]:
            current = await self.settings(chat_id, kind)
            interval = interval or Interval(current['interval_min'], current['interval_max'])
            active = current['enabled'] if enabled is None else int(enabled)
            options = dict(current['options'])
            if difficulty is not None: options['difficulty'] = difficulty
            thread = current['thread_id'] if thread_id is UNSET else thread_id
            db = self.s.db
            async with db.lock:
                try:
                    await db.conn.execute('BEGIN IMMEDIATE')
                    await db.conn.execute('UPDATE content_settings SET enabled=?,interval_min=?,interval_max=?,next_at=?,options=?,thread_id=? WHERE chat_id=? AND kind=?', (active,interval.minimum,interval.maximum,time.time()+interval.next_seconds(),json.dumps(options),thread,chat_id,kind))
                    if kind == 'news':
                        await db.conn.execute('UPDATE groups SET news_enabled=?,version=version+1,updated_at=? WHERE chat_id=?', (active,time.time(),chat_id))
                    await db.conn.commit()
                except BaseException:
                    await db.conn.rollback()
                    raise
        self._unreachable_until.pop(chat_id, None)
        logging.getLogger('media_guard').info('Agendamento configurado | usuário=%s | grupo=%s | módulo=%s | ativo=%s | intervalo=%s', user_id,chat_id,kind, bool(active),interval.label())
        return await self.settings(chat_id,kind)

    async def active(self, chat_id, kind, scheduled=False):
        if time.monotonic() < self._unreachable_until.get(chat_id, 0):
            return False
        group = await self.s.db.group(chat_id)
        if not group or not group['active']: return False
        if kind in ('quiz','brain') and not group['games_enabled']: return False
        if kind == 'news': return group['news_enabled']
        if scheduled:
            row = await self.settings(chat_id,kind)
            return bool(row['enabled'])
        return True

    @source_guard41  # MG41_RUNTIME_SHIP
    async def publish(self, chat_id, kind, *, scheduled=False, difficulty=None, prefer_visual=False):
        async with self.module_locks[(chat_id,kind)]:
            if not await self.active(chat_id,kind,scheduled): return False
            if kind == 'news': return bool(await self.s.news.cycle(chat_id))
            cfg = await self.settings(chat_id,kind)
            thread = cfg['thread_id']
            quiz_engine = getattr(self.s, 'quiz_engine_v62757', None) if kind in ('quiz', 'brain') else None
            if kind in ('quiz', 'brain'):
                if quiz_engine is not None:
                    data = await asyncio.to_thread(quiz_engine.reserve, chat_id,
                        'medium' if kind == 'brain' else (difficulty or cfg['options'].get('difficulty','random')),
                        kind, prefer_visual)
                else:
                    data = await self.content.quiz(chat_id, 'medium' if kind == 'brain' else (difficulty or cfg['options'].get('difficulty','random')), kind=kind)
            # MG_QUIZ_ENGINE_62757
            elif kind == 'philosophy':
                # MG24_PHILOSOPHY_DIRECT_SOURCES: only imported, referenced texts.
                from .philosophy_v62821 import choose_quote, choose_art, render_quote
                recent = await self.s.publications.seen(chat_id, 'philosophy')
                data = await asyncio.to_thread(
                    choose_quote, recent,
                    data_dir=self.s.config.data_dir, chat_id=chat_id)
                portrait, banner = await asyncio.to_thread(
                    choose_art, self.s.config.data_dir, chat_id)
                quote_image = await asyncio.to_thread(
                    render_quote, data, portrait=portrait, cover=banner)
            elif kind in ('memes', 'videonews'):
                data = await (self.content.meme(chat_id) if kind == 'memes' else self.content.videos(chat_id, 'news'))
            elif kind in ('headlines', 'cyber', 'science'):
                data = await self.s.briefs.brief(chat_id, kind)
            elif kind == 'history':
                data = await self.s.briefs.on_this_day(chat_id)
            else:
                data = await self.content.encyclopedia(chat_id,kind)
            quiz_poll_id = None
            async with self.s.locks[chat_id]:
                if not await self.active(chat_id,kind,scheduled):
                    if quiz_engine is not None:
                        await asyncio.to_thread(quiz_engine.release, data)
                    return False
                ids = []
                try:
                    if kind in ('quiz','brain'):
                        labels = {'easy':'Fácil','medium':'Médio','hard':'Difícil'}
                        if quiz_engine is not None and data.visual is not None:
                            from io import BytesIO as _QuizBytes
                            image_bytes = (await self.s.multigroup.render_quiz_image(chat_id,data,quiz_engine)
                                if getattr(self.s,'multigroup',None) is not None
                                else await asyncio.to_thread(quiz_engine.render_stimulus,data))  # MG_MULTIGROUP_I18N_v62761
                            image_buffer = _QuizBytes(image_bytes)
                            image_buffer.name = 'quiz_prova.jpg'
                            photo_msg = await self.s.bot.send_photo(
                                chat_id=chat_id, photo=image_buffer, caption=None,
                                message_thread_id=thread)
                            ids.append(photo_msg.message_id)
                        message = await self.s.bot.send_poll(chat_id, data.question, data.options,
                            type='quiz', correct_option_ids=[data.correct],
                            is_anonymous=(quiz_engine is None), allows_multiple_answers=False,
                            open_period=min(3600, max(10,cfg['interval_min']-2)) if scheduled else 300,
                            explanation=f'Quiz cognitivo revisado. Nível: {labels.get(data.difficulty,"Médio")}.',
                            description=f'{data.category[:150]} | Questão revisada de raciocínio',
                            message_thread_id=thread)
                        ids.append(message.message_id)
                        if quiz_engine is not None:
                            quiz_poll_id = message.poll.id
                            await asyncio.to_thread(quiz_engine.commit, data,quiz_poll_id,message.message_id)
                        key = data.key
                    
                    elif kind == 'philosophy':
                        from io import BytesIO
                        # MG24: branding is in the card; /dcover must not overlay /f.
                        buffer=BytesIO(quote_image)
                        buffer.name='chacal_quote.jpg'
                        message=await self.s.bot.send_photo(chat_id,photo=buffer,caption=None,
                                                             message_thread_id=thread)
                        key=data['key']
                    elif kind in ('memes','videonews'):
                        # BEHANC_CONSOLIDATED_1_DELIVERY
                        from .behanc_consolidated.delivery import send_media
                        message = await send_media(self.s.bot, chat_id, data, thread=thread,
                            caption=None if kind == 'memes' else data.get('title', '')[:130])
                        key = data['key']
                        data['raw'] = b''
                    else:
                        label = {'philosophy':'FILOSOFIA','facts':'CURIOSIDADE','debate':'TEMA PARA DEBATE', 'headlines':'WORLD HEADLINES', 'cyber':'CYBERSECURITY', 'science':'SCIENCE BRIEF', 'history':'ON THIS DAY'}[kind]
                        tail = '\n\nQuais argumentos sustentam ou contestam essa ideia? Apresente uma razão e responda aos argumentos do grupo.' if kind == 'debate' else ''
                        reference = f'\n\nReferência: {escaped(data.credit[:300])}' if data.credit else ''
                        text = f'<b>{label}</b>\n\n<b>{escaped(data.title[:150])}</b>\n\n{escaped(data.text[:1800])}{tail}{reference}\n\nFonte: {escaped(data.url)}'
                        message = await self.s.bot.send_message(chat_id,text,parse_mode='HTML',message_thread_id=thread,
                            link_preview_options=LinkPreviewOptions(is_disabled=True))
                        key = data.key
                    if message.message_id not in ids: ids.append(message.message_id)
                    await self.s.publications.commit(chat_id,kind,ids,key)
                    
                    if kind in ('memes','videonews'):
                        await asyncio.to_thread(self.content.mark_video_published, chat_id, data)
                        
                except BaseException:
                    try:
                        await self.s.publications.rollback_sent(chat_id,ids)
                    finally:
                        if quiz_engine is not None:
                            if quiz_poll_id:
                                await asyncio.to_thread(quiz_engine.rollback_commit,data,quiz_poll_id)
                            await asyncio.to_thread(quiz_engine.release,data)
                    raise
            return True

    async def perform(self, row):
        key = (row['chat_id'],row['kind'])
        try:
            async with (self.news_slot if row['kind'] == 'news' else self.slots):
                try:
                    success = await self.publish(*key,scheduled=True)
                except asyncio.CancelledError: raise
                except Exception as exc:
                    success = False
                    missing_chat = isinstance(exc, BadRequest) and 'chat not found' in str(exc).lower()
                    if missing_chat:
                        # MG110: do not keep attempting unreachable chats every few hours.
                        # Explicit user reconfiguration clears the in-memory guard.
                        self._unreachable_until[row['chat_id']] = time.monotonic() + 24 * 3600
                        logging.getLogger('media_guard.automation').warning(
                            'MG110 CHAT | unreachable; 24h retry cooldown | chat=%s', row['chat_id'])
                    await self.s.errors.record('content_'+row['kind'],exc,row['chat_id'])
                current = await self.settings(*key)
                wait = Interval(current['interval_min'],current['interval_max']).next_seconds()
                wait = max(wait, source_delay41(self, *key))
                if success:
                    self.failures.pop(key, None)
                else:
                    self.failures[key] = min(6, self.failures[key] + 1)
                    wait = max(wait, min(1800, 60 * 2 ** (self.failures[key]-1)))
                    if 'missing_chat' in locals() and missing_chat:
                        # Persist next_at across bot restarts; no DB schema changes.
                        wait = max(wait, 24 * 3600)
                # Failed providers back off exponentially rather than retrying every few seconds.
                await self.s.db.execute('UPDATE content_settings SET next_at=? WHERE chat_id=? AND kind=? AND next_at=?', (time.time()+wait,*key,row['next_at']))
        finally:
            self.jobs.pop(key,None)

    async def tick(self):
        # Preserve older databases where /news was enabled before this scheduler existed.
        for group in await self.s.db.query('SELECT chat_id FROM groups WHERE active=1 AND news_enabled=1'):
            await self.settings(group['chat_id'],'news')
        rows = await self.s.db.query('SELECT c.* FROM content_settings c JOIN groups g ON g.chat_id=c.chat_id WHERE g.active=1 AND c.enabled=1 AND c.next_at<=? ORDER BY c.next_at LIMIT 40', (time.time(),))
        for row in rows:
            if time.monotonic() < self._unreachable_until.get(row['chat_id'], 0):
                continue
            if len(self.jobs) >= 8: break
            if row['kind'] == 'news' and any(k[1] == 'news' for k in self.jobs): continue
            key = (row['chat_id'],row['kind'])
            if key not in self.jobs:
                self.jobs[key] = asyncio.create_task(self.perform(row), name=f'content:{key[0]}:{key[1]}')

    async def run(self):
        try:
            while True:
                try: await self.tick()
                except asyncio.CancelledError: raise
                except Exception as exc: await self.s.errors.record('content_worker',exc)
                await asyncio.sleep(5)  # schedules are minutes apart; 1 s polling only burned CPU
        finally:
            jobs = list(self.jobs.values())
            for job in jobs: job.cancel()
            await asyncio.gather(*jobs,return_exceptions=True)
