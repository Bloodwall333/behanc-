import asyncio
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from bot import group_isolation_v62836 as iso


def _update(chat_id):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), poll_answer=None)


def test_single_source_and_fail_closed(monkeypatch):
    monkeypatch.setenv('MEDIAGUARD_ALLOWED_GROUP_IDS', '-100123')
    monkeypatch.setenv('VOICE_CHAT_ID', '-100123')
    monkeypatch.setattr(iso, '_ACTIVE', None)
    # Not installed yet: every group update is dropped, and nothing raises other than the stop.
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(iso.reject_other_groups(_update(-100123), None))
    app = SimpleNamespace(add_handler=lambda *a, **k: None)
    assert iso.install(app) == -100123
    assert iso.allowed_ids() == frozenset({-100123})
    assert iso.is_allowed(-100123) and not iso.is_allowed(-100999) and not iso.is_allowed('x')
    asyncio.run(iso.reject_other_groups(_update(-100123), None))
    asyncio.run(iso.reject_other_groups(_update(555), None))
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(iso.reject_other_groups(_update(-100999), None))


def test_install_refuses_bad_configuration(monkeypatch):
    monkeypatch.setenv('MEDIAGUARD_ALLOWED_GROUP_IDS', '-1,-2')
    monkeypatch.setenv('VOICE_CHAT_ID', '-1')
    with pytest.raises(RuntimeError):
        iso.install(SimpleNamespace(add_handler=lambda *a, **k: None))
