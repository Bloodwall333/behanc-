"""Service entry point for Termux, Linux and Docker."""
import argparse
import asyncio
from contextlib import contextmanager
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import sys
import time
import resource
from .portable_env import load_runtime_env
if __name__ == "__main__":
    load_runtime_env()
os.environ.setdefault("PTB_TIMEDELTA", "1")
from telegram.error import Conflict, TimedOut, NetworkError
from telegram.ext import Application
from .responsive_v62852.rate import ResponsiveLimiter  # BEHANC_RESPONSIVE_62852
from .perf_guard_v62720 import bounded_env
from .config import Config, ROOT
from .database import Database
from .errors import RedactFilter, redact
from .service import Service
from .moderation import Moderation
from .games import Games
from .quiz_cognitive import WrittenQuiz
from .news import News
from .handlers import Handlers
from .web import Web
from .translation import Translator
from .video import Videos
from .publications import Publications
from .online_content import OnlineContent, check_sources
from .automation import Automation
from .briefs import Briefs, read_brief_feeds
from .voice import VoiceController
from .music import Music
from .link_media import LinkMedia
from .screen import Screen
from .xp.controller import XPController  # MEDIAGUARD_XP_6110
from .call_ownership import CallOwnership
from .party import Party
from .temp_cleanup import clean_orphaned_media
from .mini_bet.commands import MiniBetCommands as ArenaCommands
from .loop_metrics import metrics as _metrics
from .task_supervisor import TaskSupervisor

def _mg_drop_pending():
    """Preserve queued updates by default; explicit .env opt-out is retained."""
    return os.environ.get('MEDIAGUARD_DROP_PENDING_UPDATES', '0').strip().lower() not in ('0', 'no', 'false', 'off')


def setup_logging(cfg):
    """Full detail goes to logs/bot.log; the terminal gets a short scrolling log (bot/console.py)."""
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(cfg.log_dir / "bot.log", maxBytes=2_000_000, backupCount=4, encoding="utf-8")
    from .errors import RedactingFormatter
    file_handler.setFormatter(RedactingFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[file_handler], force=True)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    from . import console
    screen = console.install(log_dir=cfg.log_dir)
    from .logq import off_loop
    off_loop()  # file + console handlers move to a listener thread
    return screen


@contextmanager
def process_lock(path):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another process is using this data folder") from exc
        yield

async def initialize_telegram_with_retry(app, attempts=3):
    """Retry transient Bot API startup errors without restarting the voice engine.

    Does not retry authentication errors, conflicting polling or programmer bugs.
    Each attempt operates on the same Application and initialized HTTPX pool.
    """
    for attempt in range(1, attempts + 1):
        try:
            await app.initialize()
            logging.info('Telegram API initialization succeeded (attempt %s)', attempt)
            return
        except (TimedOut, NetworkError) as exc:
            logging.warning('Telegram API initialization failed (attempt %s/%s): %s',
                            attempt, attempts, type(exc).__name__)
            if attempt >= attempts:
                raise
            await asyncio.sleep(min(8, 2 ** (attempt - 1)))


from .silent_core import install as _silent_core_install
_STOPPED_BY = []  # signals that asked the bot to stop; Ctrl+C exits 130 so the launcher stays down


