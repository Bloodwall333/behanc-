# Segurança

## O que nunca vai para o repositório

- `.env` (token do bot, API ID/hash, sessão MTProto, chaves de API)
- `*.session`, `*.session-journal`, `data/voice_session_secret.txt`
- Bancos `*.sqlite3` e todo o conteúdo de `data/` e `logs/`

Se um token vazar, revogue na hora: no @BotFather use `/revoke`. Para sessões MTProto, encerre em Configurações › Dispositivos no Telegram e gere outra com `scripts/voice_session.py`.

## Proteções no código

- `bot/errors.py`: `RedactFilter` remove tokens e segredos de todos os logs e relatórios.
- `bot/web.py`: só HTTPS público, com bloqueio de endereços privados ou locais, redirecionamentos validados e limites de tamanho e tempo.
- Comandos de administração conferem o status de admin no Telegram (com cache curto); os de dono conferem `OWNER_ID`.
- Rate limit por usuário em todos os handlers (`protected`).

## Reportar uma vulnerabilidade

Não abra issue pública com detalhes exploráveis. Fale direto com o mantenedor pelo Telegram.
