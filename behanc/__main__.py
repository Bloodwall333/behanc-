"""Behanc: python -m behanc [--check] [--allow-new-data]

Runs the offline preflight, then starts the bot in the same process
(no second interpreter start, which used to cost seconds on the tablet).
"""
import argparse
import sys


def main():
    parser = argparse.ArgumentParser(prog='behanc')
    parser.add_argument('--check', action='store_true', help='verificação offline, sem conectar ao Telegram')
    parser.add_argument('--allow-new-data', action='store_true', help='permite iniciar com banco vazio')
    args = parser.parse_args()
    from .preflight import check
    code = check(allow_new_data=args.allow_new_data)
    if code or args.check:
        return code
    sys.argv = [sys.argv[0]]
    # Closing the Termux window sends SIGHUP; the bot keeps running.
    import signal
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    from bot.__main__ import main as run_bot
    run_bot()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
