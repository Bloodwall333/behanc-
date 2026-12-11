# Changelog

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