async def run(cfg):
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(
        max_workers=bounded_env('MG_THREAD_WORKERS', 10, 2, 16),
        thread_name_prefix='behanc-worker'))
    db = Database(cfg.data_dir / "bot.db")
    # Emoji/CJK/symbol names render on every card instead of □ boxes.
    from .glyphs import install as _install_glyphs
    _install_glyphs()
    # Same transport limits as before, plus the getChatMember cache (fastbot.py).
    from .fastbot import build_bot, install_invalidation
    from .answers import AnsweringApplication, install as _install_answers
    app = (Application.builder().application_class(AnsweringApplication).bot(build_bot(cfg.token, ResponsiveLimiter()))
           .concurrent_updates(bounded_env('MG_CONCURRENT_UPDATES', 24, 4, 48))
           .build())
    install_invalidation(app)
    from .fastbot import install_file_cache
    install_file_cache()
    from .console import get as _console_get, install_command_feed
    install_command_feed(app)
    service = Service(cfg, db, app.bot)
    # MG_MULTIGROUP_I18N_v62761 | admin-only DM enrollment, independent language by group
    from .multigroup_v62762 import install as install_multigroup_v62762
    # Installation below is deferred until service.voice exists.
    service.games = Games(service)
    service.written_quiz = WrittenQuiz(service)
    service.arena = ArenaCommands(service)
    service.runtime_health = _metrics  # the one loop/handler/connector sampler (bot/loop_metrics.py)
    service.task_supervisor = TaskSupervisor()
    service.web = Web()
    from .wikimedia_guard_v6273 import install as _install_wikimedia_guard_6273  # MG6273_WIKIMEDIA_GUARD
    _install_wikimedia_guard_6273(service)
    service.translator = Translator(service, service.web)
    service.videos = Videos(service, service.web)
    service.publications = Publications(service)
    service.automation = Automation(service, OnlineContent(service,service.web))
    service.briefs = Briefs(service, service.web)
    service.call_owner = CallOwnership()
    service.party = Party(service)
    service.voice = VoiceController(service)
    install_multigroup_v62762(app, service)  # MG_MULTIGROUP_I18N_v62761
    service.music = Music(service)
    service.links = LinkMedia(service)
    service.screen_links = LinkMedia(service, mode='screen')
    service.screen = Screen(service)
    _silent_core_install(app, service)
    from .behanc_ney import install as _behanc_ney_install
    _behanc_ney_install(app, service)
    # MG97_SCREEN_TELEGRAM_TRACK_VERIFICATION
    from .screen97_parent import install as _mg97_install_parent
    from .voice_process import VoiceProcessDriver as _mg97_driver
    _mg97_install_parent(_mg97_driver, Screen)
    # MG98_QUIZ_SCREEN_62798 | reconnect/replay with stable track state
    try:
        from .mg98_screen import install as _mg98_screen
        _mg98_screen(Screen)
    except Exception:
        logging.exception('MG98 /screen enhancement disabled safely')
    moderation = Moderation(service)
    # MG_SELF_MEDIA_DELETE_62713
    from .own_media_retention_v62713 import install as install_self_media_retention
    install_self_media_retention(service)
    handlers = Handlers(service)
    service.xp = XPController(service)
    service.written_quiz.install(app)
    handlers.install(app, moderation)
    # BEHANC_AUTO_TRANSCRIBE_62859
    from .auto_transcribe_v62859 import install_auto_transcribe as _install_at59
    _install_at59(app)
    # BEHANC_FIG_62837
    from .fig_v62837 import install as install_fig_v62837
    install_fig_v62837(app, service, handlers)
    # MG20_CHESS_MUSIC_62820: explicit music session confirmation
    from .music_presence_v62820 import install as install_music_presence_v62820
    service.music_presence = install_music_presence_v62820(app, service)
    # MG_BE28_CORE_COGNITIVE_62800 | no second Telegram client
    from .be28_runtime import install as _be28_install
    service.be28 = _be28_install(app, service)
    # MG_BE28_COGNITIVE_LOG_FIX_62801 | owner-only group diagnostic log
    from .mg101_log_export import install as _mg101_install_log
    service.mg101_log = _mg101_install_log(app, service)
    # MG_BEHANC_CHESS_MINI_v62767 | PvP/Engine, only Bot API, no MTProto changes.
    try:
        import chess as _mini_chess_dep
        import aiohttp as _mini_aiohttp_dep
        import aiosqlite as _mini_aiosqlite_dep
    except ImportError:
        logging.error("BEHANC Chess Mini App disabled: install python packages chess and aiohttp")
    else:
        from .chess_web_v62767 import install as _install_chess_mini
        _install_chess_mini(app, service)
    from .music_latency_v62729 import install as _install_music_latency_v62729
    _install_music_latency_v62729()  # MG_MUSIC_STABILITY_62729
    # MG28_MUSIC_FASTPATH_62828: install after bounded legacy metadata wrappers.
    from .music_fastpath_v62828 import install as _install_music_fastpath_v62828
    _install_music_fastpath_v62828()
    # MG29_MUSIC_GROUP_FAST_62829: group Yes/No queue confirmation.
    from .music_group_yesorno_v62829 import install_parent as _install_music_group29
    _install_music_group29(service,app)
    from .moderation_ext_v625 import install as install_mod_v625
    install_mod_v625(app, service)
    from .ultraviolet.runtime import configure as _configure_ultraviolet_v6262
    _configure_ultraviolet_v6262(service, app)
    service.xp.install(app)
    from .insights_v77 import install as _install_insights  # /stats /streak /recap /status
    _install_insights(app, service)
    from .extras_v79 import install as _install_extras  # /achievements /topmusic /onthisday
    _install_extras(app, service)
    from .motion_v78 import install as _install_motion  # /rewind /compare /hours
    _install_motion(app, service)
    # MG_CLEAN_QUIZ_OCR_PANEL_62714
    from .clean_suite_v62714.runtime import install as install_clean62714
    install_clean62714(app, service, handlers)
    # MG_QUIZ_ENGINE_62757
    from .quiz_expansion_v62757 import install as install_quiz_v62757
    install_quiz_v62757(app, service)
    # MG_REPAIR_SCREEN_OCR_PANEL_62715
    from .repair_v62715.runtime import install as install_repair62715
    install_repair62715(app, service, handlers)
    # MG_TRS_INLINE_6277: only user-invoked translation, no /commands overwritten
    from .trs_v6277.runtime import install as install_trs_v6277
    install_trs_v6277(app, service)
    from .trs_ocr_fast_v62762 import install as install_trs_ocr_v62762
    install_trs_ocr_v62762(service)  # MG_TRS_OCR_v62762
    # MG_D_TOP_6272
    from .d_top_v6272 import install as install_d_top_6272
    install_d_top_6272(app, service)
    # MEDIAGUARD_ACTIVITY_6265
    from .activity_v6265.runtime import install_activity_v6265
    install_activity_v6265(app, service)
    # MG_CALL_QUIZ_CARDS_62754
    from .call_quiz_cards_v62754 import install as install_call_quiz_cards_v62754
    install_call_quiz_cards_v62754(app, service)
    # MG_RECOVERY_6269
    from .recovery_v6269 import install as install_recovery_v6269
    install_recovery_v6269(service)
    # MG_BEHANC_MEDIA_DIAGNOSTICS_62772_MAIN
    from .media_core_v62772 import install as _mg72_install
    _mg72_install(service, app)
    # MEDIAGUARD_GC_6260_REGISTER
    from .gc.controller import GCController
    service.gc = GCController(service)
    service.gc.install(app)
    # MG_BEHANC_WELCOME_CDN_RECOVERY_V62796
    from .mg_welcome_api_v62796 import install as _install_welcome96
    _install_welcome96(app, service)
    # MG_MSG_DAILY_v62768 | daily observed GC messages | no new polling
    from .msg_daily_v62768 import install as _mg_msg_install
    _mg_msg_install(app, service)
    from .ship_command_v6140 import ShipCommand
    service.ship = ShipCommand(service)
    service.ship.install(app)
    from .profile_brand_v616 import install as install_profile_brand_v616
    install_profile_brand_v616(app, service)
    service.arena.install(app)
    # MG24_PHILOSOPHY_DIRECT_SOURCES: independent owner-only cover and portrait controls.
    from .philosophy_controls_v62821 import install as _install_philosophy_sources
    service.philosophy_controls = _install_philosophy_sources(app, service)
    # MG_REPAIR_V6264
    from .repair_v6264 import install as install_repair_v6264
    install_repair_v6264(service)
    from .content_delivery_v622 import install as install_content_v622
    install_content_v622(app, service, handlers)
    # MG99_CALL_STABILITY_PIN_62799 | safe native cleanup + per-session pinned status
    from .voice_process import VoiceProcessDriver as _mg99_driver
    from .mg99_call_guard import install as _mg99_guard
    from .mg99_session_pin import SessionPins as _mg99_pins
    _mg99_guard(_mg99_driver, Screen)
    service.mg99_pin = _mg99_pins(service)
    # MG98_QUIZ_SCREEN_62798 | reviewed catalog, balanced choices, black iOS render
    try:
        from .mg98_quiz import install as _mg98_quiz
        _mg98_quiz(service, app)
    except Exception:
        logging.exception('MG98 quiz enhancement disabled safely')
    service.research = None  # OSINT removed
    # MG_FINAL_CORE_62775: cross-module menus + online social activities
    from .final_core_v62775 import install as install_final75
    service.final_core = install_final75(app, service)
    from .sentinel_v62851 import install as install_sentinel51  # BEHANC_SENTINEL_62851
    sentinel51 = install_sentinel51(app, service)
    from .responsive_v62852 import install as install_responsive52  # BEHANC_RESPONSIVE_62852
    responsive52 = install_responsive52(app, service)
    from .ops_v62853 import install as install_ops53  # BEHANC_MASTER_STABILITY_62853
    ops53 = install_ops53(app, service)
    async def on_error(update, context):
        chat = getattr(update, "effective_chat", None)
        await service.errors.record("telegram_update", context.error, chat.id if chat else None)
    # MG_GROUP_ISOLATION_62836
    from .group_isolation_v62836 import install as install_group_isolation_v62836
    install_group_isolation_v62836(app, service)
    app.add_error_handler(on_error)
    from .silent_core.command_intent import install as _behanc_command_intent_install
    _behanc_command_intent_install(app, service)
    # BEHANC_UNIFIED_62862
    from .behanc_v62862.runtime import install as _install_behanc62
    _behanc62 = _install_behanc62(app, service)
    # BEHANC_TTS_62914: use a aplicação e as permissões existentes.
    from .behanc_tts.runtime import install as _behanc_tts_install
    _behanc_tts_install(app, service)
    # BEHANC_GEN_629211 | image editor
    from .behanc_gen.runtime import install as _behanc_gen_install
    _behanc_gen_install(app, service)
    # BEHANC_PROFILE_REPAIR_62922 | profile and admin diagnostics
    from .behanc_profile.runtime import install as _behanc_profile_install
    from .behanc_profile.errors import install as _behanc_erros_install
    _behanc_profile_install(app, service)
    _behanc_erros_install(app, service)
    from .silent_core.command_intent import restore_dots as _restore_dots
    _restore_dots(app)
    _install_answers(app, service)  # a command never ends in silence
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    def stop_by(sig):
        _STOPPED_BY.append(sig)
        stop.set()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_by, sig)
        except NotImplementedError:
            pass
    tasks = []
    news = None
    _closed = set()

    async def close_once(name, closer):
        """Each component is closed exactly once, whichever finally block gets there first."""
        if name in _closed:
            return
        _closed.add(name)
        try:
            await closer()
        except Exception as exc:
            logging.error('Shutdown %s: %s', name, type(exc).__name__)
    await ops53.start()  # BEHANC_MASTER_STABILITY_62853
    logging.info('STARTUP | database')
    # One sampler: 100 ms loop-lag drift, per-handler and per-connector latency, stall stacks.
    tasks.append(asyncio.create_task(_metrics.run(), name="loop_metrics"))
    await db.open()
    # MG_WELCOME96_OWNER_GRANTS
    await service.welcome96.refresh_permissions(force=True)
    await service.xp.open()
    # MEDIAGUARD_GC_6260_OPEN
    await service.gc.open()
    from .integrity_runtime_v62842 import install as install_integrity42  # MG42_INTEGRITY
    integrity42 = install_integrity42(service, app)
    from .be47_operational import install as install_ops47  # BE47_OPS_RUNTIME
    install_ops47(service, app)
    from .runtime_xp_v628424 import install as install_runtime424  # BE424_RUNTIME_XP
    install_runtime424(service,app)
    try:
        # Import and join MTProto in parallel with the main service startup.
        # BEHANC_CORE_RECOVERY75_VOICE_DEFERRED
        await service.arena.open()
        # Boot purge: nothing is in use yet, so every leftover goes.
        from .temp_cleanup import purge as _boot_purge
        recovered = await asyncio.to_thread(_boot_purge, cfg.data_dir, cfg.log_dir)
        logging.info('BOOT PURGE | removed=%s | freed=%.1f MB',
                     recovered['deleted'], recovered['bytes_freed'] / 1048576)
        # MG_BEHANC_BOTAPI_STABILITY_V62782
        from .mg_botapi_stability_v62782 import install as _mg82_install_transport
        _mg82_install_transport(cfg.log_dir)
        logging.info('STARTUP | Telegram Bot API initialization')
        # BEHANC_CONSOLIDATED_1_BOOT: reuse the existing application.
        from .behanc_consolidated.runtime import start as _behanc_start
        await _behanc_start(app, service)
        await initialize_telegram_with_retry(app)
        # MG_PERFORMANCE_CORE_V62763: global, low-overhead telemetry
        from .perf_core_v62763 import PerfCore
        perf_core = PerfCore(cfg.log_dir)
        perf_core.install(app, service)  # service connectors only; records go to loop_metrics
        logging.info('METRICS | timing %d handlers', _metrics.instrument(app))
        from .loop_metrics import install_connectors as _install_connectors
        _install_connectors()
        # MG_BEHANC_PERFORMANCE_ACCELERATION_V62764
        from .perf_acceleration_v62764 import install as install_perf_accel_v62764
        install_perf_accel_v62764(service, perf_core)
        # MG_BEHANC_PERFORMANCE_REFINEMENT_V62765
        from .perf_refinement_v62765 import install as install_perf_refinement_v62765
        install_perf_refinement_v62765(service, perf_core)
        async with app:
            # MG_BE28_CORE_COGNITIVE_62800 | shared nonblocking provider pool
            await service.be28.open()
            logging.info('STARTUP | services')
            news = News(service)
            service.news = news
            service.videos.open()
            await service.web.open()
            # MEDIAGUARD_RESEARCH_580 / optional startup
            if service.research:
                try:
                    await service.research.open()
                except Exception as exc:
                    logging.error("Research extension unavailable: %s", type(exc).__name__)
                    await service.research.close()
            logging.info('STARTUP | news')
            await news.open()
            try:
                await service.final_core.publish_commands()  # MG75 consolidated role scopes
                # MG75: Arena commands are included in the unified scoped menu.
                # MG75: moderation commands are included in the unified scoped menu.
            except Exception as exc:
                await service.errors.record("command_registration", exc)
            async def maintain():
                # MG41_RUNTIME_SHIP: cache cycle 30 min; data retention keeps 1 h cadence.
                from .runtime_maintenance_v62841 import Maintenance, INTERVAL
                worker = Maintenance(service, app)
                next_retention = next_xp_prune = 0.0
                try:
                    while True:
                        try:
                            await worker.cycle()
                            if time.monotonic() >= next_retention:
                                await db.maintenance(cfg.retention_days)
                                next_retention = time.monotonic() + 3600
                            if time.monotonic() >= next_xp_prune:
                                # Daily: xp_events older than 90 days, deleted in small indexed batches.
                                next_xp_prune = time.monotonic() + 86400
                                pruned = await service.xp.db.prune_events(90)
                                if pruned:
                                    logging.info('XP | pruned %d events older than 90 days', pruned)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            await service.errors.record('maintenance', exc)
                        await asyncio.sleep(INTERVAL)
                finally:
                    await worker.close()
            conflicts = {'count': 0, 'reported': 0.0}

            def polling_error(exc):
                from .runtime_maintenance_v62841 import track_task
                if isinstance(exc, Conflict):
                    # Takeover: another process polls with this token. We never
                    # yield; each retry of ours cuts its getUpdates, and a copy
                    # that exits on Conflict (any older Behanc) stays down.
                    conflicts['count'] += 1
                    now = time.monotonic()
                    if now - conflicts['reported'] > 600:
                        conflicts['reported'] = now
                        logging.error('TAKEOVER | another process is polling this token | holding the line (conflicts=%d)',
                                      conflicts['count'])
                        track_task(tasks, service.errors.record("polling", exc))
                    return
                track_task(tasks, service.errors.record("polling", exc))
            try:
                logging.info('STARTUP | Telegram application')
                await _behanc62.start()
                await app.start()
                await ops53.ready()  # BEHANC_MASTER_STABILITY_62853
                await sentinel51.start()  # BEHANC_SENTINEL_62851
                await service.xp.start()
                logging.info('STARTUP | Telegram polling')
                # BEHANC_CORE77_SAFE_POLLING
                from .core_bootstrap_v62877 import start_polling as _behanc77_start_polling
                from .ui.loading import install as _loading_install
                logging.info('UI | loading placeholder on %d render handlers', _loading_install(app))
                await _behanc77_start_polling(app.updater, allowed_updates=["inline_query", "chosen_inline_result", "message", "edited_message", "callback_query", "my_chat_member", "pre_checkout_query", "poll_answer", "chat_member", "chat_join_request"],
                                                drop_pending_updates=_mg_drop_pending(), bootstrap_retries=3, error_callback=polling_error)
                # BEHANC_CORE_RECOVERY75_POLLING_READY
                logging.info('BEHANC CORE 6.28.75 | polling_running=%s | app_running=%s',
                             app.updater.running, app.running)
                # BEHANC_CORE_RECOVERY75_VOICE_AFTER_POLLING
                if service.voice.cfg.ready and os.environ.get('BEHANC_CORE_ONLY') != '1':
                    tasks.append(asyncio.create_task(
                        service.task_supervisor.run('voice_control', service.voice.run, service.errors.record),
                        name='voice_control'))
                    logging.info('VOICE STARTUP | scheduled after Bot API polling')
                tasks.extend([asyncio.create_task(service.task_supervisor.run("cleanup", moderation.run, service.errors.record), name="cleanup"),
                              asyncio.create_task(service.task_supervisor.run("publications", service.automation.run, service.errors.record), name="publications"),
                              asyncio.create_task(maintain(), name="maintenance")])
                # While /screen is on air, every other process the bot starts yields the CPU.
                from .stream_focus import install as _install_stream_focus
                _focus_task = _install_stream_focus(service)
                if _focus_task is not None:
                    tasks.append(_focus_task)
                tasks.append(asyncio.create_task(service.task_supervisor.run("arena_expiry", service.arena.expiration_loop, service.errors.record), name="arena_expiry"))
                if service.voice.cfg.chat_id < 0:
                    tasks.append(asyncio.create_task(service.task_supervisor.run("music_control", service.music.run, service.errors.record), name='music_control'))
                    tasks.append(asyncio.create_task(service.task_supervisor.run("music_presence", service.music_presence.monitor, service.errors.record), name='music_presence'))
                # MG99_CALL_STABILITY_PIN_62799 | one task; status best-effort, no MTProto instance
                tasks.append(asyncio.create_task(service.mg99_pin.run(), name='mg99_session_pin'))
                logging.info("Behanc started | @%s | independent feeds, video modules and persistent schedules", app.bot.username)
                if _console_get():
                    _console_get().set_phase('online')
                await stop.wait()
                if _console_get():
                    _console_get().set_phase('encerrando')
            finally:
                # MEDIAGUARD_RESEARCH_580 / stop jobs before Telegram shutdown
                from .behanc_tts.runtime import close as _behanc_tts_close
                await close_once('tts', lambda: _behanc_tts_close(service))
                if service.research:
                    try:
                        await service.research.close()
                    except Exception as exc:
                        logging.error("Research shutdown: %s", type(exc).__name__)
                # MG99_CALL_STABILITY_PIN_62799 | unpin before Bot API shutdown
                await service.mg99_pin.close()
                await close_once('ops53', ops53.close)
                await close_once('responsive52', responsive52.close)
                await close_once('sentinel51', sentinel51.close)
                await service.screen.stop()
                if app.updater.running:
                    await app.updater.stop()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if app.running:
                    await app.stop()
    finally:
        from .behanc_tts.runtime import close as _behanc_tts_close
        await close_once('tts', lambda: _behanc_tts_close(service))
        from .behanc_consolidated.runtime import close as _behanc_close
        await _behanc_close(service)
        await close_once('ops53', ops53.close)
        await close_once('responsive52', responsive52.close)
        await close_once('sentinel51', sentinel51.close)
        for running in tasks:
            running.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # MEDIAGUARD_RESEARCH_580 / release partial-startup resources
        if service.research and service.research.opened:
            try:
                await service.research.close()
            except Exception as exc:
                logging.error("Research final cleanup: %s", type(exc).__name__)
        if news:
            await news.close()
        # MG_BEHANC_CHESS_MINI_v62767 | release HTTPS tunnel and local HTTP server
        if hasattr(service, "chess_web_v62767"):
            await service.chess_web_v62767.close()
        # MG_BE28_CORE_COGNITIVE_62800 | close provider sockets at shutdown
        await service.be28.close()
        await service.links.close()
        await service.screen_links.close()
        await service.web.close()
        # MEDIAGUARD_GC_6260_CLOSE
        await integrity42.close()
        await service.gc.close()
        await service.xp.close()
        await service.arena.close()  # MG_MINI_BET_62816_CLOSE
        await _behanc62.close()
        await db.close()
        logging.info("Bot encerrado; conexões fechadas e temporários liberados.")

