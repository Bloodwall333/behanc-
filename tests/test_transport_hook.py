import asyncio

from bot import transport


class FakeBot:
    calls = []

    async def _do_post(self, endpoint, data, *args, **kwargs):
        FakeBot.calls.append((endpoint, data))
        if endpoint == 'boom':
            raise ValueError('x')
        return 'ok'


def test_one_hook_runs_filters_in_priority_order_and_reports_failures():
    bot, seen = FakeBot(), []
    hook = transport.get(bot)
    assert transport.get(bot) is hook
    hook.on_before(lambda e, d: {**d, 'b': 1} if seen.append('late') is None else d, 30)
    async def early(e, d):
        seen.append('early')
        return {**d, 'a': 1}
    hook.on_before(early, 10)
    hook.on_failed(lambda e, d, exc: seen.append(('failed', e)))
    hook.on_after(lambda e, d, r: seen.append(('after', r)))
    try:
        assert asyncio.run(bot._do_post('send', {})) == 'ok'
        assert FakeBot.calls[-1] == ('send', {'a': 1, 'b': 1})
        assert seen[:2] == ['early', 'late'] and seen[2] == ('after', 'ok')
        try:
            asyncio.run(bot._do_post('boom', {}))
        except ValueError:
            pass
        assert ('failed', 'boom') in seen
        other = FakeBot()
        asyncio.run(other._do_post('send', {}))
        assert FakeBot.calls[-1] == ('send', {})
    finally:
        hook.remove()
    assert FakeBot._do_post.__name__ == '_do_post' and not hasattr(FakeBot._do_post, '__wrapped__')
