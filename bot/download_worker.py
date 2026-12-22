"""Network-guarded yt-dlp CLI for the music subprocesses."""
import os
import sys
from .network_safety import install_download_guard

if __name__ == '__main__':
    try:
        os.nice(10)  # the call engine always goes first
    except (OSError, AttributeError):
        pass
    install_download_guard()
    from yt_dlp import main
    main(['--ignore-config', '--proxy', '', '--hls-prefer-native',
          '--downloader', 'native', '--postprocessor-args',
          'ffmpeg_i:-protocol_whitelist file,pipe -threads 2', *sys.argv[1:]])
