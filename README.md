<p align="center">
  <img src="assets/cover.jpg" alt="Behanc" width="420">
</p>

<h1 align="center">Behanc</h1>

<p align="center">
  A Telegram group bot for media moderation, MTProto voice, music, screen broadcasting, quizzes, rankings and scheduled publishing.<br>
  Built to run 24/7 on an Android tablet (Termux + Ubuntu), and runs on any Linux.
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-3776AB">
  <img alt="python-telegram-bot" src="https://img.shields.io/badge/python--telegram--bot-22.8-26A5E4">
  <img alt="Version" src="https://img.shields.io/badge/version-7.6.2-111111">
  <img alt="Platform" src="https://img.shields.io/badge/platform-Termux%20%7C%20Linux-555555">
</p>

---

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Installation](#installation)
- [Configuration](#configuration)
- [Daily use](#daily-use)
- [Repository layout](#repository-layout)
- [Tests](#tests)
- [Security](#security)
- [Full documentation](#full-documentation)

## Features

| Area | What it does |
| --- | --- |
| **Moderation** | Timed media deletion (`/delc 7m`), choice of monitored media types, per-user protection (`/antidelete`), deletion reports in Arabic, group dashboard, multi-group support |
| **Voice & music** | `/play` in the voice chat (YouTube and SoundCloud, no paid API), queue, volume, skip and pause, `/music` with MP3 and large cover art, text-to-speech |
| **Screen** | `/screen` broadcasts public videos or photos into the call: playlists, MEGA links, MP4 uploads up to 600 MiB, forward and back, seek, quality profiles, progressive mode |
| **Games** | Tic-tac-toe, cognitive quiz (easy, medium, hard and written), coin flip, web chess, money-free betting, call party mode |
| **Rankings** | Voice-call (`/cw`), quiz (`/qw`) and activity ranking cards, `/ship`, profile cards, "glass" rendering with CJK, Arabic and emoji font fallback |
| **Content** | Portuguese news with video, headlines, science, cybersecurity, history (Wikimedia), trivia, memes, debate topics and philosophy quotes, each schedulable per group |
| **Operations** | Live animated console, infinite auto-restart with backoff, offline self-check (`behanc check`), error reports with secrets redacted, aggressive Telegram API caching |

The full command list is in [docs/COMANDOS.md](docs/COMANDOS.md).

## How it works

```
                ┌──────────────────────────────────────────┐
 Telegram ◄────►│  bot/__main__.py  (PTB 22 Application)   │
 Bot API        │   ├─ handlers.py     commands and roles  │
                │   ├─ moderation.py   media deletion      │
                │   ├─ automation.py   per-group schedules │
                │   ├─ games / quiz / arena / party        │
                │   └─ fastbot.py      HTTP client + cache │
                └──────────────┬───────────────────────────┘
                               │ IPC (child process)
                ┌──────────────▼───────────────────────────┐
 Telegram ◄────►│  voice_worker_p3.py                      │
 MTProto        │   PyTgCalls/NTgCalls: music and /screen  │
 (calls)        │   FFmpeg · yt-dlp · MEGA                 │
                └──────────────────────────────────────────┘
        SQLite (aiosqlite) in data/  ·  logs in logs/
```

- **Two processes.** The main bot talks to the Bot API. Everything voice-related runs in an isolated child process (`voice_worker_p3.py`), the only one that loads PyTgCalls, so a stuck call never freezes commands.
- **Guarded network.** Every outbound request goes through `bot/web.py`, which validates redirects, blocks private addresses and caps response size and time.
- **Persistence.** Async SQLite in `data/`. Publications are replaced atomically and old messages are cleaned up.
- **Resilience.** The `bin/behanc` launcher restarts the bot forever with growing delays (3 s up to 60 s). Every stop is logged to `logs/launcher.log`.

Details in [docs/ARQUITETURA.md](docs/ARQUITETURA.md).

## Installation

### Android tablet (Termux + Ubuntu via proot-distro)

In **Termux**, once:

```sh
pkg install proot-distro && proot-distro install ubuntu
proot-distro login ubuntu
```

Inside **Ubuntu**:

```sh
apt-get update && apt-get install -y git
git clone https://github.com/Bloodwall333/behanc.git /root/behanc_src
cd /root/behanc_src && bash install.sh
cp /root/behanc/.env.example /root/behanc/.env && nano /root/behanc/.env
behanc check && exit
```

Back in **Termux**, install the shortcut (keeps the tablet awake and brings Ubuntu back if Android kills it), then start:

```sh
proot-distro login ubuntu -- cat /root/behanc/bin/termux-behanc > $PREFIX/bin/behanc && chmod +x $PREFIX/bin/behanc && behanc
```

### Linux / VPS

```sh
git clone https://github.com/Bloodwall333/behanc.git && cd behanc
BEHANC_HOME=$HOME/behanc bash install.sh
```

The installer:

- installs FFmpeg and system dependencies;
- creates `.venv` and installs uvloop and TgCrypto where the platform allows;
- **never deletes** `.env`, the database, MTProto sessions or `data/`: an update only swaps the code and keeps a backup of the previous one;
- migrates data from an older install (`BEHANC_OLD=/path`);
- runs the offline check and installs the `behanc` command.

Optional dependencies by feature:

| File | Purpose |
| --- | --- |
| `requirements.txt` | Core (required) |
| `requirements-voice.txt` | Voice chat, music and `/screen` (PyTgCalls/NTgCalls) |
| `requirements-behanc-tts.txt` | Text-to-speech |
| `requirements-dw.txt` | Download worker |
| `requirements-vps.txt` | Server extras |
| `package.json` | Public MEGA link support (`megajs`) |

## Configuration

All configuration lives in `.env`, which is **never** committed. Start from the template:

```sh
cp .env.example .env
```

Essential variables:

| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | yes | Token from @BotFather |
| `OWNER_ID` | yes | Your Telegram user ID (see `/id`); unlocks owner commands |
| `VOICE_API_ID` / `VOICE_API_HASH` | for voice | App credentials from my.telegram.org |
| `VOICE_SESSION_STRING` | for voice | MTProto session of the account that joins calls (`scripts/voice_session.py`) |
| `VOICE_CHAT_ID` | for voice | ID of the group that hosts the call |

Every limit (video size, minutes, screen quality, timeouts, restarts) is documented in [docs/CONFIGURACAO.md](docs/CONFIGURACAO.md) and commented in `.env.example`.

## Daily use

| Command | What it does |
| --- | --- |
| `behanc` | Starts the bot with the live console and restarts it if it crashes |
| `behanc restart` | Stops and starts again |
| `behanc check` | Offline check, without connecting to Telegram |
| `behanc logs` | Full live log |
| `behanc erro` | Last error with the full traceback |
| `behanc status` | Whether it is running, plus the latest stops |
| `behanc stop` | Shuts it down |

## Repository layout

```
behanc/
├── behanc/            Entry point (python -m behanc) and offline preflight
├── bin/behanc         Launcher with auto-restart
├── bot/               Bot code (~190 modules + feature packages)
│   ├── __main__.py    Application assembly and lifecycle
│   ├── handlers.py    Commands, roles (member / admin / owner) and welcome
│   ├── config.py      Validated configuration
│   ├── database.py    Async SQLite
│   ├── screen*.py     Screen broadcasting
│   ├── voice_worker_p3.py   Isolated voice process
│   ├── xp/ rankings_glass_*/ actv_glass_*/   Rankings and cards
│   ├── research_hub/  Content research and curation
│   └── chess_web_*/   Web-page chess
├── scripts/           configure.py, voice_session.py
├── assets/            Welcome and cover images
├── tests/             Offline pytest suite
├── *.json             News sources, feeds and catalogs
├── install.sh         Installer / updater
└── .env.example       Configuration template (no secrets)
```

The `_v62xxx` suffixes on modules mark the internal version in which each feature landed. They are kept because the code imports those names directly.

## Tests

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest pytest-asyncio
python -m pytest -q
```

All tests run offline and never touch Telegram. Part of the suite targets older module versions (`v4x`, `v5x`) and is out of date with the 7.4 code: currently 278 pass and 64 fail or error. The production check is `behanc check`.

## Security

- `.env`, `*.session`, SQLite databases, `data/` and `logs/` are git-ignored.
- The log filter (`bot/errors.py`) redacts tokens and secrets from every destination.
- Downloads are limited to public HTTPS, with private networks blocked and size limits enforced.

See [SECURITY.md](SECURITY.md) to report an issue.

## Full documentation

- [docs/COMANDOS.md](docs/COMANDOS.md): every command, by role
- [docs/ARQUITETURA.md](docs/ARQUITETURA.md): processes, modules and data flow
- [docs/CONFIGURACAO.md](docs/CONFIGURACAO.md): every `.env` variable
- [CHANGELOG.md](CHANGELOG.md): version history
- [LEIA-ME.md](LEIA-ME.md): original quick install guide for the tablet (Portuguese)
