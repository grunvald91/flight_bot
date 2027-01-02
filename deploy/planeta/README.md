# Planeta Flight release preparation (draft / execution OFF)

Exact new host only: `62.173.154.194`, project `planeta-flight-prod-candidate`,
`/root/migration-20270101/staging/flight-prod-candidate`.
No old FirstVDS host, root password, old SCP/systemd workflow, or fallback.
This PR is source-controlled preparation and offline fixtures; **do not merge or deploy**.
No new SSH principal, credentials, live candidate image, backup or replay was created.

## Current reviewed baseline

- Trusted Flight base `49f2ececcce873f146e8cef90a181730787de1fb` + exact
  reviewed migration proxy overlay from draft PR #71, commit
  `4e746a34229f1622e01cd9ddb5e2eda83e6c047b`.
- The checked source manifest pins every tracked regular file under `bot/`,
  `database/`, `data/`, `tests/`, plus `pytest.ini` and `requirements.txt`:
  162 files, 7,241,378 bytes. Git blob IDs and sizes bind the exact Git tree;
  archive and image contents are independently SHA-256 verified.
  Do not archive a working tree or any old server filesystem.
- Current bot/web image ID `sha256:ac90ccc18f288fd30da38602c534dd64472c4e73b5528b0ab804fb1a1bd80836`,
  local tag `planeta-flight-clean:49f2ece-proxy`. The exact 61 Python package
  versions in `requirements-resolved.txt` matched the live image in read-only
  inspection. Current original build recipe and overlay hashes are preserved in
  private backup commit `7f03775ded22a0bbe50f5944274a9f457f18c46c`,
  `migration/20270101/flight-prod-candidate/`.
- Local Python base image `sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76`
  shares the first four layers of the current image. This is **not** a reviewed
  remote registry pull pin; a clean dependency rebuild requires a separately
  verified registry manifest, complete wheelhouse with SHA-256 hashes, and
  offline pip install. No unpinned dependencies or new network build are accepted here.
- PostgreSQL image `sha256:8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084`,
  private `172.31.82.2:5432`, exact volume
  `planeta-flight-prod-candidate_flight_db`, read-only original recovery dump.
  Never recreate the DB, change host/network, recreate schema, or restore over live data.
- Current normalized schema-only fingerprint (two consistent read-only checks,
  no rows exported) `4429f248488e290333b7e1b142d23fc4e77c9b0c1050b18bfcb913e03840223b`.
  Both app entrypoints call `init_db()` and can issue idempotent DDL. No live
  startup until the current fingerprint and isolated rehearsal match this
  exact reviewed schema; a changed schema or migration needs its own approval.
- Source Compose files `compose.yaml` (DB) and `compose.yaml` +
  `compose.data.override.yaml` (bot/web) are byte-pinned. Current files still say
  `restart: "no"` but actual effective runtime policy for all three services is
  **unless-stopped**. Candidate AND rollback overlays preserve this for the
  selected app. DB stays untouched.
- One poller, host-network web 127.0.0.1:8790; authenticated explicit Telegram
  egress 127.0.0.1:8891. Shared private_cache, bot data/rules, and web profile
  credential mounts must remain exact. No credentials inside the candidate artifact.

## Offline artifact and candidate image (future separate authorized builder)

This is the narrow **app-only** recipe; changes outside the exact reviewed
source manifest, dependency lock, or unchanged schema require new review.
Use an isolated build machine with **no network** and a verified copy of the
existing immutable dependency image (not old-server code, not a live VPS build).
No registry pulls or pip installs. Example (commands are not run by this PR):

```sh
python3 -B deploy/planeta/release_artifact.py archive \
  --repo /absolute/verified-flight-git --output /absolute/new-source.tar
python3 -B deploy/planeta/release_artifact.py context \
  --archive /absolute/new-source.tar --output /absolute/new-context
```

The archive comes from the exact Git object, never a dirty checkout. The
context builder verifies every blob, refuses links/traversal/extra or omitted
files, and writes only reviewed source plus Dockerfile and .dockerignore.
Record returned archive and manifest SHA-256. Build only on the isolated
machine, checking the immutable base tag first; no secrets, env files,
production data, or bind mounts.

```sh
test "$(docker image inspect --format '{{.Id}}' planeta-flight-clean:49f2ece-proxy)" = \
 'sha256:ac90ccc18f288fd30da38602c534dd64472c4e73b5528b0ab804fb1a1bd80836'
docker build --pull=false --network=none \
  --build-arg SOURCE_ARCHIVE_SHA256=<verified-archive-sha> \
  --build-arg SOURCE_MANIFEST_SHA256=<verified-manifest-sha> \
  -t planeta-flight-build:isolated /absolute/new-context
# Inspect immutable candidate ID; separately tag planeta-flight-release:<first16-hex-of-ID>.
# Export that one image only with docker image save --output /absolute/candidate-image.tar <candidate-tag>.
python3 -B deploy/planeta/release_artifact.py verify-image \
  --archive /absolute/new-source.tar --image-export /absolute/candidate-image.tar \
  --image-id sha256:<verified-candidate-config-digest>
```

The candidate Dockerfile replaces the complete six source roots in a new
image layer, then copies only the checked source. The verifier parses the
single-image Docker save archive without extracting members: checks immutable
config digest, ordered base layer digests, every layer's uncompressed
digest, exact app-removal whiteout scope, final COPY file set/content/modes,
platform and provenance labels. A different Docker exporter/whiteout layout
**refuses** until separately reviewed; never weaken the check. It does not
load the image or start containers. The live target guard compares candidate
and rollback image metadata including Env, entrypoint, user, working dir,
command and health settings, without printing the values.

