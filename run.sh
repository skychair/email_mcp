#!/usr/bin/env bash
# Launch email_mcp inside its virtual environment.
#
# First run: creates .venv, installs requirements.txt and Playwright's Chromium.
# Later runs: reinstalls dependencies only when requirements.txt changes.
# Any arguments are passed through, e.g. ./run.sh --headless
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

VENV_DIR="${VENV_DIR:-.venv}"
PYTHON="${PYTHON:-python3}"
STAMP="$VENV_DIR/.requirements.sha256"

if [ ! -d "$VENV_DIR" ]; then
    echo "Creating virtual environment in $VENV_DIR ..."
    "$PYTHON" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

req_hash="$(python -c 'import hashlib,sys; print(hashlib.sha256(open("requirements.txt","rb").read()).hexdigest())')"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$req_hash" ]; then
    echo "Installing dependencies ..."
    python -m pip install --upgrade pip >/dev/null
    python -m pip install -r requirements.txt
    echo "Installing Playwright Chromium ..."
    python -m playwright install chromium
    echo "$req_hash" > "$STAMP"
fi

if [ ! -f exports ]; then
    echo "No 'exports' file found. Create one from the template and fill in your OAuth client ids:" >&2
    echo "    cp exports.example exports" >&2
    exit 1
fi

exec python -m email_mcp "$@"
