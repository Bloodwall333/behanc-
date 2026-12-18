"""Philosophy quotes: sourced text + author, drawn with the shared UI kit."""
from __future__ import annotations

from pathlib import Path

VERSION = '6.28.27'
PACKAGE = Path(__file__).resolve().parent

def choose_quote(recent=(), rng=None, *, data_dir=None, chat_id=None):
    from .philosophy_live_v62823 import choose_quote as choose_sourced
    return choose_sourced(recent, rng, data_dir=data_dir, chat_id=chat_id)


def cover_path(data_dir,chat_id):
    return Path(data_dir)/'philosophy_v62821'/f'{int(chat_id)}_cover.jpg'


def portrait_path(data_dir,chat_id):
    return Path(data_dir)/'philosophy_v62821'/f'{int(chat_id)}_portrait.jpg'


def _owner_image(path):
    try:
        if path.is_file() and not path.is_symlink() and 500 <= path.stat().st_size <= 3_000_000:
            return path.read_bytes()
    except (OSError, ValueError):
        pass
    return None


def choose_art(data_dir, chat_id):
    """(portrait, cover) uploaded by the owner with /fportrait and /fcover, or None.

    There is no default picture: without an upload the card is pure typography.
    """
    return _owner_image(portrait_path(data_dir, chat_id)), _owner_image(cover_path(data_dir, chat_id))


def render_quote(item, *, portrait=None, cover=None):
    """Philosophy card (bot.ui.renders.philosophy). An owner upload shows dimmed behind it."""
    from .ui.renders import philosophy
    return philosophy(item.get('text'), item.get('author'), backdrop=cover or portrait)
