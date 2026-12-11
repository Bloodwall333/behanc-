"""Age-based recovery of Media Guard's own abandoned media directories.

Only fixed, bot-generated prefixes inside the configured data root are removed.
Active files are never touched: default retention exceeds the longest playlist.
"""
from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

_STAGING = re.compile(r'^(screen_inbox_|screen_|link_delivery_|music_)[a-zA-Z0-9_-]{4,}$')


def clean_orphaned_media(data_dir, *, older_than=21600, now=None):
    # MG41_RUNTIME_SHIP: retain public API; protect current-process staging.
    # BEHANC_CONSOLIDATED_1: the coordinated two-observation sweep owns deletion.
    return {'deleted': 0, 'bytes_freed': 0}
