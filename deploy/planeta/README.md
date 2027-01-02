# Planeta Flight release dry-run (draft / OFF)

New target only: `62.173.154.194`, project `planeta-flight-prod-candidate`,
`/root/migration-20270101/staging/flight-prod-candidate`. Exact configuration
files `compose.yaml` for database; `compose.yaml` +
`compose.data.override.yaml` for app processes. No old-host fallback.
Old FirstVDS deployment remains disabled; this PR changes no app or live services.

## Reviewed baseline

Source `49f2ececcce873f146e8cef90a181730787de1fb` plus exact migration proxy
overlay recorded in private backup repository at commit
`7f03775ded22a0bbe50f5944274a9f457f18c46c`,
`migration/20270101/flight-prod-candidate/proxy-patch-sha256.txt`.
Draft PR #71 provides prior reviewed proxy source, not a general deployment.
The pinned current image of both app processes is
`sha256:ac90ccc18f288fd30da38602c534dd64472c4e73b5528b0ab804fb1a1bd80836`.
The separate PostgreSQL image is `sha256:8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084`.
One Telegram poller only. Web loopback 8790, explicit authenticated Telegram
egress on loopback 8891. Do not expose DB, recreate schema/volumes, replay updates,
or replace stored profile key/discovery cache.

## Run only on the pinned target, under separately authorized operator

Copy `release-plan.example.json` to a root-only temporary plan; replace placeholder
candidate immutable image and source archive hash with independently reviewed
values. Use an exact source archive and its separately verified extracted root.
The plan intentionally fails until these are supplied. Run:

```sh
python3 -B deploy/planeta/flight_release_guard.py \
  --plan /absolute/path/redacted-plan.json \
  --source-root /absolute/path/verified-source \
  --source-archive /absolute/path/verified-source.tar.gz
```

The guard checks the target's local host-key pin, exact Compose identity, both
app entrypoints and read-only/least-capability settings, one web and one bot,
DB running without published ports, current immutable image (rollback pin),
loopback web listener, candidate image presence, archive hash and exact proxy file
hashes. It runs only metadata queries. It never applies anything, outputs raw
Compose or inspect data, invokes SSH or contacts external services. The example
has no credentials. Do not supply raw environment or logs.

The workflow_dispatch job runs fixtures only, never contacts Planeta. It is
not a deployment workflow; Actions dispatch normally requires the workflow
to exist on the default branch. Draft only, do not merge automatically.
Local fixture entry point:

```sh
python3 -B -m unittest discover -s deploy/planeta -p 'test_flight_release_guard.py' -v
```

## Activation still not approved

Next separate review: establish a fresh scoped deploy-only principal on the
pinned new host with server-side allowlist and lock; build a reviewed immutable
source artifact/image, verify full source-image provenance and compatible schema,
then authorized one-app/no-deps release with exact current image rollback
(and preserve shared DB profile/cache/credential mounts). Confirm a single poller,
private health and external web path after a controlled replacement. Freeze
old CD; never use old root passwords, systemd copies, or fallback.