def _sniffio_guard():
    """httpcore runs `import sniffio` on every request. Without the package that
    import fails each time and rescans sys.path: on PRoot that alone produced
    1.5 s event-loop stalls. A one-line stand-in makes the import succeed once."""
    try:
        import sniffio  # noqa: F401
    except ImportError:
        import types
        stand_in = types.ModuleType('sniffio')
        stand_in.current_async_library = lambda: 'asyncio'
        sys.modules['sniffio'] = stand_in


def _loop_factory():
    """uvloop when installed (faster event loop on ARM); BEHANC_UVLOOP=0 opts out."""
    if os.environ.get('BEHANC_UVLOOP', '1').strip().lower() in ('0', 'off', 'false', 'no'):
        return None
    try:
        import uvloop
    except ImportError:
        return None
    return uvloop.new_event_loop


def main():
    parser = argparse.ArgumentParser(description="Behanc Telegram bot")
    parser.add_argument("--check", action="store_true", help="Validate local configuration without connecting to Telegram")
    args = parser.parse_args()
    try:
        cfg = Config.load()
        if args.check:
            from .voice import VoiceSettings
            VoiceSettings.load()
            from .news import check_feeds
            check_feeds(ROOT / "feeds.json")
            check_sources()
            read_brief_feeds()
            import shutil
            if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
                raise ValueError('Instale FFmpeg: pkg install ffmpeg')
            print("OK | configuração válida | token oculto | fontes online verificadas localmente | FFmpeg disponível")
            print("Foto de abertura:", str(cfg.welcome_photo) if cfg.welcome_photo and cfg.welcome_photo.is_file() else "não configurada (abertura em texto)")
            return
        os.umask(0o077)
        _sniffio_guard()
        screen = setup_logging(cfg)
        import hashlib
        from pathlib import Path
        global_lock = Path.home() / '.cache' / 'media_guard_instances' / (hashlib.sha256(cfg.token.encode()).hexdigest() + '.lock')
        try:
            with process_lock(global_lock), process_lock(cfg.data_dir / "bot.lock"):
                with asyncio.Runner(loop_factory=_loop_factory()) as runner:
                    runner.run(run(cfg))
        finally:
            screen.stop()
        if signal.SIGINT in _STOPPED_BY:
            raise SystemExit(130)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        logging.error("Falha na inicialização: %s", redact(exc))
        from telegram.error import InvalidToken
        # A rejected token is configuration: religar não resolve, the launcher stops and shows it.
        raise SystemExit(2 if isinstance(exc, InvalidToken) else 1)

if __name__ == "__main__":
    main()
