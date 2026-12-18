#!/usr/bin/env bash
# Behanc installer for Ubuntu (proot-distro on Termux) or any Debian/Ubuntu.
#
#   bash install.sh                 install or update into /root/behanc
#   BEHANC_HOME=/x bash install.sh  install somewhere else
#   BEHANC_OLD=/y  bash install.sh  migrate .env + data from an older install
#                                   (default: /root/media_guard_v4_6)
#
# Never deletes data, .env, MTProto sessions or the database. An update keeps
# them in place and only swaps the code; a first install copies them from the
# old installation, which stays untouched as a backup.
set -Eeuo pipefail

SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
DEST="${BEHANC_HOME:-/root/behanc}"
OLD="${BEHANC_OLD:-/root/media_guard_v4_6}"
W=$'\033[97m'; R=$'\033[1;91m'; N=$'\033[0m'
say()  { printf '%s›  %s%s\n' "$W" "$*" "$N"; }
fail() { printf '%s✕  %s%s\n' "$R" "$*" "$N" >&2; exit 1; }
trap 'fail "Instalação interrompida na linha $LINENO · nada foi apagado"' ERR

[[ -f "$SRC/bot/__main__.py" && -f "$SRC/behanc/__main__.py" ]] || fail "Rode este script de dentro da pasta extraída do zip"
DEST="$(readlink -m -- "$DEST")"

# Things that belong to the user, never to a release.
KEEP=(.env data logs .venv .tools node_modules .dw_env video_catalog.json research_options.json
      .behanc_style_62879 .behanc_style_62880 .behanc_consolidated .behanc_health89 .behanc_ops86
      .behanc_maintenance_62948 .mg_music_audio_cache_62828)

