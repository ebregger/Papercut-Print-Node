#!/data/data/com.termux/files/usr/bin/bash
set -eu
project_dir="$(dirname "$0")/.."
exec "$project_dir/.venv/bin/python" "$project_dir/src/relay_ipp_job.py" "$@"
