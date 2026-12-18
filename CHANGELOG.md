# Changelog

## 7.6.2

- `/cf` com moeda nova: moeda 3D de metal de verdade (borda serrilhada, aro chanfrado, relevo, brilho que corre pela face). Cara em ouro com o olho do Behanc e íris de esmalte vinho; coroa em prata com uma coroa e joias vinho. Escrito BEHANC e HEADS/TAILS no aro.
- Giro novo: a moeda vira no próprio eixo com perspectiva e desfoque de movimento, cresce um pouco na direção da tela e assenta com uma balançadinha. Fica centrada, não sobe mais.
- Continua sendo sticker de vídeo (512 px, 30 fps, 2,5 s, menos de 256 KB), enviado uma vez e reaproveitado pelo `file_id`: custo zero no tablet. O cache antigo se renova sozinho (hash mudou).
- `scripts/render_coin.py` gera as moedas (só no PC de desenvolvimento).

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
