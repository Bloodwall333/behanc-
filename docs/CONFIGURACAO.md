# Configuração (`.env`)

O `.env` fica fora do git. Copie `.env.example` para `.env` e preencha. Variáveis marcadas com 🔒 são segredos: nunca as compartilhe em print, zip ou issue.

Os valores na tabela são os padrões do modelo. Campos vazios precisam ser preenchidos por você.

| Variável | Padrão | Nota |
| --- | --- | --- |
| `BOT_TOKEN` 🔒 | | Do not put real credentials into a ZIP, screenshot or public repository. |
| `WELCOME_PHOTO` | `assets/welcome.jpg` |  |
| `MYMEMORY_EMAIL` 🔒 | |  |
| `LIBRETRANSLATE_URL` | |  |
| `LIBRETRANSLATE_API_KEY` 🔒 | |  |
| `PEXELS_API_KEY` 🔒 | |  |
| `PIXABAY_API_KEY` 🔒 | |  |
| `VIDEO_MAX_MB` | `18` |  |
| `VIDEO_CLIP_SECONDS` | `12` |  |
| `NEWS_ALLOW_ILLUSTRATIVE_VIDEO` | `0` | NEWS_ALLOW_ILLUSTRATIVE_VIDEO=0 keeps article news authentic; 1 uses labeled stock. |
| `NEWS_ARTICLE_YOUTUBE` | `1` |  |
| `VOICE_API_ID` 🔒 | |  |
| `VOICE_API_HASH` 🔒 | |  |
| `VOICE_SESSION_STRING` 🔒 | |  |
| `VOICE_CHAT_ID` | |  |
| `VOICE_ON_SECONDS` | `3000` |  |
| `VOICE_REST_SECONDS` | `600` |  |
| `MUSIC_MAX_DURATION_SECONDS` | `1200` | Music: no paid API. /play uses the existing MTProto voice session. Default: 20-minute max track; 45-MB max MP3; 0 = full track, adjustable by /playtime. |
| `MUSIC_MAX_MB` | `45` |  |
| `MUSIC_PLAY_LIMIT_SECONDS` | `0` |  |
| `LINK_MAX_MB` | `45` | v4.3 public media downloading and call video broadcasting. /download remains administrator-only; group members can use /screen and its controls. Maximum output size for Telegram Bot API upload: 48 MiB (default 45). |
| `LINK_MAX_MINUTES` | `30` | Maximum video duration for online /download or /screen: 30 minutes. |
| `LINK_MAX_ITEMS` | `20` | Public media downloader bounds and Telegram album batches |
| `LINK_MAX_TOTAL_MB` | `150` |  |
| `SCREEN_MAX_MB` | `768` | v4.5: independent audiovisual call-file limits; does not affect Bot API uploads. Requires available device storage (approximately video size + 120 MB). |
| `SCREEN_MAX_MINUTES` | `240` |  |
| `SCREEN_OPTIMIZATION` | `auto` | auto preserves up to 720p. Other explicitly selected profiles: quality/balanced/stable. |
| `SCREEN_DECODER_THREADS` | `2` | v4.6: CPU budget and isolated engine; defaults preserve 720p / up to 30 fps. |
| `SCREEN_FRAME_RATE` | `30` |  |
| `SCREEN_ALLOW_QUALITY_FALLBACK` | `0` | Only enable this if you accept resolution reduction after a startup refusal. |
| `VOICE_RPC_TIMEOUT` | `120` |  |
| `VOICE_HEARTBEAT_TIMEOUT` | `120` |  |
| `VOICE_RESTART_MAX` | `3` |  |
| `VOICE_RESTART_WINDOW` | `900` |  |
| `VOICE_RESTART_COOLDOWN` | `900` |  |
| `VOICE_RESTART_DELAY` | `30` |  |
| `SCREEN_PLAYLIST_MAX_TOTAL_MB` | `4096` | Screen playlists: play one video or photo at a time (public HTTPS and MEGA). |
| `SCREEN_PLAYLIST_MAX_SECONDS` | `14400` |  |
| `SCREEN_JOIN_TIMEOUT` | `180` |  |
| `SCREEN_PHOTO_SECONDS` | `45` | v4.7: shared screen controls and finite-duration public picture broadcasting. Every member of the configured voice group can run /screen. |
| `SCREEN_PHOTO_MAX_MB` | `20` |  |
| `SCREEN_MAX_ITEMS` | `40` |  |
| `SCREEN_INCLUDE_MIXED_PHOTOS` | `1` | 1 also displays HTML5 gallery photos when the page contains videos. |
| `SCREEN_PROGRESSIVE_AUTO` | `1` | Ultra P3: secure progressive playback (720p-only for regular /screen). /screen fast HTTPS_URL permits a 360p progressive source for earlier startup. |
| `SCREEN_PROGRESSIVE_BUFFER_MB` | `10` |  |
| `SCREEN_PROGRESSIVE_FAST_MIN_HEIGHT` | `360` |  |
| `BEHANC_CONSOLE` | `1` | --- Behanc 7 --------------------------------------------------------------- Tela do terminal: boneco andando + log ao vivo (0 desliga e volta ao texto simples) |
| `BEHANC_CONSOLE_FPS` | `10` | Quadros por segundo do boneco (2 a 20) |
| `BEHANC_UVLOOP` | `1` | Loop de eventos uvloop quando instalado (0 usa o asyncio padrão) |
| `BEHANC_MEMBER_CACHE_SECONDS` | `15` | Segundos que uma consulta getChatMember fica em cache (0 desliga) |
| `BEHANC_TEXT_STYLE` | `1` | Estilo de texto da casa nas mensagens enviadas (0 desliga) |
| `BEHANC_MTPROTO_PERSIST` | `1` | Reaproveita a sessão MTProto de uploads grandes em data/mtproto (0 volta ao modo efêmero) |
| `MEDIAGUARD_DROP_PENDING_UPDATES` | `0` | 1 descarta a fila de mensagens acumulada enquanto o bot estava desligado |
| `MG_THREAD_WORKERS` | `6` | Threads para banco, imagens e ffprobe (2 a 12) |
| `SCREEN_AUTO_PROFILE` | `balanced` | /screen: perfil do modo auto (balanced = 480p, quality = 720p, stable = 360p) |
| `BEHANC_STREAM_FOCUS` | `1` | /screen: outros processos do bot ficam com prioridade baixa durante a transmissão |
| `BEHANC_SCREEN_REANNOUNCE` | `1` | /screen: reanuncia o vídeo 4 s depois de começar (iPhone que já estava na call) |
| `OWNER_ID` | | Telegram user ID of the bot owner (owner-only commands, /w and /d covers). Find yours with /id. Required: without it no one has owner access. |

## Onde conseguir cada credencial

- **BOT_TOKEN**: crie o bot no @BotFather.
- **OWNER_ID**: mande `/id` para o bot.
- **VOICE_API_ID / VOICE_API_HASH**: em my.telegram.org, na seção API development tools.
- **VOICE_SESSION_STRING**: rode `python scripts/voice_session.py` e faça login com a conta que vai entrar nas calls.
- **PEXELS / PIXABAY**: chaves gratuitas nos sites, usadas para vídeos ilustrativos das notícias.
