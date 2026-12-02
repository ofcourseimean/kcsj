#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
run_dir=data/deepseek_validation/historical_flash

if [[ $# -ne 0 && ( $# -ne 1 || $1 != --prepare-only ) ]]; then
  printf 'Usage: bash %s [--prepare-only]\n' "$0" >&2
  exit 2
fi

python -B -m src.experiments.prepare_historical_pilot

if [[ $# -eq 0 && -z ${DEEPSEEK_API_KEY:-} && -r .deepseek_api_key ]]; then
  IFS= read -r DEEPSEEK_API_KEY < .deepseek_api_key || true
  export DEEPSEEK_API_KEY
fi

status=0
python -B -m src.experiments.run_paired_e4 \
  --split validation \
  --groups b1_generic b1_proactive \
  --provider deepseek \
  --model deepseek-flash \
  --max-steps 12 \
  --max-completion-tokens 512 \
  --temperature 0 \
  --workers 1 \
  --batch-size 3 \
  --retry-infrastructure \
  --memory data/historical_memory/memory_bank.sqlite \
  --locked-config "$run_dir/policy.json" \
  --output "$run_dir" \
  "$@" || status=$?

if [[ $# -eq 0 && -f "$run_dir/experiment.json" ]]; then
  python -B -m src.experiments.stats_and_attribution --run "$run_dir"
fi
exit "$status"
