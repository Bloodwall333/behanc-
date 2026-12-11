"""Offline regression tests for online content, recovery and MP4 lifecycle."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import format_datetime
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock
import httpx
import pytest
from telegram import Update
from telegram.ext import Application
from bot.automation import Automation
from bot.config import Config
from bot.content_config import Interval, parse_interval
from bot.database import Database
from bot.games import Games
from bot.handlers import Handlers
from bot.moderation import Moderation
from bot.news import Article, News, parse_feed
from bot.online_content import OnlineContent, OnlineQuiz, TextPost
from bot.publications import Publications
from bot.service import Service
from bot.translation import Translator, chunks
from bot.video import Candidate, Clip, Videos
from bot.web import Web, SourceUnavailable
from test_functional import TelegramTransport, BOT, CHAT, USER, NON_ADMIN, command

@pytest.fixture
async def service(tmp_path):
    cfg = Config(token='12345:'+('x'*30), data_dir=tmp_path,log_dir=tmp_path/'logs')
    db = Database(tmp_path/'bot.db')
    await db.open()
    await db.ensure_group(CHAT['id'],CHAT['title'],USER['id'])
    bot = SimpleNamespace(id=999,send_message=AsyncMock(),send_video=AsyncMock(),send_poll=AsyncMock(),delete_message=AsyncMock())
    s = Service(cfg,db,bot)
    s.publications = Publications(s)
    s.require_admin = AsyncMock()
    yield s
    await db.close()

def test_fixed_and_random_intervals():
    assert parse_interval('30s') == Interval(30,30)
    interval = parse_interval('5m-10m')
    assert interval.label() == '5m-10m'
    assert all(300 <= interval.next_seconds() <= 600 for _ in range(100))
    for invalid in ('0s','9s','1m-10s','5m-10m-20m','48h'):
        with pytest.raises(ValueError): parse_interval(invalid)

@pytest.mark.asyncio
async def test_settings_and_media_queue_survive_restart(service):
    s = service
    cid = CHAT['id']
    await s.db.configure(cid,{'enabled':True})
    await s.db.enqueue(cid,11,'photo',time.time(),time.time()+420)
    engine = Automation(s,None)
    row = await engine.configure(123,cid,'quiz',interval=Interval(20,40),enabled=True,difficulty='hard',thread_id=77)
    assert row['options']['difficulty'] == 'hard'
    await s.db.close()
    await s.db.open()
    row = await engine.settings(cid,'quiz')
    assert row['enabled'] and row['interval_min'] == 20 and row['interval_max'] == 40 and row['thread_id'] == 77
    assert await s.db.query('SELECT * FROM pending WHERE message_id=11',one=True)
    assert await s.db.query('PRAGMA user_version',one=True) == {'user_version':6}

@pytest.mark.asyncio
async def test_replacement_removes_video_and_text_without_a_group_report(service):
    s, cid = service, CHAT['id']
    await s.publications.commit(cid,'news',[20,21],'old',pin_id=21)
    await s.publications.commit(cid,'philosophy',[22],'quote')
    await s.publications.commit(cid,'news',[30,31],'new',pin_id=31)
    pending = await s.db.due()
    assert {r['message_id'] for r in pending} == {20,21}
    await Moderation(s).tick()
    assert [x.args[1] for x in s.bot.delete_message.call_args_list] == [20,21]
    assert s.bot.send_message.call_count == 0
    assert not await s.db.query('SELECT * FROM audit')
    assert json.loads((await s.db.query("SELECT * FROM publication_state WHERE kind='news'",one=True))['message_ids']) == [30,31]
    assert json.loads((await s.db.query("SELECT * FROM publication_state WHERE kind='philosophy'",one=True))['message_ids']) == [22]

@pytest.mark.asyncio
async def test_news_requires_mp4_keeps_previous_on_partial_failure(service,tmp_path):
    s, cid = service, CHAT['id']
    await s.db.configure(cid,{'news_enabled':True})
    await s.publications.commit(cid,'news',[10,11],'previous',pin_id=11)
    calls=[]
    class Translate:
        async def to_pt(self,text,source):
            calls.append((text,source))
            return 'Título traduzido em português' if 'title' in text else 'Resumo traduzido em português.'
    s.translator=Translate()
    temporary=tmp_path/'video.mp4'
    class Video:
        @asynccontextmanager
        async def prepare(self,article):
            temporary.write_bytes(b'mp4 fixture')
            try: yield Clip(temporary,'https://example.org/clip','Fonte',True,12)
            finally: temporary.unlink(missing_ok=True)
    s.videos=Video()
    s.bot.send_video.return_value=SimpleNamespace(message_id=20)
    s.bot.send_message.side_effect=RuntimeError('simulated message failure')
    news=News(s)
    article=Article('source title','https://example.org/article','Fonte',time.time(),'source summary','en')
    with pytest.raises(RuntimeError): await news.publish(cid,article)
    assert not temporary.exists()
    old=await s.db.query("SELECT * FROM publication_state WHERE kind='news'",one=True)
    assert json.loads(old['message_ids']) == [10,11]
    assert {r['message_id'] for r in await s.db.due()} == {20}
    s.bot.send_message.side_effect=None
    s.bot.send_message.return_value=SimpleNamespace(message_id=31)
    s.bot.send_video.return_value=SimpleNamespace(message_id=30)
    assert await news.publish(cid,article)
    assert not temporary.exists()
    kwargs=s.bot.send_message.call_args.kwargs
    assert kwargs['link_preview_options'].is_disabled is False
    assert kwargs['link_preview_options'].url == article.link
    assert article.link in s.bot.send_message.call_args.args[1]
    assert 'Título traduzido' in s.bot.send_video.call_args.kwargs['caption']
    assert 'ilustrativo' in s.bot.send_video.call_args.kwargs['caption']
    assert calls and all(source=='en' for _,source in calls)
    assert {r['message_id'] for r in await s.db.due()} == {10,11,20}

@pytest.mark.asyncio
async def test_news_never_sends_without_valid_video(service):
    s=service
    await s.db.configure(CHAT['id'],{'news_enabled':True})
    s.translator=SimpleNamespace(to_pt=AsyncMock(return_value='Texto traduzido'))
    class NoVideo:
        @asynccontextmanager
        async def prepare(self,article):
            raise SourceUnavailable('No valid video')
            yield
    s.videos=NoVideo()
    with pytest.raises(SourceUnavailable):
        await News(s).publish(CHAT['id'],Article('fixture','https://example.org/item','Fonte',time.time(),language='pt'))
    s.bot.send_message.assert_not_called()
    s.bot.send_video.assert_not_called()

@pytest.mark.asyncio
async def test_translation_cache_chunk_limits_and_no_english_fallback(service):
    s=service
    seen=[]
    async def response(request):
        text=request.url.params['q']
        seen.append(text)
        return httpx.Response(200,json={'responseStatus':200,'responseData':{'translatedText':'Trecho em português '+str(len(seen))}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        web=Web(client,resolve_hosts=False)
        translator=Translator(s,web)
        text=('informação ' * 110).strip()
        assert all(len(c.encode()) <= 450 for c in chunks(text))
        first=await translator.to_pt(text,'en')
        assert 'português' in first
        count=len(seen)
        assert await translator.to_pt(text,'en') == first
        assert len(seen) == count
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'responseStatus':429,'quotaFinished':True}))) as client:
        with pytest.raises(SourceUnavailable): await Translator(s,Web(client,resolve_hosts=False)).to_pt(' '.join(['source']*7),'en')

@pytest.mark.asyncio
async def test_quiz_uses_online_questions_and_keeps_correct_answer_after_shuffle(service):
    s=service
    seed=secrets.token_hex(8)
    raw_question=' '.join(['source',seed]*8)
    correct='correct '+seed
    fake=SimpleNamespace(json=AsyncMock(return_value={'response_code':0,'results':[{'question':raw_question,'correct_answer':correct,'incorrect_answers':['a '+seed,'b '+seed,'c '+seed],'difficulty':'hard','category':'fixture category'}]}))
    class Translate:
        async def to_pt(self,text,source,allow_unchanged=False):
            return 'pt '+text
    s.translator=Translate()
    content=OnlineContent(s,fake)
    item=await content.quiz(CHAT['id'],'hard')
    assert fake.json.call_args.kwargs['params']['difficulty'] == 'hard'
    assert item.options[item.correct] == 'pt '+correct
    assert item.question == 'pt '+raw_question
    assert len(item.options)==4 and len(set(item.options))==4
    await s.publications.commit(CHAT['id'],'quiz',[1],item.key)
    content.quiz_pool['hard'].append({'question':raw_question})
    with pytest.raises(SourceUnavailable): await content.quiz(CHAT['id'],'hard')

@pytest.mark.asyncio
async def test_stop_during_fetch_prevents_delivery(service):
    s=service
    arrived,release=asyncio.Event(),asyncio.Event()
    class Content:
        async def philosophy(self,cid):
            arrived.set()
            await release.wait()
            return TextPost('Autor','Trecho com referência.','https://example.org/a','key')
    engine=Automation(s,Content())
    await engine.configure(123,CHAT['id'],'philosophy',interval=Interval(10,10),enabled=True)
    task=asyncio.create_task(engine.publish(CHAT['id'],'philosophy',scheduled=True))
    await arrived.wait()
    await engine.configure(123,CHAT['id'],'philosophy',enabled=False)
    release.set()
    assert await task is False
    s.bot.send_message.assert_not_called()

@pytest.mark.asyncio
async def test_web_blocks_redirect_to_private_address_and_oversized_download(tmp_path):
    def response(request):
        if request.url.path=='/redirect': return httpx.Response(302,headers={'location':'https://127.0.0.1/secret'})
        return httpx.Response(200,content=b'x'*100,headers={'content-length':'100'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        web=Web(client,resolve_hosts=False)
        with pytest.raises(SourceUnavailable): await web.bytes('https://example.org/redirect')
        path=tmp_path/'download'
        with pytest.raises(SourceUnavailable): await web.download('https://example.org/large',path,50)
        assert not path.exists()

@pytest.mark.asyncio
async def test_real_mp4_conversion_cleanup_on_success_error_and_cancellation(service,tmp_path):
    if not shutil.which('ffmpeg'): pytest.skip('ffmpeg is absent')
    source=tmp_path/'source.webm'
    proc=await asyncio.create_subprocess_exec('ffmpeg','-nostdin','-y','-loglevel','error','-f','lavfi','-i','testsrc=size=160x120:rate=8','-t','1','-c:v','libvpx',str(source))
    assert await proc.wait()==0
    class WebFixture:
        async def download(self,url,path,limit):
            shutil.copyfile(source,path)
    video=Videos(service,WebFixture())
    video.open()
    video.page_candidates=AsyncMock(return_value=[Candidate('https://example.org/source.webm','https://example.org/a','fixture')])
    article=Article('fixture','https://example.org/a','Fonte',time.time(),language='pt')
    async with video.prepare(article) as clip:
        assert clip.path.exists() and clip.path.suffix=='.mp4'
        data=clip.path.read_bytes()
        assert b'ftyp' in data[:32]
        assert len(list(video.directory.glob('mg-*'))) == 1
    assert not list(video.directory.iterdir())
    with pytest.raises(RuntimeError):
        async with video.prepare(article): raise RuntimeError('upload failed')
    assert not list(video.directory.iterdir())
    with pytest.raises(asyncio.CancelledError):
        async with video.prepare(article): raise asyncio.CancelledError()
    assert not list(video.directory.iterdir())

def test_rss_language_and_video_enclosures():
    stamp=format_datetime(datetime.now(timezone.utc))
    raw=f'<rss><channel><language>pt-BR</language><item><title>Teste</title><link>https://example.org/a</link><pubDate>{stamp}</pubDate><enclosure type="video/mp4" url="https://example.org/clip.mp4" /></item></channel></rss>'
    result=parse_feed(raw.encode(),'Fonte')
    assert result[0].language=='pt' and result[0].video_urls==('https://example.org/clip.mp4',)

@pytest.mark.asyncio
async def test_commands_permissions_schedule_and_portuguese_membership_log(tmp_path,caplog):
    transport=TelegramTransport()
    cfg=Config(token='12345:'+('x'*30),data_dir=tmp_path)
    db=Database(tmp_path/'commands.db')
    await db.open()
    app=Application.builder().token(cfg.token).request(transport).get_updates_request(TelegramTransport()).build()
    s=Service(cfg,db,app.bot)
    s.games=Games(s)
    s.publications=Publications(s)
    s.automation=Automation(s,None)
    handlers=Handlers(s)
    handlers.install(app,Moderation(s))
    try:
        async with app:
            for n,text in enumerate(('/news 30s','/quiz 5m-10m hard','/philosophy 10s','/shitpost 15m','/facts 20m','/debate 30m'),1):
                await app.process_update(Update.de_json(command(text,n),app.bot))
            settings=await s.automation.settings(CHAT['id'],'quiz')
            assert settings['enabled'] and settings['interval_min']==300 and settings['interval_max']==600 and settings['options']['difficulty']=='hard'
            assert (await db.group(CHAT['id']))['news_enabled']
            assert (await s.automation.settings(CHAT['id'],'philosophy'))['interval_min']==10
            await app.process_update(Update.de_json(command('/philosophy off',20,user=NON_ADMIN),app.bot))
            assert (await s.automation.settings(CHAT['id'],'philosophy'))['enabled']
            old={'status':'left','user':BOT}
            new={'status':'member','user':BOT}
            update=Update.de_json({'update_id':21,'my_chat_member':{'chat':CHAT,'from':USER,'date':int(time.time()),'old_chat_member':old,'new_chat_member':new}},app.bot)
            with caplog.at_level('INFO'): await handlers.membership(update,None)
            assert 'adicionou o bot ao grupo Test Group' in caplog.text
            s.gate.entries.clear()
            await app.process_update(Update.de_json(command('/automation off',22),app.bot))
            assert all(not r['enabled'] for r in await db.query('SELECT * FROM content_settings'))
    finally: await db.close()

@pytest.mark.asyncio
async def test_antidelete_is_per_group_cancels_queue_and_is_reversible(service):
    s,cid=service,CHAT['id']
    other=cid-1
    await s.db.ensure_group(other,'Other group')
    await s.db.configure(cid,{'enabled':True,'delay_seconds':10})
    await s.db.configure(other,{'enabled':True,'delay_seconds':10})
    mod=Moderation(s)
    def media(chat,mid,uid):
        msg=SimpleNamespace(from_user=SimpleNamespace(id=uid),photo=True,message_id=mid,
            date=datetime.fromtimestamp(time.time()-20,timezone.utc),message_thread_id=None)
        return SimpleNamespace(effective_message=msg,effective_chat=SimpleNamespace(id=chat,type='supergroup'))
    await mod.collect(media(cid,80,456),None)
    await mod.collect(media(cid,81,123),None)
    await mod.collect(media(other,82,456),None)
    async with s.locks[cid]:
        canceled=await s.db.set_exemption(cid,456,True,123)
    assert canceled==1 and await s.db.is_exempt(cid,456)
    assert not await s.db.is_exempt(other,456)
    await mod.collect(media(cid,83,456),None)
    await mod.tick()
    assert {c.args[1] for c in s.bot.delete_message.call_args_list}=={81,82}
    await s.db.close()
    await s.db.open()
    assert await s.db.is_exempt(cid,456)
    await s.db.set_exemption(cid,456,False,123)
    assert not await s.db.is_exempt(cid,456)
    await mod.collect(media(cid,84,456),None)
    await mod.tick()
    assert 84 in {c.args[1] for c in s.bot.delete_message.call_args_list}
    # Revocation never reconstructs deletion jobs canceled while protection was active.
    assert 80 not in {c.args[1] for c in s.bot.delete_message.call_args_list}

@pytest.mark.asyncio
async def test_antidelete_rechecks_at_deletion_time(service):
    s,cid=service,CHAT['id']
    await s.db.configure(cid,{'enabled':True})
    await s.db.set_exemption(cid,456,True,123)
    await s.db.enqueue(cid,70,'photo',time.time()-500,time.time()-1,sender_user_id=456)
    await Moderation(s).tick()
    s.bot.delete_message.assert_not_called()
    assert not await s.db.query('SELECT * FROM pending WHERE message_id=70')

@pytest.mark.asyncio
async def test_legacy_database_migrates_without_losing_settings_or_news(tmp_path):
    path=tmp_path/'legacy.db'
    schema=(Path(__file__).parent/'fixtures/schema_v2.sql').read_text()
    with sqlite3.connect(path) as conn:
        conn.executescript(schema)
        conn.execute('INSERT INTO groups(chat_id,title,enabled,media,updated_at,news_enabled) VALUES(?,?,?,?,?,?)', (CHAT['id'],'Legacy',1,json.dumps(['photo','video']),time.time(),1))
        conn.execute('INSERT INTO pending(chat_id,message_id,media_type,created_at,due_at) VALUES(?,?,?,?,?)', (CHAT['id'],40,'photo',time.time(),time.time()+420))
        conn.execute('INSERT INTO news_state(chat_id,message_id,article_key,sent_at) VALUES(?,?,?,?)', (CHAT['id'],41,'legacy article',time.time()))
    db=Database(path)
    await db.open()
    try:
        group=await db.group(CHAT['id'])
        assert group['enabled'] and group['news_enabled'] and group['media']==['photo','video']
        pending=await db.query('SELECT * FROM pending WHERE message_id=40',one=True)
        assert pending and pending['sender_user_id'] is None
        assert (await db.query('SELECT * FROM news_state',one=True))['message_id']==41
        await db.set_exemption(CHAT['id'],456,True,123)
        await db.enqueue(CHAT['id'],42,'video',time.time(),time.time()+420,sender_user_id=456)
        assert (await db.query('SELECT * FROM pending WHERE message_id=42',one=True))['sender_user_id']==456
    finally: await db.close()

@pytest.mark.asyncio
async def test_native_quiz_uses_real_ptb_payload_and_antidelete_command(tmp_path):
    class Transport(TelegramTransport):
        async def do_request(self,url,method,request_data=None,**kwargs):
            api=url.rsplit('/',1)[-1]
            params=request_data.parameters if request_data else {}
            if api=='sendPoll':
                self.calls.append((api,params))
                self.mid+=1
                poll={'id':str(self.mid),'question':params['question'],'options':[{'text':o['text'],'voter_count':0} for o in params['options']],
                    'total_voter_count':0,'is_closed':False,'is_anonymous':True,'type':'quiz','allows_multiple_answers':False,'correct_option_ids':params['correct_option_ids']}
                result={'message_id':self.mid,'date':int(time.time()),'chat':CHAT,'from':BOT,'poll':poll}
                return 200,json.dumps({'ok':True,'result':result}).encode()
            return await super().do_request(url,method,request_data,**kwargs)
    transport=Transport()
    cfg=Config(token='12345:'+('x'*30),data_dir=tmp_path)
    db=Database(tmp_path/'protocol.db')
    await db.open()
    app=Application.builder().token(cfg.token).request(transport).get_updates_request(TelegramTransport()).build()
    s=Service(cfg,db,app.bot)
    s.games=Games(s)
    s.publications=Publications(s)
    uid=secrets.token_hex(6)
    # Generated protocol fixture only; production questions come from the online provider.
    sample=OnlineQuiz('Texto de teste '+uid,['Alternativa '+str(i) for i in range(4)],2,'hard','Categoria de teste','fixture-'+uid)
    content=SimpleNamespace(quiz=AsyncMock(return_value=sample))
    s.automation=Automation(s,content)
    handlers=Handlers(s)
    handlers.install(app,Moderation(s))
    try:
        async with app:
            await s.register(123,CHAT['id'])
            await app.process_update(Update.de_json(command('/quiz',1),app.bot))
            payload=next(p for api,p in transport.calls if api=='sendPoll')
            assert payload['correct_option_ids']==[2] and payload['type']=='quiz'
            assert payload['description'].startswith('Categoria de teste')
            await db.enqueue(CHAT['id'],555,'video',time.time(),time.time()+420,sender_user_id=456)
            await app.process_update(Update.de_json(command('/antidelete 456 on',2),app.bot))
            assert await db.is_exempt(CHAT['id'],456)
            assert not await db.query('SELECT * FROM pending WHERE message_id=555')
            await app.process_update(Update.de_json(command('/antidelete 456 off',3,user=NON_ADMIN),app.bot))
            assert await db.is_exempt(CHAT['id'],456)
            await app.process_update(Update.de_json(command('/antidelete 456 off',4),app.bot))
            assert not await db.is_exempt(CHAT['id'],456)
    finally: await db.close()

@pytest.mark.asyncio
async def test_failed_schedule_backs_off_and_disabled_modules_do_not_send(service):
    s,cid=service,CHAT['id']
    content=SimpleNamespace(philosophy=AsyncMock(side_effect=SourceUnavailable('provider down')))
    engine=Automation(s,content)
    await engine.configure(123,cid,'philosophy',interval=Interval(10,10),enabled=True)
    await s.db.execute("UPDATE content_settings SET next_at=? WHERE chat_id=? AND kind='philosophy'", (time.time()-1,cid))
    row=await s.db.query("SELECT * FROM content_settings WHERE kind='philosophy'",one=True)
    await engine.perform(row)
    state=await engine.settings(cid,'philosophy')
    assert state['next_at'] >= time.time()+58
    s.bot.send_message.assert_not_called()
    await engine.configure(123,cid,'philosophy',enabled=False)
    assert await engine.publish(cid,'philosophy',scheduled=True) is False

@pytest.mark.asyncio
async def test_real_ptb_news_payload_tracks_two_messages_and_links(tmp_path):
    class Transport(TelegramTransport):
        async def do_request(self,url,method,request_data=None,**kwargs):
            if url.endswith('/sendVideo'):
                params=request_data.parameters
                self.calls.append(('sendVideo',params))
                self.mid+=1
                result={'message_id':self.mid,'date':int(time.time()),'chat':CHAT,'from':BOT,
                    'video':{'file_id':'video_fixture','file_unique_id':'unique_video','width':100,'height':100,'duration':1},'caption':params.get('caption','')}
                return 200,json.dumps({'ok':True,'result':result}).encode()
            return await super().do_request(url,method,request_data,**kwargs)
    transport=Transport()
    cfg=Config(token='12345:'+('x'*30),data_dir=tmp_path)
    db=Database(tmp_path/'news_protocol.db');await db.open()
    app=Application.builder().token(cfg.token).request(transport).get_updates_request(TelegramTransport()).build()
    s=Service(cfg,db,app.bot)
    s.publications=Publications(s)
    s.translator=SimpleNamespace(to_pt=AsyncMock(return_value='Conteúdo em português'))
    temporary=tmp_path/'input.mp4'
    class Video:
        @asynccontextmanager
        async def prepare(self,article):
            temporary.write_bytes(b'protocol fixture')
            try: yield Clip(temporary,'https://example.org/video','Fonte de teste',True,12)
            finally: temporary.unlink(missing_ok=True)
    s.videos=Video()
    try:
        async with app:
            await db.ensure_group(CHAT['id'],'Group')
            await db.configure(CHAT['id'],{'news_enabled':True})
            assert await News(s).publish(CHAT['id'],Article('source fixture','https://example.org/article','Publisher',time.time(),language='en'))
            video=next(p for api,p in transport.calls if api=='sendVideo')
            message=next(p for api,p in transport.calls if api=='sendMessage')
            assert video['supports_streaming'] and 'ilustrativo' in video['caption']
            assert message['link_preview_options']['is_disabled'] is False
            assert message['link_preview_options']['url']=='https://example.org/article'
            ids=json.loads((await db.query("SELECT * FROM publication_state WHERE kind='news'",one=True))['message_ids'])
            assert len(ids)==2 and not message.get('reply_parameters')
            assert not temporary.exists()
    finally: await db.close()

@pytest.mark.asyncio
async def test_news_panel_toggle_keeps_following_controls_usable(tmp_path):
    transport=TelegramTransport()
    cfg=Config(token='12345:'+('x'*30),data_dir=tmp_path)
    db=Database(tmp_path/'panel.db');await db.open()
    app=Application.builder().token(cfg.token).request(transport).get_updates_request(TelegramTransport()).build()
    s=Service(cfg,db,app.bot);s.automation=Automation(s,None)
    handlers=Handlers(s);handlers.install(app,Moderation(s))
    def callback(data,n):
        return Update.de_json({'update_id':n,'callback_query':{'id':str(n),'from':USER,'chat_instance':'fixture', 'data':data,
            'message':{'message_id':99,'date':int(time.time()),'chat':{'id':123,'type':'private','first_name':'Tester'},'from':BOT,'text':'Control center'}}},app.bot)
    try:
        async with app:
            group=await s.register(123,CHAT['id'])
            await app.process_update(callback(f"c:{CHAT['id']}:{group['version']}:news_enabled:1",1))
            assert (await db.group(CHAT['id']))['news_enabled']
            edited=[p for api,p in transport.calls if api=='editMessageText'][-1]
            rows=edited['reply_markup']['inline_keyboard']
            second=next(b['callback_data'] for row in rows for b in row if ':enabled:1' in b.get('callback_data',''))
            await app.process_update(callback(second,2))
            assert (await db.group(CHAT['id']))['enabled']
    finally:await db.close()
