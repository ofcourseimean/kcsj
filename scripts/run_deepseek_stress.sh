#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
run_dir=data/deepseek_stress/historical_flash

if [[ $# -ne 0 && ( $# -ne 1 || $1 != --prepare-only ) ]]; then
  printf 'Usage: bash %s [--prepare-only]\n' "$0" >&2
  exit 2
fi

python -B -m src.experiments.prepare_stress

if [[ $# -eq 0 && -z ${DEEPSEEK_API_KEY:-} && -r .deepseek_api_key ]]; then
  IFS= read -r DEEPSEEK_API_KEY < .deepseek_api_key || true
  export DEEPSEEK_API_KEY
fi

status=0
python -B -m src.experiments.run_paired_e4 \
  --split test \
  --suite stress \
  --splits "$run_dir" \
  --provider deepseek \
  --model deepseek-flash \
  --max-steps 16 \
  --max-completion-tokens 768 \
  --temperature 0 \
  --workers 4 \
  --batch-size 4 \
  --retry-infrastructure \
  --memory data/historical_memory/memory_bank.sqlite \
  --locked-config "$run_dir/policy.json" \
  --output "$run_dir" \
  "$@" || status=$?

if [[ $# -eq 0 && -f "$run_dir/experiment.json" ]]; then
  python -B -m src.experiments.stats_and_attribution --run "$run_dir"
fi
exit "$status"