## Schema-only rehearsal (must happen in an isolated environment, not production)

A real rehearsal receipt is still required. The example JSON is deliberately
invalid. Obtain only a schema-only dump from the pinned PostgreSQL 16 image
using `pg_dump --schema-only --no-owner --no-acl` (no table rows, no credentials
or data from users). Keep it root-only, outside GitHub. The fingerprint removes
only random psql restrict/unrestrict tokens. Refuse drift from the pinned
fingerprint above. In an isolated offline builder, run disposable PostgreSQL
using the same pinned image and **network none**, empty ephemeral database
volume, database/user `flight_schema_rehearsal`, only a shared temporary Unix
socket volume at `/var/run/postgresql` (listen_addresses empty).
Import the schema-only SQL into that disposable DB, not a live or customer DB.
Compute the normalized dump fingerprint before and after each rehearsal.

Run the verified candidate image twice with `--network none --read-only`,
`--cap-drop ALL --security-opt no-new-privileges:true`, temporary `/tmp`,
only the disposable socket volume mounted read-only at
`/run/flight-schema-rehearsal`, and this reviewed script read-only. Set only
`FLIGHT_SCHEMA_REHEARSAL=1`, `BOT_TOKEN=123456:synthetic_rehearsal_only`,
`PYTHONPATH=/app`; execute `python -B /tmp/rehearse_schema.py`.
Do not pass production env or mounts. It verifies only loopback networking,
the exact disposable Unix socket/database/user, calls `init_db()` alone, and
never imports bot.main or passenger_web startup. Both normalized schema hashes
must remain equal to the production fingerprint; no provider calls. Destroy
only that isolated test environment after recording evidence. No actual
schema change or startup on Planeta is authorized by these fixtures.

## Backup and publication gates (separate maintenance approval)

Before a future release, hold one root-owned **exclusive**
`/run/lock/planeta-cd-host.lock` across backup, schema check, selected-app replacement,
health checks and rollback (shared with other Planeta services).
Coordinate a short maintenance fence of both Flight app writers for a consistent
backup; no DB restart. Backup exact Flight logical DB, discovery SQLite,
`private_cache/channel_publication.json`, reference/data directory, profile KEK
and both protected env files. Use the already approved MNEBAK public recovery
key only; encrypt before transfer, no plaintext in GitHub. Verify ciphertext
SHA-256/size, authenticated restore in a protected environment, PG dump list,
SQLite integrity, and private offsite copy. The guard only validates matching
redacted receipts plus encrypted header/recipient/hash; it cannot authenticate
the tag without the separate owner recovery key or prove a self-asserted receipt.
No new backup was taken in this PR.

The current channel JSON holds both distinct bindings and the acknowledged
date. The guard refuses a release unless both normal publications for tomorrow
are already marked published in Moscow time. Compare the exact backed-up
channel-state bytes/hash with the current one. Never use force, send duplicates,
restart another poller, or restore stale publication JSON automatically.
Preserve the latest cache/data state on image rollback.

## Local target dry-run (all inputs must be real and freshly reviewed)

Only on the pinned target, with a separately approved operator. Source archive,
candidate image export, redacted receipts and encrypted backup remain root-only.
The sample plan and receipts are deliberately refused until real proofs exist.

```sh
python3 -B deploy/planeta/flight_release_guard.py \
  --plan /absolute/redacted-plan.json \
  --source-archive /absolute/verified-source.tar \
  --image-export /absolute/verified-candidate-image.tar \
  --backup-receipt /absolute/verified-backup-receipt.json \
  --backup-ciphertext /absolute/verified-backup.mnebak \
  --schema-receipt /absolute/isolated-schema-receipt.json
```

The guard performs only bounded artifact parsing, Docker metadata inspection,
and a read-only schema-only pg_dump. It verifies exact host pin, Compose bytes
and identities, data mount sources, current rollback and candidate image IDs,
isolation, both app processes, DB health/private network/volume, and loopback
listener. It prints an **unexecuted** service-only apply/rollback preview with
`--no-deps --no-build --force-recreate`. Both overrides preserve
`unless-stopped`. Only the selected app changes; never recreate the DB or
start simultaneous Telegram pollers. On any failure stop the new app first,
recreate the old immutable image, and keep latest data/publication state.
No automatic destructive DB rollback. If backup, schema, source or runtime
evidence changes, stop and review. Dry-run receipt consistency is **not**
release authority or independent signature verification.

## Deployment principal still a blocker

Separate owner approval is required for a dedicated deploy-only principal:
no interactive/root shell, no PTY/forwarding, no Docker group or broad sudo.
Prefer a short-lived job identity/one-use authorized credential; no persistent
root SSH key or password. A root-owned allowlisted wrapper must accept only
a signed/reviewed receipt ID and the exact bot OR web selector; reject arbitrary
commands, paths, image refs, hosts, Compose files, external network or DB
operations. It must hold the common host lock, verify pinned local image IDs,
recheck the backup/schema/publication proof at the maintenance boundary,
stop the prior app before starting its replacement, and execute only reviewed
health and rollback steps. No such wrapper or principal is installed here.
Production remains disabled, old CD remains off, and PR #71 and this draft
must not be merged automatically. A real offline candidate export, schema
rehearsal and fresh backup/signature are outstanding.

Offline fixture entry point (no network, Docker, SSH, external services, or production data):
```sh
python3 -B -m unittest discover -s deploy/planeta -p 'test_*.py' -v
```
