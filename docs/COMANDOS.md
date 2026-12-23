# Comandos do Behanc

Lista gerada a partir de `bot/handlers.py`. Os comandos são em inglês; as descrições estão traduzidas.

Papéis: **membro** (qualquer pessoa do grupo), **admin** (administrador do grupo), **dono** (`OWNER_ID` no `.env`).


## Membros

| Comando | Descrição (original) |
| --- | --- |
| `/start` | Open the welcome screen |
| `/bot` | Open the welcome screen |
| `/help` | Show available commands and their purpose |
| `/id` | Display your Telegram ID and chat ID |
| `/ttt` | Start a two-player tic-tac-toe game |
| `/quiz` | Play reasoning quizzes or /quiz write |
| `/quizeasy` | Play an easy quiz |
| `/quizmed` | Play a medium quiz with exam visuals |
| `/quizhard` | Play a challenging quiz with exam visuals |
| `/cf` | Flip a fair coin with animated stickers |
| `/coin` | Animated coin flip (alias /cf) |
| `/play` | Queue a YouTube or SoundCloud track in voice call |
| `/music` | Send MP3 music with a large album cover |
| `/queue` | View the current music queue |
| `/nowplaying` | Show current voice music |
| `/screen` | Broadcast video, a direct photo or an MP4 upload |
| `/party` | Party challenges, choices, moods and vote-to-skip |
| `/callhealth` | See current call owner and worker health |
| `/cw` | Time in calls: your card, `/cw @user`, or `/cw top` for the group |
| `/qw` | Quiz score: your card, `/qw @user`, or `/qw top` for the group |
| `/ship` | Generate a premium compatibility card for two known members |
| `/v` | Show your or a member’s profile photo |

## Administradores

| Comando | Descrição (original) |
| --- | --- |
| `/panel` | Open the group settings dashboard |
| `/groups` | Choose a group from private chat |
| `/delc` | Set media deletion timer or disable it |
| `/types` | Choose media types to delete |
| `/antidelete` | Protect a user ID from media deletion in this group |
| `/news` | Set news and media publication intervals |
| `/f` | Schedule premium verified quote cards |
| `/shitpost` | Schedule relevant memes and short videos |
| `/facts` | Schedule sourced encyclopedic curiosities |
| `/debate` | Schedule topics for group discussion |
| `/automation` | View or stop all publication schedules |
| `/games` | Enable or disable group games |
| `/reports` | Enable or disable Arabic deletion reports |
| `/errors` | Review group errors or mark them resolved |
| `/report` | View deletion and queue statistics |
| `/videonews` | Publish short technology and news videos |
| `/headlines` | Publish sourced world headlines |
| `/cyber` | Publish cybersecurity news briefs |
| `/science` | Publish science news briefs |
| `/history` | Publish Wikimedia historical events |
| `/brain` | Publish difficult trivia challenges |
| `/call` | Control an optional group voice companion |
| `/download` | Download public video or image URL to the group |
| `/pause` | Pause call music playback |
| `/resume` | Resume call music playback |
| `/skip` | Skip current voice music |
| `/stop` | Stop music and clear the queue |
| `/volume` | Set call volume from 1 to 200 |
| `/playtime` | Set maximum playback time per track |

## Dono

| Comando | Descrição (original) |
| --- | --- |
| `/screencover` | Configure the /screen photo and Telegraph report |
| `/tcover` | Set the command directory Telegraph cover |
| `/shipcover` | Set the ship-result bot icon |
| `/visualcover` | Set XP, level, ranking, philosophy or admin cover |
| `/wcover` | Set the ranking header cover |
| `/xpcover` | Set the XP Telegraph cover |
| `/dcover` | Set the global logo on generated bot images |
| `/fcover` | Definir o banner superior da filosofia |
| `/fportrait` | Definir o retrato da filosofia |

## Outros comandos registrados

Registrados em módulos de recurso (rankings, mídia, manutenção). O acesso é verificado em cada handler.

`/acover` `/actv` `/afk` `/beconfig` `/bet` `/betstats` `/cache` `/chess` `/clear` `/countcheck` `/covers` `/d` `/dsymbol` `/dw` `/fig` `/filecheck` `/find` `/flogo` `/gc` `/gcstatus` `/gen` `/im` `/integrity` `/log` `/logs` `/meow` `/msg` `/ney` `/p` `/panelcover` `/perf` `/profile` `/pulse` `/quizstats` `/quiztopics` `/reps` `/scover` `/staff` `/str` `/strcancel` `/strcapa` `/strstatus` `/tap` `/trs` `/trs1` `/trscheck` `/tts` `/w` `/welcomecheck` `/welcometest` `/who` `/write` `/ws` `/xplevelbg`


## Exemplos

```
/screen https://exemplo.com/video        transmite na call
/screen fast https://exemplo.com/video   modo progressivo (pode usar 360p)
/screen photo https://exemplo.com/a.jpg 45
/screen seek 01:30 · /screen forward 10 · /screen next · /screen stop
/play nome da música                      fila na call de voz
/delc 7m · /delc off · /delc status       apagar mídia
/types photo video sticker animation
/antidelete 123456789 on
/news 5m-10m · /quiz 10m random · /f 1h · /videonews 30m
```

O texto completo de ajuda que o bot envia está em `MEMBER_HELP` e `ADMIN_HELP`, em `bot/handlers.py`.
