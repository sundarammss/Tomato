#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
umask 077
if [[ ${1:-} == init ]]; then
  [[ ! -e .env ]] || { echo "Existing .env preserved. Edit it directly."; exit 1; }
  host=${2:-}
  [[ $host =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$ ]] || { echo 'Use ./azure.sh init YOUR_DNS_NAME [--evaluation]'; exit 1; }
  case ${3:-} in
    --evaluation) actors=true; webhook=whsec_aiopen_r2_test ;;
    '') actors=false; webhook=$(openssl rand -hex 32) ;;
    *) echo 'Unknown option'; exit 1 ;;
  esac
  read -r -s -p "OpenRouter key (Enter for local fallback): " key
  echo
  [[ $key =~ ^[a-zA-Z0-9._-]*$ ]] || { echo 'Unexpected key format'; exit 1; }
  password=$(openssl rand -hex 32)
  jwt=$(openssl rand -hex 32)
  set -C
  cat > .env <<SETTINGS
TOMATO_DOMAIN=$host
POSTGRES_PASSWORD=$password
JWT_SECRET=$jwt
ENABLE_EVAL_ROUTES=$actors
PAYMENT_WEBHOOK_SECRET=$webhook
ENABLE_BATCH_DISPATCH=true
ENABLE_SURGE_ASSIGNMENT=true
ENABLE_RATE_LIMITING=true
OPENROUTER_API_KEY=$key
OPENROUTER_MODEL=google/gemma-4-26b-a4b-it:free
OPENROUTER_FREE_FALLBACK_MODEL=liquid/lfm-3-1.7b:free
WEB_CONCURRENCY=2
SETTINGS
  echo "Created .env. Evaluation actors enabled = $actors"
  exit
fi
[[ -f .env ]] || { echo 'Run ./azure.sh init YOUR_DNS_NAME [--evaluation] first'; exit 1; }
dc=(docker compose --env-file .env -f compose.azure.yaml)
if [[ ${1:-} != deploy ]]; then
  exec "${dc[@]}" "$@"
fi
"${dc[@]}" config --quiet
"${dc[@]}" build api
"${dc[@]}" up -d --wait postgres redis
"${dc[@]}" run --no-deps --rm api alembic upgrade head
schema=$("${dc[@]}" exec -T postgres psql -U tomato -d tomato -AtX -v ON_ERROR_STOP=1 -c "SELECT to_regclass('public.procrastinate_jobs') IS NOT NULL")
case "$schema" in
  f) "${dc[@]}" run --no-deps --rm api procrastinate --app=app.infrastructure.queue.app schema --apply ;;
  t) echo 'Existing queue schema preserved' ;;
  *) echo 'Unable to verify queue schema'; exit 1 ;;
esac
"${dc[@]}" up -d --no-build --wait
"${dc[@]}" ps