# ---------------------------------------------------------------------------
say "Behanc · instalação em $DEST"
if command -v apt-get >/dev/null 2>&1 && [[ $(id -u) -eq 0 ]]; then
  need=()
  command -v python3 >/dev/null || need+=(python3)
  python3 -c 'import venv, ensurepip' 2>/dev/null || need+=(python3-venv python3-pip)
  command -v ffmpeg  >/dev/null || need+=(ffmpeg)
  command -v unzip   >/dev/null || need+=(unzip)
  [[ -f /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf ]] || need+=(fonts-dejavu-core)
  dpkg -s python3-dev     >/dev/null 2>&1 || need+=(python3-dev)
  # Arabic/Hebrew shaping in the image cards (Pillow loads these at runtime).
  dpkg -s libfribidi0 >/dev/null 2>&1 || need+=(libfribidi0)
  dpkg -s libraqm0    >/dev/null 2>&1 || need+=(libraqm0)
  dpkg -s build-essential >/dev/null 2>&1 || need+=(build-essential)
  if (( ${#need[@]} )); then
    say "Pacotes do sistema · ${need[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}" >/dev/null
  fi
fi
python3 - <<'PY' || fail "Python 3.11 ou mais novo é necessário (Ubuntu 24.04 já vem com 3.12)"
import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)
PY
command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || fail "FFmpeg ausente · apt-get install ffmpeg"

# ---------------------------------------------------------------------------
# Code: copy the release, keep everything in KEEP.
mkdir -p "$DEST"
# A running bot must stop first: bash reads its launcher while it runs, and
# overwriting that file mid-run breaks it.
if pgrep -f -- "-m behanc" >/dev/null 2>&1; then
  say "Parando o Behanc em execução"
  mkdir -p "$DEST/logs" && : > "$DEST/logs/.stop"
  pkill -TERM -f -- "bin/behanc" 2>/dev/null || true   # the launcher, so it does not restart it
  pkill -TERM -f -- "-m behanc" 2>/dev/null || true
  for _ in $(seq 1 30); do pgrep -f -- "-m behanc" >/dev/null 2>&1 || break; sleep 1; done
  pkill -KILL -f -- "-m behanc" 2>/dev/null || true
fi
if [[ -f "$DEST/bot/__main__.py" ]]; then
  stamp="$(date +%Y%m%d_%H%M%S)"
  backup="$(dirname "$DEST")/behanc_code_backup_$stamp.tar.gz"
  say "Atualização · backup do código anterior em $backup"
  tar -czf "$backup" -C "$DEST" --exclude=./data --exclude=./logs --exclude=./.venv --exclude=./.tools \
      --exclude=./node_modules --exclude=./.dw_env --exclude=./.env . 2>/dev/null || true
fi
if [[ "$SRC" != "$DEST" ]]; then
  shopt -s dotglob nullglob
  for item in "$DEST"/*; do
    name="$(basename "$item")"
    keep=0; for k in "${KEEP[@]}"; do [[ "$name" == "$k" ]] && keep=1; done
    (( keep )) || rm -rf -- "$item"
  done
  for item in "$SRC"/*; do
    name="$(basename "$item")"
    keep=0; for k in "${KEEP[@]}"; do [[ "$name" == "$k" ]] && keep=1; done
    (( keep )) && [[ -e "$DEST/$name" ]] && continue
    cp -a -- "$item" "$DEST/"
  done
  shopt -u dotglob nullglob
fi
chmod 700 "$DEST"
cd "$DEST"
find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true

# ---------------------------------------------------------------------------
# First install: bring .env, data and tools over from the old bot.
if [[ ! -f .env ]]; then
  if [[ -f "$OLD/.env" ]]; then
    say "Migrando .env, dados e ferramentas de $OLD"
    python3 - "$OLD" <<'PY' || fail "O bot antigo ainda está rodando · pare ele (Ctrl+C) e rode o instalador de novo"
import fcntl, pathlib, sys
for lock in [*pathlib.Path(sys.argv[1]).glob('bot.lock'), *pathlib.Path(sys.argv[1]).glob('*/bot.lock')]:
    with lock.open('a') as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(1)
PY
    cp -p "$OLD/.env" .env
    old_data="$(python3 - "$OLD" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1]); val = ''
for line in (root / '.env').read_text(errors='replace').splitlines():
    if line.strip().startswith('DATA_DIR='):
        val = line.split('=', 1)[1].strip().strip('"').strip("'")
p = pathlib.Path(val).expanduser() if val else root / 'data'
print((p if p.is_absolute() else root / p).resolve())
PY
)"
    case "$old_data" in
      "$OLD"/*|"$OLD")
        [[ -d "$old_data" ]] || fail "Pasta de dados antiga não encontrada: $old_data"
        rel="${old_data#"$OLD"/}"
        mkdir -p "$DEST/$rel"
        cp -a "$old_data"/. "$DEST/$rel"/
        # Point DATA_DIR at the copy (relative paths need no change).
        sed -i "s#^DATA_DIR=.*#DATA_DIR=$DEST/$rel#" .env ;;
      *) say "DATA_DIR fica onde está · $old_data" ;;
    esac
    sed -i "s#^LOG_DIR=$OLD#LOG_DIR=$DEST#" .env
    for k in .tools .behanc_style_62879 .behanc_style_62880 .behanc_consolidated .behanc_health89 \
             .behanc_ops86 video_catalog.json research_options.json; do
      [[ -e "$OLD/$k" && ! -e "$DEST/$k" ]] && cp -a "$OLD/$k" "$DEST/$k"
    done
  else
    cp .env.example .env
    say "Nenhuma instalação antiga encontrada · .env novo criado, preencha o BOT_TOKEN"
  fi
fi
chmod 600 .env
mkdir -p logs data


# ---------------------------------------------------------------------------
# After a good install, leave only the running Behanc: old zips in Download,
# extracted packages, older code backups and the pre-7 installation.
# Exact names only: a folder such as "Behance" (Adobe) is never touched.
# BEHANC_KEEP_OLD=1 skips all of this.
cleanup_old() {
  [[ "${BEHANC_KEEP_OLD:-0}" == 1 ]] && return 0
  local removed=0 d f
  for d in /sdcard/Download /storage/emulated/0/Download /root; do
    [[ -d "$d" ]] || continue
    while IFS= read -r -d '' f; do rm -rf -- "$f" && removed=$((removed + 1)); done < <(
      find "$d" -maxdepth 1 \( -name 'behanc.zip' -o -name 'behancV[0-9]*.zip' -o -name 'behanc_v[0-9]*.zip' \
        -o -name 'BEHANC_*.zip' -o -name 'media_guard*.zip' -o -name 'BEHANC_*' -o -name 'media_guard_v[0-9]*_pkg' \) -print0 2>/dev/null)
  done
  # Keep only the newest code backup, for a rollback.
  ls -1t "$(dirname "$DEST")"/behanc_code_backup_*.tar.gz 2>/dev/null | tail -n +2 | while read -r f; do rm -f -- "$f"; done
  # The pre-7 bot, only once its data clearly lives here and nothing uses it.
  if [[ -d "$OLD" && "$OLD" != "$DEST" && -f "$DEST/.env" ]] && ! grep -q "^DATA_DIR=$OLD" "$DEST/.env" \
     && ! pgrep -f "$OLD" >/dev/null 2>&1 \
     && "$DEST/.venv/bin/python" - "$DEST" <<'PY'
import os, sqlite3, sys, pathlib
root = pathlib.Path(sys.argv[1]); data = root / 'data'
for line in (root / '.env').read_text(errors='replace').splitlines():
    if line.startswith('DATA_DIR='):
        value = line.split('=', 1)[1].strip().strip('"').strip("'")
        data = pathlib.Path(value) if os.path.isabs(value) else root / value
db = data / 'bot.db'
con = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)
ok = con.execute('PRAGMA quick_check(1)').fetchone()[0] == 'ok'
raise SystemExit(0 if ok else 1)
PY
  then
    # Paths in .env that still point at the old folder move to the new one.
    sed -i "s#$OLD/#$DEST/#g" "$DEST/.env"
    rm -rf -- "$OLD" && removed=$((removed + 1))
    rm -rf -- "$HOME/.local/share/behanc/runtimes" 2>/dev/null || true
  fi
  # The package this script ran from goes last (bash already has it open).
  [[ "$SRC" == /root/behanc_pkg/* ]] && rm -rf -- /root/behanc_pkg
  (( removed )) && say "Arquivos antigos do Behanc removidos · $removed itens"
  return 0
}

# ---------------------------------------------------------------------------
# Python environment.
if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' 2>/dev/null; then
  rm -rf .venv
  say "Criando ambiente Python"
  python3 -m venv .venv
fi
PIP=(.venv/bin/python -m pip install -q --disable-pip-version-check)
"${PIP[@]}" --upgrade pip wheel setuptools >/dev/null
say "Instalando dependências (pode levar alguns minutos na primeira vez)"
"${PIP[@]}" -r requirements-vps.txt
# Accelerators: optional, never block the install.
say "Acelerando · uvloop e TgCrypto (MTProto)"
"${PIP[@]}" uvloop >/dev/null 2>&1 || say "uvloop indisponível nesta plataforma · seguindo sem ele"
if ! .venv/bin/python -c 'import tgcrypto' 2>/dev/null; then
  "${PIP[@]}" TgCrypto-pyrofork >/dev/null 2>&1 || "${PIP[@]}" tgcrypto >/dev/null 2>&1 \
    || say "TgCrypto não compilou · MTProto funciona, só que mais lento"
fi
.venv/bin/python -m pip check >/dev/null || say "pip check apontou conflitos · veja: .venv/bin/python -m pip check"

# Optional isolated downloader, only if it existed before.
if [[ -d "$OLD/.dw_env" && ! -x .dw_env/bin/python ]]; then
  say "Recriando downloader isolado"
  python3 -m venv .dw_env && .dw_env/bin/python -m pip install -q -r requirements-dw.txt || say "Downloader isolado não instalado"
fi
# Optional MEGA bridge.
if command -v npm >/dev/null 2>&1 && [[ -f package-lock.json ]]; then
  npm ci --omit=dev --no-audit --no-fund --ignore-scripts >/dev/null 2>&1 || say "Ponte MEGA não instalada"
fi

# ---------------------------------------------------------------------------
chmod +x bin/behanc bin/termux-behanc

# Chess needs a free Cloudflare quick tunnel; fetch cloudflared once if missing.
if [[ ! -x "$DEST/.tools/cloudflared" ]] && ! command -v cloudflared >/dev/null 2>&1; then
  case "$(uname -m)" in aarch64|arm64) cf=arm64 ;; armv7l|armv8l) cf=arm ;; x86_64) cf=amd64 ;; *) cf= ;; esac
  if [[ -n "$cf" ]]; then
    mkdir -p "$DEST/.tools"
    if "$DEST/.venv/bin/python" -c "import urllib.request,sys;urllib.request.urlretrieve('https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-'+sys.argv[1],sys.argv[2])" "$cf" "$DEST/.tools/cloudflared.part"; then
      mv -f "$DEST/.tools/cloudflared.part" "$DEST/.tools/cloudflared" && chmod +x "$DEST/.tools/cloudflared"
    else
      rm -f "$DEST/.tools/cloudflared.part"; printf '›  cloudflared not downloaded · chess stays offline\n'
    fi
  fi
fi
ln -sf "$DEST/bin/behanc" /usr/local/bin/behanc 2>/dev/null || true
say "Verificação offline"
trap - ERR
if .venv/bin/python -m behanc --check; then
  cleanup_old
  say "Pronto · para ligar: behanc"
else
  code=$?
  printf '%s✕  A verificação falhou (código %s) · corrija o item acima e rode: behanc check%s\n' "$R" "$code" "$N" >&2
  exit "$code"
fi
