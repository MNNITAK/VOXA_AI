# Deploying Voxa AI

For the operator of the server (GCP VM, Docker Compose). Run everything in
`~/voxa_ai`, as the user that owns it. Background: [ARCHITECTURE.md](ARCHITECTURE.md)
§9.1, §16.

Every script that stops or replaces something first asks you to type a word.
None of them deletes the old database.

| I want to | Command |
|---|---|
| Upgrade the old server, once | `deploy/first_upgrade.sh`, see below |
| Deploy a new version | `git pull`, then `deploy/deploy.sh` |
| Undo the last deploy | `deploy/rollback.sh` |
| Check the server | `deploy/smoke.sh` |
| Back up now | `deploy/backup.sh` |
| Prove that a backup works | `deploy/restore.sh test` |
| Go back to a backup | `deploy/restore.sh replace FILE` |

## Settings (`~/voxa_ai/.env`)

Generate each secret separately:
`python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
Then `chmod 600 .env`.

| Setting | Value |
|---|---|
| `COMPOSE_FILE` | `docker-compose.yml:docker-compose.prod.yml` |
| `DOMAIN` | host name only, e.g. `app.example.in` |
| `ACME_EMAIL` | your email; Let's Encrypt warns you there |
| `MASTER_KEY` | **copy from the old `.env`, unchanged** |
| `POSTGRES_PASSWORD` | new |
| `DATABASE_URL` | `postgresql+asyncpg://voxa_app:<new>@postgres:5432/voiceos` |
| `MIGRATE_DATABASE_URL` | `postgresql+asyncpg://voxa_owner:<new>@postgres:5432/voiceos` |
| `SERVICE_TOKEN`, `PROXY_SECRET` | new |
| `AUTH_ISSUER` | Clerk's Frontend API URL |
| `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY`, `CLERK_SECRET_KEY` | from Clerk |
| `AUTO_PROVISION_WORKSPACE` | `true` |
| `SIGNUP_OPEN` | `false` until the VM is an e2-standard-4 |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `SIP_TRUNK_ID`, `OUTBOUND_CALLER_ID` | as before |
| `SHARED_DID` | the shared number exactly as the Numbers page stores it, e.g. `+9180...` |

**Delete `API_KEY`** and never use its value again: browsers were given it.
`python3 deploy/preflight.py` lists what is missing or wrong, without printing values.

## First upgrade

Before you start: [HUMAN_TODO.md](HUMAN_TODO.md) "Needed soon" is done (domain, DNS,
firewall, Clerk), the release contains tenancy (W0-T), and `docker compose version` is
2.24 or newer. Pick a time without calls. Expect some minutes of downtime, all of it
between steps 4 and 5.

### 0. Take the Google account off the VM (a few minutes without calls)

The VM runs with Google's default service account, which can read the project's storage.
Nothing in Voxa uses Google credentials except the optional backup upload, so remove it:

```bash
# On your own computer. First keep the address: a stopped VM loses one that is not reserved.
gcloud compute addresses create voxa-ip --addresses=34.93.115.246 --region=asia-south1

# Calls must be over: this switches the server off for a minute or two.
gcloud compute instances stop voxa-server --zone=asia-south1-a
gcloud compute instances set-service-account voxa-server --zone=asia-south1-a \
  --no-service-account --no-scopes
gcloud compute instances start voxa-server --zone=asia-south1-a
gcloud compute instances describe voxa-server --zone=asia-south1-a \
  --format='yaml(serviceAccounts,networkInterfaces[].accessConfigs[].natIP)'
```

The last command must show the same address and no service account.

Logs and metrics sent by Google's Ops Agent stop, if it is installed. The old containers
start again by themselves; make a test call before you go on.

**With `BACKUP_GCS_BUCKET`**, use a separate account that can only add files to that one
bucket, instead of `--no-service-account --no-scopes`:

```bash
PROJECT=$(gcloud config get-value project)
gcloud iam service-accounts create voxa-backup --display-name="Voxa backup upload"
gcloud storage buckets create gs://<bucket> --location=asia-south1 \
  --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets add-iam-policy-binding gs://<bucket> \
  --member="serviceAccount:voxa-backup@$PROJECT.iam.gserviceaccount.com" \
  --role=roles/storage.objectCreator
# with the VM stopped, as above:
gcloud compute instances set-service-account voxa-server --zone=asia-south1-a \
  --service-account="voxa-backup@$PROJECT.iam.gserviceaccount.com" \
  --scopes=https://www.googleapis.com/auth/devstorage.read_write
```

Give that account no project-level role. It can add dumps but not read, replace or delete
them, so a stolen server cannot destroy the backups.

*Undo:* the same `set-service-account` command with the old account and scopes; note them
first with the `describe` command.

### 1. Snapshot (no downtime)

```bash
cd ~/voxa_ai
OLD=$(git rev-parse HEAD)          # before switching to the release
git fetch && git checkout <release>
deploy/first_upgrade.sh snapshot "$OLD"
```

Do this **before editing `.env`**: it saves the old one. Then:

- Copy `~/voxa-first-upgrade/snapshot.dump` to your own computer.
- Put `MASTER_KEY` in a password manager. Without it the stored provider keys in the
  dump cannot be read.
- `rm docker-compose.override.yml`; the production file replaces it and a copy is saved.
- Edit `.env` as above.

