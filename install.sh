#!/usr/bin/env bash
# Agent skills kit: the skills under skills/ (list and wiring in kit.py SKILLS).
#
#   ./install.sh                          status only: what is installed, what differs, what --apply would do
#   ./install.sh --apply                  install what is missing; never touches a differing copy
#   ./install.sh --apply --replace NAME   also replace NAME's differing copy (old copy -> ~/.agents/skills-backup/); NAME may be "all"
#   ./install.sh --only NAME ...          restrict to some skills
#   ./install.sh stage [NAME ...]         copy THIS Mac's installed skills into the kit (the Mac with the good copy)
#
# Details: README.md next to this file, and `./install.sh --help`.
set -euo pipefail
KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Find a real Python 3.8+ (macOS `python3` can be the Xcode stub). Override with KIT_PYTHON=/path/to/python3.
# The interpreter chosen here is also the one the installed hooks will run with.
for cand in "${KIT_PYTHON:-}" python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 \
            "$HOME/miniforge3/bin/python3" "$HOME/miniconda/bin/python3" "$HOME/miniconda3/bin/python3" /usr/bin/python3; do
  [ -n "$cand" ] || continue
  py="$(command -v "$cand" 2>/dev/null || true)"; [ -n "$py" ] || continue
  if "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
    exec "$py" "$KIT_DIR/kit.py" "$@"
  fi
done
echo "No usable Python 3.8+ found; install one (xcode-select --install, or brew install python) or set KIT_PYTHON." >&2
exit 1
