"""Durable promotion ownership and daily reviews, with no punitive offline days."""
from __future__ import annotations
import asyncio
from datetime import datetime, timedelta
import inspect
import time
from .store import TZ, day_at, next_day

FLAGS = (
    'can_manage_chat', 'can_delete_messages', 'can_manage_video_chats',
    'can_restrict_members', 'can_promote_members', 'can_change_info',
    'can_invite_users', 'can_post_messages', 'can_edit_messages', 'can_pin_messages',
    'can_manage_topics', 'can_post_stories', 'can_edit_stories', 'can_delete_stories',
    'can_manage_direct_messages', 'can_manage_tags', 'can_send_welcome_messages',
)


def admin(member):
    return str(getattr(member, 'status', '')) in ('administrator', 'creator')


def minimal(member):
    return admin(member) and not bool(getattr(member, 'is_anonymous', False)) and all(
        bool(getattr(member, flag, False)) == (flag == 'can_manage_chat') for flag in FLAGS)


def owned(member):
    return minimal(member) and getattr(member, 'custom_title', '') == 'rep' and bool(
        getattr(member, 'can_be_edited', False))


class Reputation:
    def __init__(self, runtime, store):
        self.r, self.db = runtime, store
        self.managed = set()
        self.locks = {}
        self.last_poll = 0.0
        self.poll_failed = True
        self.day = day_at()
        self.ready = False
        self.review_at = 0.0
        self.broken_days = set()
        self.last_tick = time.time()

    def lock(self, chat, user):
        return self.locks.setdefault((chat, user), asyncio.Lock())

    async def start(self):
        rows = await self.db.call('grants')
        self.managed = {(x['chat'], x['user']) for x in rows if x['state'] in ('active', 'promoting', 'pending')}
        # Even a short restart can drop queued updates in the existing runtime.
        last = await self.db.call('meta','rep_last_tick')
        try:
            first = datetime.fromtimestamp(float(last),TZ).date()
        except (ValueError,TypeError,OverflowError):
            first = datetime.fromtimestamp(time.time(),TZ).date()-timedelta(days=1)
        today = datetime.fromtimestamp(time.time(),TZ).date()
        first = max(first,today-timedelta(days=32))
        for chat in self.chats(rows):
            missed = first
            while missed <= today:
                await self.db.call('coverage',chat,missed.isoformat(),False)
                missed += timedelta(days=1)
        self.ready = True

    def chats(self, rows=()):
        values = {r['chat'] for r in rows}
        mg = getattr(self.r.s, 'multigroup', None)
        if mg:
            values.update(getattr(mg, 'baseline', ()))
            values.update(getattr(getattr(mg, 'registry', None), 'records', ()))
        cfg = getattr(getattr(self.r.s, 'voice', None), 'cfg', None)
        if getattr(cfg, 'chat_id', 0):
            values.add(cfg.chat_id)
        return {int(cid) for cid in values if self.r.allowed(cid)}

    async def permissions(self, chat):
        member = await self.r.bot.get_chat_member(chat, self.r.bot.id)
        return str(member.status) == 'creator' or (
            admin(member) and bool(getattr(member, 'can_promote_members', False)))

    async def set_state(self, chat, user, state, first='', last='', failed='', pending=''):
        await self.db.call('set_grant', chat, user, state, first, last, failed, pending)
        key = (chat, user)
        if state in ('active', 'promoting', 'pending'):
            self.managed.add(key)
        else:
            self.managed.discard(key)

    async def enabled(self, chat):
        return await self.db.call('meta', 'rep_enabled:' + str(chat)) != '0'

    async def promote_rpc(self, chat, user, enable):
        fn = self.r.bot.promote_chat_member
        params = inspect.signature(fn).parameters
        kwargs = {flag: bool(enable and flag == 'can_manage_chat') for flag in FLAGS}
        kwargs['is_anonymous'] = False
        # Do not silently accept future privilege defaults; pass every flag
        # supported by this installed Telegram library explicitly.
        if not any(x.kind == x.VAR_KEYWORD for x in params.values()):
            kwargs = {k:v for k,v in kwargs.items() if k in params}
        return await fn(chat, user, **kwargs)

    async def promote(self, chat, user, *, notify=False):
        async with self.lock(chat, user):
            if not self.ready or not self.r.allowed(chat) or not await self.enabled(chat):
                return False
            grant = await self.db.call('grant', chat, user)
            if grant and grant['state'] not in ('eligible',):
                return False  # Already active: never announce twice
            if await self.db.call('points', chat, user) < 10:
                return False
            if grant is None:
                await self.set_state(chat,user,'eligible')
            member = await self.r.bot.get_chat_member(chat, user)
            if admin(member):
                # A pre-existing administrator never becomes managed by REP.
                await self.set_state(chat, user, 'manual')
                return False
            if str(member.status) != 'member' or not await self.permissions(chat):
                return False
            target_user = getattr(member, 'user', None)
            target_label = (getattr(target_user, 'full_name', None) or
                            getattr(target_user, 'first_name', None))
            first = next_day(day_at())
            # Persist intent BEFORE the remote write, including a lost response.
            await self.set_state(chat, user, 'promoting', first, pending='promote')
            try:
                await self.promote_rpc(chat, user, True)
                member = await self.r.bot.get_chat_member(chat, user)
                if not minimal(member) or not getattr(member, 'can_be_edited', False):
                    raise RuntimeError('promotion state differs from the requested minimal rights')
                await self.r.bot.set_chat_administrator_custom_title(chat, user, 'rep')
                member = await self.r.bot.get_chat_member(chat, user)
                if not owned(member):
                    raise RuntimeError('reputation title was not confirmed')
            except Exception as exc:
                self.r.index.capture('rep.promotion_pending', exc, chat)
                return False
            await self.set_state(chat, user, 'active', first)
            await self.announce_promotion(chat, user, target_label)
            return True

    async def announce_promotion(self, chat, user, label=None):
        """One message only after Telegram confirms the REP administrator grant.

        This uses the member's actual Telegram identity, not the voter. No
        second notice is sent from the /rep command handler.
        """
        from html import escape
        if not self.r.allowed(chat):
            return
        if not label:
            label = 'Usuário'
            try:
                member = await self.r.bot.get_chat_member(chat, user)
                person = getattr(member, 'user', None)
                label = (getattr(person, 'full_name', None) or
                         getattr(person, 'first_name', None) or label)
            except Exception as exc:
                self.r.index.capture('rep.promotion_name', exc, chat)
        message = ('<a href="tg://user?id=' + str(int(user)) + '">' +
                   escape(str(label), quote=True) + '</a> conseguiu administrador através do sistema de reputação.')
        try:
            await self.r.bot.send_message(chat, message, parse_mode='HTML')
        except Exception as exc:
            self.r.index.capture('rep.promotion_notice', exc, chat)

    async def notice(self, chat, user, text):
        from html import escape
        if not self.r.allowed(chat):
            return
        try:
            await self.r.bot.send_message(chat, '<a href="tg://user?id=' + str(user) +
                '">User</a>: ' + escape(text), parse_mode='HTML')
        except Exception as exc:
            self.r.index.capture('rep.notice', exc, chat)

    async def reconcile(self, row):
        chat, user = row['chat'], row['user']
        async with self.lock(chat, user):
            if row['pending'] == 'promote':
                fresh = await self.db.call('grant', chat, user)
                if not fresh or fresh['state'] == 'active' or fresh['pending'] != 'promote':
                    return
            member = await self.r.bot.get_chat_member(chat, user)
            if row['pending'] == 'promote':
                if minimal(member) and getattr(member, 'can_be_edited', False):
                    title = getattr(member, 'custom_title', '')
                    if title not in ('', None, 'rep'):
                        await self.set_state(chat, user, 'manual')
                        return
                    if title != 'rep':
                        await self.r.bot.set_chat_administrator_custom_title(chat, user, 'rep')
                        member = await self.r.bot.get_chat_member(chat, user)
                    if owned(member):
                        await self.set_state(chat, user, 'active', row['first_day'])
                        await self.announce_promotion(chat, user)
                elif admin(member):
                    await self.set_state(chat, user, 'manual')
                # A regular member after an uncertain response stays pending;
                # no repeated promotion write is issued automatically.
            elif row['pending'] == 'demote' and not admin(member):
                await self.set_state(chat, user, 'suspended', row['first_day'],
                                     row['last_review'], row['failed_day'])
                n = await self.db.call('daily', chat, user, row['failed_day'])
                await self.notice(chat, user, 'Administrator status removed: ' +
                    str(n) + '/100 valid messages on ' + row['failed_day'] + '.')
            elif row['pending'] == 'demote' and not owned(member):
                await self.set_state(chat, user, 'manual')

    async def review(self, row, yesterday):
        chat, user = row['chat'], row['user']
        if not self.r.allowed(chat) or not await self.enabled(chat):
            return
        if row['state'] in ('promoting', 'pending'):
            await self.reconcile(row)
            return
        if row['state'] == 'eligible':
            await self.promote(chat,user,notify=True)
            return
        if row['state'] == 'suspended':
            if (yesterday > (row['failed_day'] or yesterday) and
                    await self.db.call('coverage', chat, yesterday) and
                    await self.db.call('daily', chat, user, yesterday) >= 100):
                await self.set_state(chat, user, 'eligible')
                await self.promote(chat, user, notify=True)
            return
        if row['state'] != 'active' or yesterday < row['first_day'] or row['last_review'] >= yesterday:
            return
        if not await self.db.call('coverage', chat, yesterday):
            await self.set_state(chat, user, 'active', row['first_day'], yesterday)
            return
        async with self.lock(chat, user):
            member = await self.r.bot.get_chat_member(chat, user)
            if not owned(member):
                await self.set_state(chat, user, 'manual')
                return
            n = await self.db.call('daily', chat, user, yesterday)
            if n >= 100:
                await self.set_state(chat, user, 'active', row['first_day'], yesterday)
                return
            if not await self.permissions(chat):
                return
            await self.set_state(chat, user, 'pending', row['first_day'], yesterday, yesterday, 'demote')
            try:
                await self.promote_rpc(chat, user, False)
                after = await self.r.bot.get_chat_member(chat, user)
                if admin(after):
                    raise RuntimeError('administrator removal was not confirmed')
            except Exception as exc:
                self.r.index.capture('rep.demotion_pending', exc, chat)
                return
            await self.set_state(chat, user, 'suspended', row['first_day'], yesterday, yesterday)
            await self.notice(chat, user, 'Administrator status removed: ' +
                              str(n) + '/100 valid messages on ' + yesterday + '.')

    async def tick(self):
        now = time.time()
        today = day_at(now)
        rows = await self.db.call('grants')
        if now-self.last_tick > 45:
            self.broken_days.update((day_at(self.last_tick),today))
        self.last_tick = now
        healthy = not self.poll_failed and now - self.last_poll < 100
        for chat in self.chats(rows):
            for broken in self.broken_days:
                await self.db.call('coverage',chat,broken,False)
            # Missing rows are partial except a continuously observed midnight.
            if await self.db.call('meta', 'coverage_day:' + str(chat)) is None:
                await self.db.call('coverage', chat, today, False)
            else:
                await self.db.call('coverage', chat, today, healthy and await self.enabled(chat))
            if self.day != today:
                await self.db.call('coverage', chat, self.day, healthy)
            await self.db.call('set_meta', 'coverage_day:' + str(chat), today)
        self.day = today
        self.broken_days.clear()
        await self.db.call('set_meta','rep_last_tick',now)
        local = datetime.fromtimestamp(now, TZ)
        if local.hour == 0 and local.minute < 5:
            return
        if now - self.review_at < 60:
            return
        self.review_at = now
        yesterday = (local.date() - timedelta(days=1)).isoformat()
        for row in rows:
            if not self.r.allowed(row['chat']):
                continue
            try:
                await self.review(row, yesterday)
            except Exception as exc:
                self.r.index.capture('rep.review', exc, row['chat'])
        if await self.db.call('meta', 'last_prune') != today:
            await self.db.call('prune', today)
            await self.db.call('set_meta', 'last_prune', today)
