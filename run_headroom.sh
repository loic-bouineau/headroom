#!/bin/bash
# Headroom launcher
# Runs monitor.py from this script's own folder. Optional settings in .env:
#   HEADROOM_PYTHON=/path/to/python   (default: python3 found in PATH)
#   HEADROOM_LANG=fr                  (default: en)

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

env_value() {
    # Reads KEY=value from .env (quotes removed); empty if missing
    [ -f "$DIR/.env" ] || return 0
    grep -E "^[[:space:]]*$1=" "$DIR/.env" | tail -n 1 | cut -d= -f2- | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

PY="${HEADROOM_PYTHON:-$(env_value HEADROOM_PYTHON)}"
PY="${PY:-$(command -v python3)}"
LANG_CODE="${HEADROOM_LANG:-$(env_value HEADROOM_LANG)}"

if [ "$LANG_CODE" = "fr" ]; then
    T_START="🚀 Démarrage de Headroom"; T_DIR="📁 Dossier"; T_TIME="⏰ Heure   "
    T_NOPY="❌ ERREUR : Python introuvable (règle HEADROOM_PYTHON dans .env)"; T_STOP="🛑 Headroom est arrêté."
else
    T_START="🚀 Starting Headroom"; T_DIR="📁 Folder"; T_TIME="⏰ Time    "
    T_NOPY="❌ ERROR: Python not found (set HEADROOM_PYTHON in .env)"; T_STOP="🛑 Headroom stopped."
fi

echo "-------------------------------------------------------"
echo "$T_START"
echo "$T_DIR : $DIR"
echo "🐍 Python  : $PY"
echo "$T_TIME : $(date +'%H:%M:%S')"
echo "-------------------------------------------------------"

if [ -z "$PY" ] || ! command -v "$PY" >/dev/null 2>&1; then
    echo "$T_NOPY"
    exit 1
fi

cd "$DIR" || exit 1
"$PY" monitor.py

echo ""
echo "$T_STOP"
echo "-------------------------------------------------------"
