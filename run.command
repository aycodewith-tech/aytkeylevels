#!/bin/bash
set -e
cd -- "$(dirname -- "$0")"
for bin in .venv/bin/python /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  if command -v "$bin" >/dev/null 2>&1 && "$bin" -c 'import mcp, webview' >/dev/null 2>&1; then
    exec "$bin" app.py "$@"
  fi
done
printf 'Python with pywebview and MCP not found. See README.md for setup.\n' >&2
exit 1
