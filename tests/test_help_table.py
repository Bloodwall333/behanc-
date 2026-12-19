from bot.ui.commands import COMMANDS, CATEGORIES, BY_NAME
from bot.ui.help import help_text


def test_table_is_clean():
    names = [c.name for c in COMMANDS]
    assert len(names) == len(set(names))
    for c in COMMANDS:
        assert c.category in CATEGORIES
        assert c.description and len(c.description) <= 100 and c.description.isascii()


def test_members_never_see_admin_or_owner_tools():
    member = help_text()
    assert '/warn' not in member and '/errors' not in member and '/play' in member
    admin = help_text(admin=True)
    assert '/warn' in admin and '/errors' not in admin
    assert '/errors' in help_text(admin=True, owner=True)
    assert all(len(help_text(admin=True, owner=True)) < 12000 for _ in (0,))
    assert BY_NAME['help'].admin is False


def test_help_page_nodes_from_table():
    import json
    from types import SimpleNamespace
    from bot.help_telegraph_v6113 import HelpTelegraph
    pub = HelpTelegraph(SimpleNamespace(config=SimpleNamespace(data_dir='/nonexistent')))
    page = json.dumps(pub._nodes(-100, owner=False))
    assert '/play' in page and '/warn' in page and '/errors' not in page
    assert '/errors' in json.dumps(pub._nodes(0, owner=True))
    assert pub._nodes(-100) == pub._nodes(-100)  # stable -> cached by fingerprint
