#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
python -B -m src.experiments.prepare_susvibes_main "$@"
