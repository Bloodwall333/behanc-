# Changelog

## 8.2 · permissões de staff, /cw e /qw

- Causa do "/m pede staff" para quem recebeu /g mute: uma trava antiga barrava quem tem a tag de reputação (admin só no nome) antes de a permissão ser lida. Corrigido, inclusive nos botões; botões de jogos, quiz e /screen também voltaram para essas pessoas.
- Uma regra só decide quem pode moderar (bot/moderation_rights.py), usada pelos comandos, pelos botões e pela trava de banimento. /k era recusado para todo mundo, até para o dono; agora vale para o dono, o criador, admins com "banir usuários" e quem recebeu /g ban. /g mute nunca libera banimento.
- /g aceita mute, ban, warn, delete e staff (todos), em qualquer ordem e vários de uma vez. /warn, /unwarn e /warnings valem para quem recebeu a permissão. /ung vale na hora.
- Novos: /mute, /ban (iguais a /m e /k), /unmute, /unban e /kick. A recusa diz qual permissão falta e como o dono dá.
- Admin do Telegram sem "banir usuários" (por exemplo os de /adm e de reputação) não silencia mais pelo bot sem /g mute.
- /qw: os votos dos quizzes eram descartados antes de contar; agora contam. Votos antigos não voltam.
- /cw: o tempo conta para todos na chamada, mesmo com o bot fora dela. /cw top e /qw top mostram o ranking do grupo. Sem dados, o bot diz isso em vez de desenhar zeros.

## 8.1 · música e chamada

- /play com link: título e autor vêm do oEmbed (um pedido pequeno) e o download começa direto, sem abrir um yt-dlp só para ler dados. Aceita youtu.be com ?si=, m./music., shorts, live, embed, http://, sem https, link no meio do texto, on.soundcloud.com e links privados do SoundCloud. A duração vem do arquivo.
- Download retomável em internet instável: continua de onde parou, espera entre tentativas, nunca deixa buraco na música; o prazo voltou de 90 s para 180 s. A próxima música é baixada devagar, com uma conexão, enquanto outra toca.
- Queda da conexão da chamada agora é percebida: o bot volta para a call e retoma a música no mesmo ponto, quantas vezes for preciso. O /screen volta sem reiniciar o motor de voz.
- Motor MTProto: sem as duas consultas ao GitHub na partida, aperto de mão com 15 s em vez de 2 s, consultas de status não travam nem derrubam mais play, pause e skip.
- Enquanto há música ou vídeo, os outros processos do bot cedem a CPU.

## 8.0 (branch behanc-8)

- /help volta a ser uma página do Telegraph (índice por categoria, montado da tabela única bot/ui/commands.py). No chat: uma linha curta, prévia com visualização instantânea e botão "open". A página só é republicada quando a tabela ou a capa mudam; a lista solta só aparece se o Telegraph falhar.
- Xadrez: sons de volta (mover, capturar, xeque, roque, promoção e fim de jogo), cada lance com o som certo; botão Sound/Muted salvo no aparelho. Tabuleiro de ponta a ponta, deslize das peças mais suave, nota (rating) em pílula ao lado do nome, pontos de lance legal mais visíveis.
- Textos: /queue e /nowplaying no estilo da casa (tocando agora, próximas, tempo total); confirmação do /stop sem português ("stop the music and clear the queue?"); /pause, /resume, /volume, /playtime, /remove, /reppolicy e erros da busca do /play em minúsculas e curtos; /welcomecheck sem linhas em português.

## 8.0

- Novo design em todas as imagens: fundo vinho, pílulas de vidro, trilho com destaque brilhante, fonte Inter embutida (assets/fonts). Kit único em bot/ui (kit.py, cards.py); rankings, top 3, membro, subida de nível, perfil, ship, citação, filosofia, quiz, atividade, chamadas, mensagens do dia, integridade, hub e boas-vindas refeitos.
- Removidos: foto nua padrão do /philosophy, foto real embutida no /w, cópia da tela de perfil do Telegram no /profile, marca "ville", renders mortos.
- Página de música no Telegraph removida: a música só toca.
- Console: olho ASCII removido; log simples linha por linha (cerca de 12x menos CPU).

## 7.7