*Undo:* nothing changed. `git checkout $OLD` and put the saved `.env` and override back
from `~/voxa-first-upgrade/old/`.

Then keep containers away from the cloud metadata server, which hands out the VM's
Google credentials (none after step 0; this is the second lock):

```bash
deploy/block_metadata.sh
```

It must print two `REJECT` rules with `! --dport 53`: the same address is the server's DNS,
which has to keep working. It applies to the old containers as well, and survives reboots.
`deploy/smoke.sh` checks it later; by hand, the first command must fail and the second must
print an address:

```bash
docker exec <container> curl -m 5 http://169.254.169.254/
docker exec <container> getent hosts github.com
```

*Undo:* `sudo systemctl disable --now voxa-block-metadata`, then reboot.

### 2. Build (no downtime, uses CPU)

```bash
deploy/first_upgrade.sh build
```

*Undo:* as step 1.

### 3. Rehearse (no downtime)

```bash
deploy/first_upgrade.sh rehearse
```

Upgrades a copy of the data in a separate, temporary Postgres and deletes that copy. If
it fails here, the real upgrade would have failed too, and nothing is broken:

- *"The schema is NOT what revision legacy should be"*: stop, and have someone look at
  the listed differences. Do not stamp by hand.
- *"SHARED_DID ..."*: the number in `.env` is not written as it is stored.

### 4. Cut over (downtime starts)

```bash
deploy/first_upgrade.sh cutover
```

Stops the worker, then the rest; takes a final dump; restores it into the new Postgres;
checks, stamps and migrates.

### 5. Start (downtime ends)

```bash
deploy/first_upgrade.sh start
```

Starts the control plane, worker, dashboard and Caddy in that order, then runs
`deploy/smoke.sh`. If only the certificate is missing, check DNS and port 80, look at
`docker compose logs caddy`, and run `start` again.

*Undo steps 4 and 5, at any point, also after a failure:*

```bash
deploy/first_upgrade.sh rollback
```

It starts the old images on the old, untouched database, from `~/voxa-first-upgrade/old`:
keep that directory. Anything written since the cutover is saved there as a dump, but the
old system does not have it. So decide soon, and keep the test period short.

### 6. Finish

1. Sign in with Google, open Agents, hard-reload. Both must show data or an empty list,
   not an error.
2. Claim the existing data as admin: ARCHITECTURE §16.3, step 7.
3. With a second Google account, check that none of your agents or calls are visible.
4. ARCHITECTURE §16.3 step 8: one call to your own phone.
5. Nightly backups: `deploy/install_backup_timer.sh`.
6. From your own computer, `nmap -Pn -p- <server IP>` must show only 22, 80 and 443.
7. After about two weeks without trouble, delete the old setup. This ends the rollback:
   `docker volume ls` shows the old volume, `voxa_ai_voiceos-pgdata`.

### Can the old data directory be reused?

Not needed, and not done: the new Postgres has its own volume. Postgres files can only be
shared between images with the same major version, the same C library version (it decides
how text is sorted, and so the order inside indexes) and the same `postgres` user id. The
plain and pgvector images do not guarantee the last two. `snapshot` prints the comparison;
by hand:

```bash
docker exec <old postgres container> sh -c 'postgres --version; . /etc/os-release; echo $PRETTY_NAME; id -u postgres'
docker exec <old postgres container> psql -U voiceos -d voiceos -c "SELECT datcollate, datcollversion, pg_database_collation_actual_version(oid) FROM pg_database"
docker run --rm pgvector/pgvector:1.0.0-pg16-trixie sh -c 'postgres --version; . /etc/os-release; echo $PRETTY_NAME; id -u postgres; ldd --version | head -1'
```

For the same reason `docker-compose.prod.yml` pins the Debian release of the Postgres
image. To change it later: back up, use a new volume name, restore.

## Routine deploy

```bash
git pull
deploy/deploy.sh
```

It checks `.env`, shows active calls, builds, waits for running calls to end, backs up,
migrates, restarts in order and runs the smoke test. The previous images stay on disk;
remove ones you no longer need with `docker image rm voxa-ai-app:<commit>`.

*Undo:* `deploy/rollback.sh`. If the deploy changed the schema it also restores the dump
taken just before it, after a second question: **what was written since is then lost from
the service** (it is kept as `voiceos_before_<time>`).

To change a database password: edit the URL in `.env` and run `deploy/deploy.sh`.
`POSTGRES_PASSWORD` is only read when the volume is created; changing it needs
`\password voiceos` in psql too.

## Backups

- Nightly at 03:00 IST to `~/voxa-backups`, kept for `BACKUP_KEEP_DAYS` (14) days. The
  newest three always stay. Dumps made by deploys and by hand are never deleted.
- With `BACKUP_GCS_BUCKET`, a copy leaves the server. Without it, losing the VM loses
  everything.
- With `BACKUP_PING_URL`, healthchecks.io tells you when a night is missed.
- **Once a month run `deploy/restore.sh test`.** It restores the newest dump into a
  temporary database, prints the row counts and deletes it.

**The VM is lost:** create a new one, clone the repository, restore `.env` from your
password manager, copy a dump over, then
`docker compose up -d --wait postgres`, `deploy/restore.sh replace FILE` and
`deploy/deploy.sh`.
