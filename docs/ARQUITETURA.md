# Arquitetura

## Visão geral

O Behanc é um bot assíncrono em Python (asyncio + python-telegram-bot 22) com dois planos separados:

1. **Plano de controle.** É o processo principal: comandos, moderação, agendas, jogos e rankings. Ele conversa com a Bot API por um cliente HTTP próprio (`bot/fastbot.py`) com cache e limitador de taxa.
2. **Plano de mídia.** É um processo filho (`bot/voice_worker_p3.py`) que carrega PyTgCalls/NTgCalls, entra na chamada de voz via MTProto e transmite áudio e vídeo com FFmpeg.

Separar os dois evita que um travamento da call (decodificação pesada, queda de rede do MTProto) congele os comandos do grupo.

## Ciclo de vida

```
bin/behanc ──► python -m behanc
                 ├─ behanc/preflight.py   verificação offline (.env, banco, dependências)
                 └─ bot/__main__.py       Application PTB
                       ├─ Config (bot/config.py)        lê e valida o .env
                       ├─ Database (bot/database.py)    SQLite assíncrono em data/
                       ├─ Service (bot/service.py)      contêiner de dependências
                       ├─ Moderation · Games · News · Translator · Web
                       └─ Handlers (bot/handlers.py)    registra os comandos
```

`bin/behanc` executa o bot em loop: se o processo cai, espera 3 s, 6 s… até 60 s e religa. `SIGHUP` é ignorado para que fechar o Termux não derrube o bot.

## Módulos principais

| Módulo | Responsabilidade |
| --- | --- |
| `handlers.py` | Comandos, papéis (membro / admin / dono), decorator `protected` com rate limit, erros referenciados e medição de latência |
| `moderation.py`, `moderation_ext_*.py` | Apagar mídia com timer, tipos monitorados, antidelete |
| `automation.py`, `publications.py` | Agendas independentes por grupo; cada módulo mantém uma publicação atual e limpa as anteriores de forma atômica |
| `news.py`, `content_*.py` | Notícias, manchetes, ciência, ciber, história, curiosidades; fontes em `*.json` |
| `translation.py` | Tradução para português com cache persistente só de texto |
| `web.py`, `network_*`, `wikimedia_guard_*` | Toda requisição externa: só HTTPS, bloqueio de IPs privados, limite de redirecionamentos, tamanho e tempo |
| `screen*.py`, `progressive.py`, `call_media.py` | Pipeline do `/screen`: resolver o link, baixar ou fazer streaming progressivo, perfis de qualidade, playlists |
| `voice_worker_p3.py`, `audio_bridge_*`, `music_*` | Música na call, fila, volume, YouTube e SoundCloud via yt-dlp |
| `mtproto_session.py`, `mtproto_upload.py` | Sessão MTProto reutilizada para uploads grandes (acima do limite da Bot API) |
| `mega_bridge.cjs`, `mega_browser.py` | Links públicos do MEGA via `megajs` (Node) |
| `xp/`, `rankings_glass_*/`, `actv_glass_*/` | XP, níveis e cards de ranking renderizados com Pillow |
| `games.py`, `quiz_*`, `arena_core.py`, `party.py`, `chess_web_*/` | Jogos e quizzes |
| `errors.py`, `incident_core_*`, `integrity_*` | Registro de erros com referência, `RedactFilter` que oculta segredos, relatórios ao dono |
| `console.py` | Console do terminal: log simples rolando, uma linha por evento (`HH:MM:SS  nível  mensagem`) |
| `perf_guard_*`, `responsive_*`, `runtime_maintenance_*` | Limites de CPU e memória, latência dos handlers, limpeza periódica |

## Dados

- `data/`: banco SQLite, caches, capas e sessões. Fica fora do git (só `data/.gitkeep`).
- `logs/`: `bot.log` (rotativo, com segredos ocultos) e `launcher.log` (quedas e reinícios).
- `.env`: toda a configuração e as credenciais. Fica fora do git.

## Versionamento interno

Os sufixos como `_v62842` indicam a versão interna em que um módulo entrou. O código importa esses nomes diretamente, então eles não devem ser renomeados sem atualizar todos os imports.
