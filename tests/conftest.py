import pytest


@pytest.fixture(autouse=True)
def one_group(monkeypatch):
    """The bot serves exactly one group; most tests drive -100123 without an .env."""
    import os
    if not os.environ.get('MEDIAGUARD_ALLOWED_GROUP_IDS'):
        monkeypatch.setenv('MEDIAGUARD_ALLOWED_GROUP_IDS', '-100123')
        monkeypatch.setenv('VOICE_CHAT_ID', '-100123')
