#!/bin/sh
# Resolve the bundled CLI and its database from the skill directory.
set -eu
cd "$(dirname "$0")/scripts"
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python -m experience_skill_cli.cli search-experiences "$@"
fi
exec uv run experience-skill search-experiences "$@"
