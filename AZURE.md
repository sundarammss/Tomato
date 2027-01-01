# Deploy Tomato on an Azure VM

Use a dedicated Ubuntu VM with Docker Engine, Docker Compose with `--wait`, Bash, OpenSSL and a persistent managed disk. The [Azure Compose file](compose.azure.yaml) starts Caddy, the API, dispatch worker, PostgreSQL and Redis. The [local evaluation overlay](compose.evaluation.yaml) uses disposable storage and is for rehearsals only.

## Prepare the VM

1. Configure a [public DNS label](https://learn.microsoft.com/en-us/azure/virtual-network/ip-services/virtual-network-public-ip-address) on the static public IP or point a domain at it. Confirm the hostname resolves to the VM.
2. Allow inbound TCP 80 and 443 for [Caddy HTTPS](https://caddyserver.com/docs/automatic-https). Restrict SSH to your own address or use Bastion. Keep ports 8000, 5432, 6379 and 2019 private. The API trusts forwarding headers on the isolated Compose network. Keep outbound HTTPS and DNS available.
3. Install [Docker Engine and Compose](https://docs.docker.com/engine/install/ubuntu/) and enable Docker at boot. Use a fresh checkout on the VM with no development `.env`.

## Start the evaluation stack

Run from the repository root. Replace `HOSTNAME` with the full DNS name, without a scheme, port or path. Run initialization as the SSH user. If Docker requires elevated access, use `sudo ./azure.sh deploy` and `sudo ./azure.sh ps`.

```bash
./azure.sh init HOSTNAME --evaluation
./azure.sh deploy
./azure.sh ps
```

**Evaluation is for synthetic data only.** Anyone can provision test actors and sign mock payments using the competition's public test value. For a private installation omit `--evaluation` at initialization. That disables public provisioning and generates an independent webhook secret.

The [deployment script](azure.sh) generates private PostgreSQL and JWT credentials, prompts for a dedicated OpenRouter key and refuses to overwrite an existing `.env`. A blank key selects the local support tools. Set a provider spending limit and keep both configured model IDs distinct and free when using the backup. Never share the environment file or rendered Compose configuration.

Azure defaults to `SUPPORT_TIMEOUT_SECONDS=10`. This covers both model requests together. The [support guide](README.md#live-ai-rehearsal) explains when the API retries and how to verify which tool ran. If you change the timeout in the VM's private `.env`, apply it with `sudo ./azure.sh up -d --no-deps --no-build --wait api` after building the current image.

Deployment builds the image, waits for the data services, runs Alembic and installs the queue schema if absent. The VM defaults enable strict replay rejection and all three bonuses. The worker health check looks for a recent queue heartbeat.

## Verify from a separate machine

From your development checkout, replace `HOSTNAME` below. The smoke test creates synthetic actors and orders. Use it only on an authorized evaluation instance. Pick a fresh test latitude on subsequent runs.

```bash
url=https://HOSTNAME
curl -fsS "$url/health"
curl -fsS "$url/ready"
curl -fsS "$url/docs" -o /dev/null
uv run python scripts/smoke.py --allow-remote --base-url "$url" --latitude 12
uv run python scripts/check_bonuses.py --allow-remote --base-url "$url" --latitude 15
```

The scripts default to the published test signing value. Unset a shell-level `PAYMENT_WEBHOOK_SECRET` override before checking an evaluation deployment. Add `--require-model` to the smoke command to fail if either question uses local selection. See the [support verification guide](README.md#live-ai-rehearsal).

## Operate and update

- On the VM, check `./azure.sh ps` and `./azure.sh logs --tail 80 caddy api worker`. Check public DNS and inbound rules first if only HTTPS fails.
- For a temporary stop, run `./azure.sh stop`. Resume with `./azure.sh up -d --wait`. Keep the named volumes. Removing them destroys the local database and certificates.
- Before an update, back up PostgreSQL and securely store the configuration off the VM. Stop the services, update the checkout, preserve the private settings and run `./azure.sh deploy`. Plan for downtime. A Procrastinate version change may require a [separate queue migration](README.md#schema-changes).

Create a private backup outside the checkout and verify it on a separate recovery VM before relying on it.

```bash
umask 077
./azure.sh exec -T postgres pg_dump -U tomato -d tomato -Fc > "$HOME/tomato-$(date -u +%Y%m%d-%H%M%S).dump"
```

## Automatic production updates

The [Tomato checks workflow](.github/workflows/tests.yml) deploys pushes to
`master` after both test configurations pass. Pull requests only run checks.
Deployments are serialized. A stale SHA fails the deployment check. Rerun
failed jobs only for the current head of `master`.

The GitHub environment `azure-production` allows only the `master` branch.
Its `AZURE_DEPLOY_KEY` secret is a dedicated SSH private key. The matching
public key in azureuser's authorized_keys has the following prefix.

```text
restrict,command="/home/azureuser/tomato-deploy.sh"
```

The workflow pins the VM's Ed25519 host key. Verify a replacement through
an independent admin connection before changing the pin. The VM needs
Git and outbound HTTPS to the public repository. The forced command is
installed separately. After reviewing changes to it, run the following
on the VM from a trusted checkout as azureuser.

```bash
install -m 700 scripts/azure-deploy.sh ~/tomato-deploy.sh
```

The command stages a clean checkout, preserves only the private .env,
and prebuilds the image. PostgreSQL takes a consistent online snapshot
before services stop. Writes after the snapshot are outside that backup.
Expect downtime during migrations and API startup. HTTPS resumes once
the API is healthy. Dispatch may take longer to resume while the worker
cleans up stale records. The deployment requires a healthy worker. The named volumes stay in place. GitHub checks public
HTTPS readiness after Compose reports healthy services.

On failure inspect ~/tomato-deploy.log and run ~/tomato/azure.sh ps.
Each update keeps the previous checkout including its private settings
and a PostgreSQL dump under ~/tomato-backups/release.*. Keep these
private, monitor disk usage and rotate old copies after verifying off-VM
backups. If migrations began, check schema compatibility before restoring
code or data. There is no automatic database rollback.
