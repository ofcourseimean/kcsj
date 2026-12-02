#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
run_dir=data/deepseek_validation/paired_flash

if [[ $# -ne 0 && ( $# -ne 1 || $1 != --prepare-only ) ]]; then
  printf 'Usage: bash %s [--prepare-only]\n' "$0" >&2
  exit 2
fi

if [[ $# -eq 0 && -z ${DEEPSEEK_API_KEY:-} && -r .deepseek_api_key ]]; then
  IFS= read -r DEEPSEEK_API_KEY < .deepseek_api_key || true
  export DEEPSEEK_API_KEY
fi

python -B -m src.experiments.run_paired_e4 \
  --split validation \
  --provider deepseek \
  --model deepseek-flash \
  --max-steps 12 \
  --max-completion-tokens 512 \
  --temperature 0 \
  --workers 1 \
  --batch-size 3 \
  --retry-infrastructure \
  --output "$run_dir" \
  "$@"

if [[ $# -eq 0 ]]; then
  python -B -m src.experiments.stats_and_attribution --run "$run_dir"
fi
