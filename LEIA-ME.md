# Behanc 7.4

Bot de Telegram do grupo, com voz MTProto, música, tela, quiz, ranking e moderação.

## Instalar ou atualizar (tablet, Termux + Ubuntu)

No **Termux**, uma vez só (cria o atalho `behanc`):

```
printf '#!%s/bin/sh\ntermux-wake-lock 2>/dev/null\nexec proot-distro login ubuntu -- /usr/local/bin/behanc "$@"\n' "$PREFIX" > $PREFIX/bin/behanc && chmod +x $PREFIX/bin/behanc
proot-distro login ubuntu
```

Pare o bot antes (Ctrl+C na tela dele). Com o zip na pasta Download, dentro do **Ubuntu**:

```
cp /sdcard/Download/behancV5.zip /root/ && cd /root && rm -rf behanc_pkg && python3 -m zipfile -e behancV5.zip behanc_pkg && bash behanc_pkg/behanc/install.sh
```

O instalador:

- copia `.env`, banco, sessões e ferramentas do bot antigo (`/root/media_guard_v4_6`), sem mexer nele;
- numa atualização, troca só o código e guarda um backup do código anterior;
- cria o ambiente Python, instala uvloop e TgCrypto (MTProto mais rápido);
- faz a verificação offline e cria o comando `behanc`.

## Usar

| Comando | O que faz |
| --- | --- |
| `behanc` | Limpa a tela, sobe o bot com o boneco e o log ao vivo. Se cair, religa sozinho para sempre (3 s, 6 s... até 60 s) |
| `behanc restart` | Para e liga de novo, com a tela |
| `behanc check` | Verificação offline, sem conectar |
| `behanc logs` | Log completo ao vivo |
| `behanc erro` | Último erro com o traceback inteiro (mande esse para correção) |
| `behanc stop` | Desliga |
| `behanc status` | Rodando ou parado, e as últimas paradas |

No Termux, depois do passo acima, basta digitar `behanc`. Ctrl+C desliga.

## O que mudou na 7.4

- Travadas de 1,5 s no bot inteiro: a biblioteca HTTP tentava importar um pacote ausente (`sniffio`) a cada chamada ao Telegram e varria o disco toda vez. Corrigido (pacote instalado + proteção no código).
- `/screen` no modo auto passa a transmitir em 480p (antes 720p, que satura a CPU do tablet). `SCREEN_AUTO_PROFILE=quality` volta para 720p.
- `/screen` não manda mais quadros que o vídeo não tem: filme a 24 fps vai a 24, não 30.
- Durante a transmissão, qualquer outro processo que o bot abrir (FFmpeg, yt-dlp, Whisper) roda com prioridade baixa. A tela fica com a CPU.
- iPhone que já estava na call: 4 s depois do vídeo começar, o bot reanuncia a trilha de vídeo (pausa de 0,3 s) para o app passar a mostrar a tela sem sair e voltar.
- Alertas de lentidão nos primeiros 90 s depois de ligar não viram mais relatório.

## O que mudou na 7.3

- O bot não desiste mais: antes, 4 quedas em 10 minutos (Wi-Fi caindo de madrugada, por exemplo) faziam o `behanc` sair de vez. Agora religa para sempre, com espera crescente até 60 s. Cada parada fica em `logs/launcher.log`.
- Fechar a janela do Termux não derruba mais o bot. O atalho do Termux segura o tablet acordado (`termux-wake-lock`).
- `/w`: a foto agora cobre o círculo inteiro da arte, centralizada, com um anel fino na cor do ranking (ouro, prata, bronze).
- Mensagens: o título sai em negrito e as dicas de uso em itálico, no estilo Perks.
- Depois de instalar com sucesso, o instalador apaga os zips e pastas antigas do Behanc na Download, os backups de código mais antigos (fica só o último) e o bot antigo `/root/media_guard_v4_6`, se os dados dele já estiverem no novo. Só nomes exatos do Behanc; nada mais é tocado. `BEHANC_KEEP_OLD=1` desliga isso.

## O que mudou na 7.2

- Os relatórios de erro chegavam sem a causa ("Exception type: not present") e com o traceback cortado antes da linha que importa. O filtro de log apagava a exceção do registro para todos os outros destinos. Agora o relatório traz tipo e detalhe da exceção, e o `bot.log` guarda o traceback inteiro, com segredos ocultos.
- `/screen` com link indisponível (privado, removido, bloqueado, tempo esgotado) deixa de ser registrado como bug do bot: vira aviso com o motivo.
- Novo `behanc erro`.

## O que mudou na 7.1

- Console novo: boneco grande, de perfil, andando no lugar no centro da tela, feito de caracteres de código que escorrem pelo corpo. Sem linha divisória. Abaixo dele o nome, o status e o log, que ocupa o resto da tela.
- Cards com nomes em emoji, chinês, japonês, árabe e símbolos (🔥 李 ✧ ♡) saíam com quadradinhos □ no tablet. Agora cada letra usa uma fonte que a tem.
- `/w` com menos de 10 membros mostrava um membro fantasma da arte de fundo nas linhas vazias. Agora as linhas vazias ficam limpas.
- Fotos de perfil, `getFile` e downloads de avatar ficam em cache: o mesmo ranking gerado de novo não baixa tudo outra vez.
- O comando é só `behanc` (o script fica em `bin/behanc`).

## O que mudou na 7

- Pacote de 188 MB para cerca de 30 MB: 100 pastas de backup, 161 locks de instalador, 56 módulos mortos e imagens duplicadas removidos.
- `getChatMember` com cache curto e invalidação automática: um comando de admin fazia 3 a 4 consultas seguidas ao Telegram, agora faz 1.
- Sessão MTProto de uploads grandes reaproveitada (sem novo login a cada envio).
- TgCrypto e uvloop instalados quando a plataforma permite.
- Boneco desenhado em pixels, 12 quadros, vira de lado nas bordas; o log ocupa o resto da tela.
- `/dcover` rodava duas ações ao mesmo tempo: agora é só a capa do `/d`. O logo dos cartões `/f` foi para `/flogo`.
- `MEDIAGUARD_DROP_PENDING_UPDATES` voltou a funcionar; desligamento fecha cada parte uma vez só.
- Texto enviado no estilo da casa: `QUIZ | MATÉRIAS` vira `Quiz · matérias`.

Ajustes novos ficam no fim do `.env.example`.