- /play não para mais a música atual: o pedido entra na fila (só playlists automáticas em andamento são encerradas). Antes, todo /play com nome deixava a call muda durante busca, download e entrada.
- A fila não trava mais esperando quem pediu entrar na call; a checagem de presença passou de 9 s para 30 s.
- Busca e download rápidos: busca respeita o prazo pedido (sem a regravação para 65 s), sem terceira tentativa, download 90 s com fragmentos paralelos. Buscas de pessoas diferentes não esperam mais uma pela outra (fim da trava por grupo e do intervalo de 4 s).
- Um só pré-download da próxima música (eram dois baixando a mesma coisa e roubando CPU do ffmpeg), com prazo de 60 s.
- Áudio: /skip não pausa mais a faixa antiga (o estado pausado podia vazar como mudo na próxima). Fim precoce repetido pula para a próxima em vez de ficar em silêncio. Sem as duas decodificações extras de ffmpeg antes de cada faixa.
- Voz (MTProto): o acesso ao grupo fica salvo entre inícios, sem varrer 600 conversas. Contador de reinícios zera a cada boot e espera bem menos (5 s em vez de 30 s; teto 60 s em vez de 15 min). Sem reciclar o worker por sondagem inconclusiva. A música espera o worker terminar de subir (até 180 s) em vez de desistir em 32 s.
- Importação do Pyrogram para envios grandes saiu do loop principal (o bot congelava).
- Moderação viva de novo: anti-link, guarda de mídia com legenda, respostas do quiz, AFK e menções voltam a receber texto comum. Comandos sem barra continuam desligados (BEHANC_PLAIN_COMMANDS=1 liga).
- Faxina no boot: pastas temporárias de música, tela, links e downloads, rascunhos no /tmp, travas velhas, contador de reinícios da voz e logs que só cresciam. Bancos, sessões, .env e estado ficam.
- Olho do console a 6 quadros por segundo (era 10).
- Agendador de conteúdo consulta o banco a cada 5 s (era 1 s).
- Outra cópia com o mesmo token não derruba mais o Behanc: no conflito ele segura o polling e volta a puxar em segundos, cortando a outra (uma cópia antiga do Behanc sai sozinha a cada conflito). Aviso ao admin no máximo a cada 10 min.
- `setMyName` só quando o nome muda (chamar a cada boot rendeu bloqueio de 6 h).
- Removido: OSINT (/dork e variantes, /research, /sherlock, /domain, /synth) e o remendo morto music_fast_v617.

## 7.6.1

- Olho torto/rasgado no Termux: quadros grandes chegavam em pedaços e o Termux desenhava metade velha, metade nova. Quadros agora 3 a 5 vezes menores (fundo sem pulso, íris em anéis lisos, branco do olho iluminado pelo centro, piscada barata), e cada quadro vai entre marcadores de saída sincronizada (DEC 2026).
- Metade da CPU da tela: células do olho pré-calculadas, diff por lista de mudanças.
- Cura de tela: uma linha por quadro.
- Tarefas agendadas nunca rodavam: faltava o `job-queue` do python-telegram-bot. Sem ele, a faxina de hora em hora, o check de saúde de 5 em 5 minutos e o aquecimento do xadrez ficavam desligados em silêncio. Instalado.

## 7.6

- Console: olho gigante de caracteres (cores medidas do vídeo de referência), olhar, piscada, pulso do fundo, gotas. Ajustado ao tablet deitado. Log em lugares aleatórios, montando e sumindo; sem barra de status.
- Redesenho só das células que mudaram, com cura contínua (2 linhas por quadro). Cada linha começa com posicionamento próprio: com autowrap desligado, uma sequência que atravessava o fim da linha deixava a linha seguinte sem desenho (olho em faixas no Termux).
- Fundo preto explícito (e OSC 11), negrito, cores calibradas por região contra o vídeo; pupila 0,29 da íris; olhar, piscadas e pulso medidos no vídeo.
- `bin/behanc`: só Ctrl+C (código 130) ou `behanc stop` (arquivo `logs/.stop`) encerram; saída 0 não pedida religa. Código 137 avisa sobre o Android.
- `bin/termux-behanc`: atalho do Termux que religa o Ubuntu se ele cair.
- `install.sh` para o bot e o lançador antes de trocar o código.

## 7.4

