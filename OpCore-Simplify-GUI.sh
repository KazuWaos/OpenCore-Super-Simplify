#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if command -v python3 >/dev/null 2>&1; then
    PY=python3
elif command -v python >/dev/null 2>&1; then
    PY=python
else
    echo "Python 3 no encontrado. Instalalo con tu gestor de paquetes (ej: sudo apt install python3 python3-tk)."
    exit 1
fi

# Check tkinter availability
if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "Tkinter no está disponible para $PY."
    echo "Instálalo (ej: sudo apt install python3-tk) y vuelve a intentar."
    exit 1
fi

exec "$PY" "OpCore-Simplify-GUI.py" "$@"
