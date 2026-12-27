#!/bin/bash
# macOS launcher for the assistant
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

find_python() {
  local cand
  for cand in \
    "/Library/Frameworks/Python.framework/Versions/3.15/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.10/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.9/bin/python3" \
    "$(command -v python3 2>/dev/null)"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
      if "$cand" -c "import tkinter" >/dev/null 2>&1; then
        printf '%s\n' "$cand"
        return 0
      fi
    fi
  done
  return 1
}

PY="$(find_python || true)"
if [ -z "$PY" ]; then
  # No usable Python 3 with Tkinter: download and install the official build.
  TMPD="$(mktemp -d /tmp/ocs_python_bootstrap.XXXXXX)"
  RC=1
  if [ -n "$TMPD" ]; then
    PKG="$TMPD/python-installer.pkg"
    /usr/bin/osascript -l JavaScript "$DIR/Scripts/install_python_macos.js" \
      "https://www.python.org/ftp/python/3.14.6/python-3.14.6-macos11.pkg" \
      "$PKG" install >/tmp/ocs_python_bootstrap.log 2>&1
    RC=$?
    rm -rf "$TMPD"
  fi
  PY="$(find_python || true)"
  if [ "$RC" -ne 0 ] || [ -z "$PY" ]; then
    /usr/bin/osascript -e 'display alert "No se pudo instalar Python" message "No se pudo descargar o instalar Python automáticamente. Revisa tu conexión a internet o instálalo desde https://www.python.org/downloads/macos/."' >/dev/null 2>&1
    exit 1
  fi
  # The python.org macOS build needs a CA bundle to verify HTTPS downloads.
  "$PY" -m pip install --user --quiet --disable-pip-version-check --upgrade certifi >/dev/null 2>&1 || true
fi

# Launch GUI (no terminal interaction needed)
"$PY" OpCore-Simplify-GUI.py "$@" >/tmp/ocs_gui.log 2>&1 &
disown
# Close terminal window if launched by double-click
osascript -e 'tell application "Terminal" to close front window' >/dev/null 2>&1 &
exit 0
