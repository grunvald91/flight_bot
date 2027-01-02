#!/usr/bin/env python3
"""Flight release proof ordering and rollback preview. No deploy or DB writes."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess
from zoneinfo import ZoneInfo
import release_artifact as artifact

HOST = "62.173.154.194"
PROJECT = "planeta-flight-prod-candidate"
ROOT = Path("/root/migration-20270101/staging/flight-prod-candidate")
HOST_LOCK = "/run/lock/planeta-cd-host.lock"
IMAGE = artifact.BASE_IMAGE
DB_IMAGE = "sha256:8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084"
SCHEMA_SHA = "4429f248488e290333b7e1b142d23fc4e77c9b0c1050b18bfcb913e03840223b"
RECOVERY_FP = "474f0a9f39ac67c3a51492ea715d0e25e86651260c5c75526d05e270646ae451"
LOCK_SHA = artifact.LOCK_SHA
BACKUP_SCOPE = {"postgres:flight_bot", "private_cache/discovery.sqlite3",
                "private_cache/channel_publication.json", "data", "credentials/profile_kek",
                "flight.env", "db.env"}
SCHEMA_BLOBS = {"database/database.py": "0a921947606739de201ae48dbfcad6706da728c2",
                "database/models.py": "deea8fa328d282ec8a2992fc4977e0001a5dd817"}

class Refused(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise Refused(reason)


def fields(doc, keys):
    need(isinstance(doc, dict) and set(doc) == set(keys), "unexpected receipt fields")


def digest(value, prefix=""):
    return (isinstance(value, str) and re.fullmatch(prefix + "[a-f0-9]{64}", value) is not None
            and value != prefix + "0" * 64)


def read_small(path, limit=65536):
    path = path.absolute()
    need(path.is_file() and path.resolve() == path and 0 < path.stat().st_size <= limit,
         "unsafe proof input")
    return path.read_bytes()


def schema_fingerprint(raw):
    """Exact pg_dump --schema-only --no-owner --no-acl output, omit random psql tokens only."""
    need(isinstance(raw, bytes) and 0 < len(raw) <= 16 * 1024**2, "schema-only dump bounds")
    lines = [x for x in raw.splitlines() if not re.match(rb"^\\(?:restrict|unrestrict)\s+", x)]
    need(any(x.startswith(b"CREATE TABLE ") for x in lines), "schema-only dump missing DDL")
    # No data or COPY stream is allowed in a schema rehearsal input.
    need(not any(x.startswith((b"COPY ", b"INSERT INTO ")) for x in lines),
         "schema-only dump contains row data")
    return hashlib.sha256(b"\n".join(lines) + b"\n").hexdigest()


def actual_schema():
    cmd = ["docker", "exec", PROJECT + "-db-1", "sh", "-c",
           'exec pg_dump -U "${POSTGRES_USER:-postgres}" -d flight_bot --schema-only --no-owner --no-acl']
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=25, check=True)
        return schema_fingerprint(p.stdout)
    except Exception:
        raise Refused("read-only schema fingerprint unavailable") from None


def publication_state(raw, now=None):
    need(isinstance(raw, bytes) and 2 <= len(raw) <= 32768, "unsafe publication state")
    try:
        data = artifact.json_bytes(raw)
        fields(data, {"channels"})
        fields(data["channels"], {"moscow", "sochi"})
        ids = []
        expected = ((now or datetime.now(ZoneInfo("Europe/Moscow"))).astimezone(
            ZoneInfo("Europe/Moscow")).date() + timedelta(days=1)).isoformat()
        allowed = {"chat_id", "title", "username", "last_published_date", "last_attempt_date",
                   "last_attempt_status", "last_attempt_at", "last_failure_alert_date"}
        for item in data["channels"].values():
            need(isinstance(item, dict) and set(item) <= allowed and
                 type(item.get("chat_id")) is int and item["chat_id"] < 0,
                 "invalid channel binding")
            ids.append(item["chat_id"])
            # Refuse a release while today's normal publication is incomplete, not just
            # when the scheduler is active. Startup catch-up must remain idempotent.
            need(item.get("last_published_date") == expected and
                 item.get("last_attempt_status") == "published", "today's publications not acknowledged")
        need(len(set(ids)) == 2, "duplicate channel binding")
        return {"sha256": artifact.sha256(raw), "bytes": len(raw), "departure_date": expected,
                "both_acknowledged": True}
    except (TypeError, KeyError, artifact.Refused):
        raise Refused("invalid publication state") from None


def sealed_header(path):
    path = path.absolute()
    need(path.is_file() and path.resolve() == path and path.stat().st_size <= 2 * 1024**3,
         "unsafe ciphertext backup")
    with path.open("rb") as f:
        need(f.read(len(b"MNEBYVPN-SEALED-V1\n")) == b"MNEBYVPN-SEALED-V1\n",
             "backup is not encrypted MNEBAK")
        n = f.read(4)
        need(len(n) == 4, "truncated backup header")
        n = struct.unpack(">I", n)[0]
        need(0 < n <= 32768, "invalid backup header bounds")
        header = artifact.json_bytes(f.read(n))
        fields(header, {"format", "key_fingerprint_sha256", "encrypted_data_key", "nonce", "cipher", "key_wrap"})
        need(header["format"] == "MNEBYVPN-SEALED-V1" and
             header["key_fingerprint_sha256"] == RECOVERY_FP and
             header["cipher"] == "AES-256-GCM" and header["key_wrap"] == "RSA-OAEP-SHA256",
             "wrong backup recovery recipient or encryption")
        try:
            nonce = base64.b64decode(header["nonce"], validate=True)
            key = base64.b64decode(header["encrypted_data_key"], validate=True)
        except (TypeError, ValueError):
            raise Refused("invalid encrypted backup header") from None
        need(len(nonce) == 12 and len(key) >= 384 and path.stat().st_size > f.tell() + 16,
             "truncated encrypted backup")
    return {"sha256": artifact.file_sha(path, 2 * 1024**3), "bytes": path.stat().st_size}


def verify_backup(receipt, sealed, publication, current_schema, now=None):
    fields(receipt, {"format", "target", "project", "captured_utc", "scope",
                     "ciphertext_sha256", "ciphertext_bytes", "recipient_fingerprint",
                     "schema_sha256", "publication_state_sha256", "publication_state_bytes",
                     "both_app_writers_fenced", "pg_dump_list_ok", "sqlite_integrity_ok",
                     "authenticated_restore_verified", "private_offsite_verified",
                     "offsite_repository", "offsite_reference"})
    need(receipt["format"] == 1 and receipt["target"] == HOST and receipt["project"] == PROJECT,
         "backup scope identity drift")
    need(isinstance(receipt["scope"], list) and len(receipt["scope"]) == len(BACKUP_SCOPE)
         and set(receipt["scope"]) == BACKUP_SCOPE, "backup missing exact required data scope")
    try:
        stamp = datetime.fromisoformat(receipt["captured_utc"].replace("Z", "+00:00"))
        need(stamp.tzinfo is not None, "backup timestamp missing timezone")
        age = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
    except (TypeError, ValueError, AttributeError):
        raise Refused("invalid backup receipt timestamp") from None
    need(-30 <= age <= 900, "backup receipt must be freshly captured under maintenance lock")
    need(receipt["recipient_fingerprint"] == RECOVERY_FP and
         receipt["ciphertext_sha256"] == sealed["sha256"] and
         receipt["ciphertext_bytes"] == sealed["bytes"] and
         receipt["schema_sha256"] == current_schema and
         receipt["publication_state_sha256"] == publication["sha256"] and
         receipt["publication_state_bytes"] == publication["bytes"], "backup receipt mismatch")
    for k in ("both_app_writers_fenced", "pg_dump_list_ok", "sqlite_integrity_ok",
              "authenticated_restore_verified", "private_offsite_verified"):
        need(receipt[k] is True, "backup evidence incomplete")
    need(receipt["offsite_repository"] == "grunvald91/mnebyvpn-backups" and
         isinstance(receipt["offsite_reference"], str) and
         re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", receipt["offsite_reference"]) is not None
         and ".." not in receipt["offsite_reference"].split("/"), "wrong private backup reference")


def verify_schema(receipt, image_id, current_schema, source_records):
    fields(receipt, {"format", "candidate_image_id", "postgres_image_id", "production_schema_sha256",
                     "rehearsal_before_sha256", "rehearsal_after_bot_sha256", "rehearsal_after_web_sha256",
                     "database_source_blobs", "network_mode", "production_data", "real_provider_calls",
                     "init_db_only", "bot_main_started", "web_server_started"})
    need(receipt["format"] == 1 and receipt["candidate_image_id"] == image_id and
         receipt["postgres_image_id"] == DB_IMAGE, "schema rehearsal identity drift")
    need(current_schema == SCHEMA_SHA and
         all(receipt[k] == current_schema for k in ("production_schema_sha256", "rehearsal_before_sha256",
                                                    "rehearsal_after_bot_sha256", "rehearsal_after_web_sha256")),
         "schema changed or isolated rehearsal not equivalent")
    need(receipt["database_source_blobs"] == SCHEMA_BLOBS and
         all(source_records.get(k, {}).get("blob") == v for k, v in SCHEMA_BLOBS.items()),
         "database startup source drift")
    need(receipt["network_mode"] == "none" and receipt["production_data"] is False and
         type(receipt["real_provider_calls"]) is int and receipt["real_provider_calls"] == 0 and
         receipt["init_db_only"] is True and receipt["bot_main_started"] is False and
         receipt["web_server_started"] is False, "schema rehearsal was not isolated")


def verify_image_config(base, candidate):
    """Compare image metadata, not live container environments; never print values."""
    need(base.get("Id") == IMAGE and candidate.get("Id") != IMAGE, "wrong image identity")
    b, c = base.get("Config", {}), candidate.get("Config", {})
    for key in ("User", "Env", "Entrypoint", "Cmd", "WorkingDir", "ExposedPorts",
                "Volumes", "Healthcheck", "StopSignal", "Shell"):
        need(b.get(key) == c.get(key), "candidate runtime image settings drift")


def preview(service, image_id, publication):
    need(service in ("bot", "web") and digest(image_id, "sha256:") and image_id != IMAGE,
         "unsafe preview scope")
    tag = "planeta-flight-release:" + image_id.split(":")[1][:16]
    root = str(ROOT)
    cmd = ["docker", "compose", "--project-name", PROJECT, "--project-directory", root,
           "-f", root + "/compose.yaml", "-f", root + "/compose.data.override.yaml"]
    override = root + "/release.image.override.yaml"
    rollback_override = root + "/release.rollback.override.yaml"
    return {
        "mode": "DRY_RUN_NO_EXECUTION", "apply_authorized": False, "applied": False,
        "host_lock": HOST_LOCK, "selected_service": service, "candidate_tag": tag,
        "image_override_preview": {"services": {service: {"image": tag, "restart": "unless-stopped"}}},
        "rollback_override_preview": {"services": {service: {"image": artifact.BASE_TAG, "restart": "unless-stopped"}}},
        "publication_departure_date": publication["departure_date"],
        "both_publications_acknowledged": publication["both_acknowledged"],
        "proof_order": [
            "independent operator approval and root-owned scoped release principal",
            "exclusive host lock across backup, schema, apply, health, rollback",
            "recheck exact current runtime and source/image provenance",
            "maintenance fence both application writers only, never database",
            "fresh encrypted complete data backup, authenticated restore and private offsite proof",
            "schema-only clone with network none; init_db only; fingerprint unchanged twice",
            "recheck live schema and publication acknowledgement; keep nonselected service unchanged",
            "replace selected app only; stop old before starting new, no duplicate poller",
            "read-only health, same schema, same mounts, valid Telegram egress, no publication replay",
            "on failure stop new then restore previous image; never restore/overwrite database automatically",
        ],
        "apply_preview_not_executed": [
            cmd + ["--profile", "cutover", "stop", service],
            cmd + ["-f", override, "--profile", "cutover", "up", "-d", "--no-deps",
                   "--no-build", "--force-recreate", service],
        ],
        "rollback_preview_not_executed": [
            cmd + ["-f", override, "--profile", "cutover", "stop", service],
            cmd + ["-f", rollback_override, "--profile", "cutover", "up", "-d", "--no-deps", "--no-build",
                   "--force-recreate", service],
        ],
        "live_ddl_commands_generated": False, "database_recreate": False,
        "schema_restore_automatic": False, "force_publication": False,
        "receipt_signatures_and_release_authority_verified": False,
    }
