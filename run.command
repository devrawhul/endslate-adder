#!/bin/zsh
# Double-click this file to launch Reel Finisher.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v python3 >/dev/null; then
  echo "Python 3 is not installed. Install it from https://www.python.org/downloads/"
  read "k?Press Return to close…"
  exit 1
fi
python3 reel_finisher.py
