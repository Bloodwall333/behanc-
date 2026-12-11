#!/usr/bin/env python3
"""Update local token and welcome photo configuration without logging the secret."""
from getpass import getpass
from pathlib import Path
import os
import re
from dotenv import dotenv_values

root = Path(__file__).resolve().parent.parent
path = root / ".env"
values = dict(dotenv_values(path if path.exists() else root / ".env.example"))
while True:
    token = getpass("Token do BotFather (oculto; Enter mantém o atual): ").strip() or values.get("BOT_TOKEN", "")
    if token and re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{25,}", token):
        break
    print("Token inválido. Copie o token fornecido pelo BotFather.")
values["BOT_TOKEN"] = token
values["WELCOME_PHOTO"] = input(f"Foto de abertura [{values.get('WELCOME_PHOTO') or 'assets/welcome.jpg'}]: ").strip() or values.get("WELCOME_PHOTO") or "assets/welcome.jpg"
values = {key: value for key, value in values.items() if key in ("BOT_TOKEN", "WELCOME_PHOTO", "DATA_DIR", "LOG_DIR", "MYMEMORY_EMAIL", "LIBRETRANSLATE_URL", "LIBRETRANSLATE_API_KEY", "PEXELS_API_KEY", "VIDEO_MAX_MB", "VIDEO_CLIP_SECONDS")}
os.umask(0o077)
new = path.with_suffix(".tmp")
with new.open("w", encoding="utf-8") as stream:
    for key, value in values.items():
        if value is None:
            continue
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        stream.write(f'{key}="{escaped}"\n')
new.chmod(0o600)
new.replace(path)
print("Configuração salva. Token oculto. Execute bash start.sh.")
