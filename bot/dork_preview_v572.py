"""Concise one-message Telegram announcement for public Telegraph research."""
from __future__ import annotations
import html
import os
from urllib.parse import urlsplit


def render_report(query: str, count: int, provider: str, url: str) -> str:
    """Safe Telegram HTML, explicit URL for native link preview."""
    if not isinstance(count, int) or count < 0:
        raise ValueError('Invalid result count')
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'telegra.ph':
        raise ValueError('A Telegraph report URL is required')
    name = html.escape(str(query)[:140], quote=False)
    engine = html.escape(str(provider)[:90], quote=False)
    # Keep the visible text below Telegram limits, with preview shown above it.
    return (f'<b>MEDIA GUARD  |  PUBLIC RESEARCH</b>\n'
            f'<i>SEARCH COMPLETE</i>\n\n'
            f'<blockquote><b>QUERY</b>  {name}\n'
            f'<b>RESULTS</b>  {count} publicly indexed links\n'
            f'<b>SOURCES</b>  {engine}</blockquote>\n\n'
            '<b>FULL RESEARCH REPORT</b>\n'
            f'{html.escape(url, quote=False)}\n\n'
            '<i>Public index coverage is not exhaustive.</i>')


def preview_options(url: str):
    from telegram import LinkPreviewOptions
    large = os.getenv('DORK_PREVIEW_STYLE', 'large').strip().lower() != 'small'
    return LinkPreviewOptions(is_disabled=False, url=url,
                              show_above_text=True,
                              prefer_large_media=large, prefer_small_media=not large)