- Travadas de 1,5 s no bot inteiro: a biblioteca HTTP tentava importar um pacote ausente (`sniffio`) a cada chamada ao Telegram e varria o disco toda vez. Corrigido (pacote instalado + proteção no código).
- `/screen` no modo auto passa a transmitir em 480p (antes 720p, que satura a CPU do tablet). `SCREEN_AUTO_PROFILE=quality` volta para 720p.
- `/screen` não manda mais quadros que o vídeo não tem: filme a 24 fps vai a 24, não 30.
- Durante a transmissão, qualquer outro processo que o bot abrir (FFmpeg, yt-dlp, Whisper) roda com prioridade baixa. A tela fica com a CPU.
- iPhone que já estava na call: 4 s depois do vídeo começar, o bot reanuncia a trilha de vídeo (pausa de 0,3 s) para o app passar a mostrar a tela sem sair e voltar.
- Alertas de lentidão nos primeiros 90 s depois de ligar não viram mais relatório.

## 7.3

- O bot não desiste mais: antes, 4 quedas em 10 minutos (Wi-Fi caindo de madrugada, por exemplo) faziam o `behanc` sair de vez. Agora religa para sempre, com espera crescente até 60 s. Cada parada fica em `logs/launcher.log`.
- Fechar a janela do Termux não derruba mais o bot. O atalho do Termux segura o tablet acordado (`termux-wake-lock`).
- `/w`: a foto agora cobre o círculo inteiro da arte, centralizada, com um anel fino na cor do ranking (ouro, prata, bronze).
- Mensagens: o título sai em negrito e as dicas de uso em itálico, no estilo Perks.
- Depois de instalar com sucesso, o instalador apaga os zips e pastas antigas do Behanc na Download, os backups de código mais antigos (fica só o último) e o bot antigo `/root/media_guard_v4_6`, se os dados dele já estiverem no novo. Só nomes exatos do Behanc; nada mais é tocado. `BEHANC_KEEP_OLD=1` desliga isso.

## 7.2

- Os relatórios de erro chegavam sem a causa ("Exception type: not present") e com o traceback cortado antes da linha que importa. O filtro de log apagava a exceção do registro para todos os outros destinos. Agora o relatório traz tipo e detalhe da exceção, e o `bot.log` guarda o traceback inteiro, com segredos ocultos.
- `/screen` com link indisponível (privado, removido, bloqueado, tempo esgotado) deixa de ser registrado como bug do bot: vira aviso com o motivo.
- Novo `behanc erro`.

## 7.1

- Console novo: boneco grande, de perfil, andando no lugar no centro da tela, feito de caracteres de código que escorrem pelo corpo. Sem linha divisória. Abaixo dele o nome, o status e o log, que ocupa o resto da tela.
- Cards com nomes em emoji, chinês, japonês, árabe e símbolos (🔥 李 ✧ ♡) saíam com quadradinhos □ no tablet. Agora cada letra usa uma fonte que a tem.
- `/w` com menos de 10 membros mostrava um membro fantasma da arte de fundo nas linhas vazias. Agora as linhas vazias ficam limpas.
- Fotos de perfil, `getFile` e downloads de avatar ficam em cache: o mesmo ranking gerado de novo não baixa tudo outra vez.
- O comando é só `behanc` (o script fica em `bin/behanc`).

## 7

- Pacote de 188 MB para cerca de 30 MB: 100 pastas de backup, 161 locks de instalador, 56 módulos mortos e imagens duplicadas removidos.
- `getChatMember` com cache curto e invalidação automática: um comando de admin fazia 3 a 4 consultas seguidas ao Telegram, agora faz 1.
- Sessão MTProto de uploads grandes reaproveitada (sem novo login a cada envio).
- TgCrypto e uvloop instalados quando a plataforma permite.
- Boneco desenhado em pixels, 12 quadros, vira de lado nas bordas; o log ocupa o resto da tela.
- `/dcover` rodava duas ações ao mesmo tempo: agora é só a capa do `/d`. O logo dos cartões `/f` foi para `/flogo`.
- `MEDIAGUARD_DROP_PENDING_UPDATES` voltou a funcionar; desligamento fecha cada parte uma vez só.
- Texto enviado no estilo da casa: `QUIZ | MATÉRIAS` vira `Quiz · matérias`.

Ajustes novos ficam no fim do `.env.example`.
