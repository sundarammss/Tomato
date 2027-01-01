#!/usr/bin/env bash
# Install outside the checkout as the forced command for the Actions key.
set -euo pipefail
umask 077
sha=${SSH_ORIGINAL_COMMAND:-}
[[ $sha =~ ^[0-9a-f]{40}$ ]] || exit 64
cd "$HOME"
exec 9>.tomato-deploy.lock
flock -w 60 9
live=$HOME/tomato
[[ -s $live/.env ]]
stage=$(mktemp -d "$HOME/.tomato-stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
exec 3>&1
exec >"$HOME/tomato-deploy.log" 2>&1
trap 'echo "Deployment failed. Check ~/tomato-deploy.log on the VM." >&3' ERR
repo=https://github.com/sundarammss/Tomato.git
umask 022
git clone --depth 1 --single-branch --branch master "$repo" "$stage"
if [[ $(git -C "$stage" rev-parse HEAD) != "$sha" ]]; then
  echo 'Refusing deployment because master has moved.' >&3
  exit 1
fi
[[ ! -e $stage/.env && ! -L $stage/.env ]]
install -m 600 "$live/.env" "$stage/.env"
echo "Building $sha" >&3
"$stage/azure.sh" config --quiet
"$stage/azure.sh" build api
head=$(git ls-remote --exit-code "$repo" refs/heads/master)
[[ ${head%%[[:space:]]*} == "$sha" ]]
mkdir -p tomato-backups
backup=$(mktemp -d "$HOME/tomato-backups/release.XXXXXXXX")
echo 'Stopping application services and backing up PostgreSQL' >&3
# Until migrations start, the existing containers can safely resume.
trap '"$live/azure.sh" start api worker caddy || true; echo "Update aborted before migrations. Check ~/tomato-deploy.log." >&3' ERR
"$live/azure.sh" stop caddy api worker
"$live/azure.sh" exec -T postgres pg_dump -U tomato -d tomato -Fc > "$backup/tomato.dump"
[[ -s $backup/tomato.dump ]]
mv "$live" "$backup/previous"
if ! mv "$stage" "$live"; then
  mv "$backup/previous" "$live"
  false
fi
trap 'echo "Deployment failed. Check ~/tomato-deploy.log and the latest backup before recovery." >&3' ERR
echo 'Applying migrations and starting services' >&3
"$live/azure.sh" deploy
echo "Deployed $sha" >&3
