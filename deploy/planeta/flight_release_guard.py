#!/usr/bin/env python3
"""Planeta Flight full local read-only release guard. Never executes apply/rollback."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import release_artifact as artifact
import release_sequence as sequence

HOST = sequence.HOST
KEY = "AAAAC3NzaC1lZDI1NTE5AAAAICKPg929ZjIGv9QtH7NF9dnoFDvFI31fWFbxRodnCWKh"
PROJECT = sequence.PROJECT
ROOT = sequence.ROOT
BASE = "49f2ececcce873f146e8cef90a181730787de1fb"
IMAGE = artifact.BASE_IMAGE
DB_IMAGE = sequence.DB_IMAGE
FILES = [str(ROOT/"compose.yaml"), str(ROOT/"compose.data.override.yaml")]
COMPOSE_HASHES = ["ce979473ae970faa9036b02753faf902d76f21a79554d630a0b68944ab2a1c5f",
                  "546f938e3a01529a444f9eee59c68a7a54957494cfe20e750c97d0d2d931b6f2"]
OVERLAYS = {"bot/main.py": "dd8955e255c90e4bf62f84fb271c60aed7a2507b08e5611eb57ae78c24ce4ade",
            "bot/widgets/browse.py": "d631ff96cc681c38374f30327948161e649f7d2bffb9d5e5ec5ba48c846a3d1d",
            "bot/telegram_transport.py": "5a4afac639548d37adb15e29ad8ce7e93c06ce7f11acfb68dead341f50ac29b4"}
EFFECTIVE_RESTART = "unless-stopped"
DB_VOLUME = PROJECT + "_flight_db"
DB_NET = PROJECT + "_data"
DB_ADDR = "172.31.82.2"
DB_DUMP = "/root/migration-20270101/restore/ru188-supplement-20270101T120105Z/postgres/0/2.dump"
PROOF_HASHES = {"archive_sha256", "source_manifest_sha256", "image_export_sha256",
                "backup_receipt_sha256", "backup_ciphertext_sha256", "schema_receipt_sha256",
                "publication_state_sha256"}

class Refused(ValueError):
    pass


def need(ok, label):
    if not ok:
        raise Refused(label)


def fields(o, allowed):
    need(isinstance(o, dict) and set(o) == set(allowed), "invalid redacted plan fields")


def digest(v, prefix=""):
    return sequence.digest(v, prefix)


def run(argv):
    try:
        return subprocess.check_output(argv, stderr=subprocess.DEVNULL, timeout=30, text=True)
    except Exception:
        raise Refused("local metadata command failed") from None


def verify_plan(p):
    fields(p, {"target", "project", "compose_files", "intent", "source_base", "source_commit",
               "production_enabled", "apply", "no_deps", "db_mutation", "service",
               "candidate_image_id", "rollback_image_id", "overlay_sha256", "host_lock",
               "effective_restart"} | PROOF_HASHES)
    need(p["target"] == HOST and p["project"] == PROJECT and p["compose_files"] == FILES,
         "wrong target/project/compose")
    need(p["intent"] == "offline-dry-run" and p["production_enabled"] is False
         and p["apply"] is False and p["no_deps"] is True and p["db_mutation"] is False,
         "unsafe release intent")
    need(p["source_base"] == BASE and p["source_commit"] == artifact.SOURCE
         and p["overlay_sha256"] == OVERLAYS, "unreviewed source or proxy overlay")
    need(p["host_lock"] == sequence.HOST_LOCK and p["effective_restart"] == EFFECTIVE_RESTART,
         "host lock or effective restart policy drift")
    need(p["service"] in ("bot", "web"), "only one application service")
    need(digest(p["candidate_image_id"], "sha256:") and p["candidate_image_id"] != IMAGE
         and p["rollback_image_id"] == IMAGE and all(digest(p[k]) for k in PROOF_HASHES),
         "invalid candidate/rollback/proof digest")


def verify_runtime(p, containers, listeners, cfg):
    verify_plan(p)
    need(cfg.get("name") == PROJECT and set(cfg.get("services", {})) == {"bot", "web", "db"},
         "compose inventory drift")
    need(set(containers) == {"bot", "web", "db"}, "runtime inventory drift")
    for name, c in containers.items():
        cc = c.get("Config", {})
        labels = cc.get("Labels", {})
        hc = c.get("HostConfig", {})
        state = c.get("State", {})
        conf = cfg["services"][name]
        need(labels.get("com.docker.compose.project") == PROJECT and
             labels.get("com.docker.compose.service") == name, "runtime identity drift")
        expected = FILES[:1] if name == "db" else FILES
        need(labels.get("com.docker.compose.project.config_files", "").split(",") == expected,
             "actual compose files drift")
        need(state.get("Running") is True and c.get("Image") == (DB_IMAGE if name == "db" else IMAGE),
             "existing service not running or current image drift")
        # Source YAML still says 'no'; preserve the actual post-cutover runtime policy.
        need(conf.get("restart") == "no" and
             hc.get("RestartPolicy", {}).get("Name") == EFFECTIVE_RESTART,
             "effective restart policy drift")
        mounts = c.get("Mounts", [])
        if name == "db":
            need(conf.get("image") == "postgres:16" and state.get("Health", {}).get("Status") == "healthy"
                 and not any((hc.get("PortBindings") or {}).values())
                 and hc.get("NetworkMode") == DB_NET and
                 c.get("NetworkSettings", {}).get("Networks", {}).get(DB_NET, {}).get("IPAddress") == DB_ADDR,
                 "database runtime drift")
            expected_db = {"/var/lib/postgresql/data": ("volume", DB_VOLUME, True),
                           "/backup.dump": ("bind", DB_DUMP, False)}
            actual_db = {m.get("Destination"): (m.get("Type"),
                         m.get("Name") if m.get("Type") == "volume" else m.get("Source"),
                         m.get("RW")) for m in mounts}
            need(len(mounts) == 2 and actual_db == expected_db, "database volume identity drift")
            continue
        need(conf.get("profiles") == ["cutover"] and conf.get("image") == artifact.BASE_TAG,
             "app compose image/profile drift")
        need(hc.get("NetworkMode") == "host" and hc.get("ReadonlyRootfs") is True and
             hc.get("CapDrop") == ["ALL"] and hc.get("SecurityOpt") == ["no-new-privileges:true"]
             and set((hc.get("Tmpfs") or {})) == {"/tmp"},
             "app container isolation drift")
        command = ["python", "-m", "bot.main" if name == "bot" else "bot.passenger_web"]
        need(cc.get("Cmd") == command and cc.get("WorkingDir") == "/app"
             and cc.get("Entrypoint") is None and cc.get("User") == "",
             "app entrypoint/image user drift")
        expected_mounts = {"/app/private_cache": (str(ROOT/"private_cache"), True)}
        if name == "web":
            expected_mounts["/run/credentials/profile_kek"] = (str(ROOT/"credentials/profile_kek"), False)
        else:
            expected_mounts.update({"/app/data": (str(ROOT/"data"), True),
                                    "/app/data/kdmid_entry_rules.csv": (str(ROOT/"data/kdmid_entry_rules.csv"), False)})
        actual_mounts = {m.get("Destination"): (m.get("Source"), m.get("RW")) for m in mounts}
        need(len(mounts) == len(expected_mounts) and actual_mounts == expected_mounts
             and all(m.get("Type") == "bind" for m in mounts), "mount source/access drift")
    need(listeners.get(8790) == {"127.0.0.1"}, "web loopback bind drift")
    return {"result": "DRY_RUN_VALIDATED", "target": HOST, "project": PROJECT,
            "service": p["service"], "profile": "cutover", "candidate_image_id": p["candidate_image_id"],
            "rollback_image_id": IMAGE, "effective_restart": EFFECTIVE_RESTART,
            "production_enabled": False, "applied": False, "db_actions": 0, "network_actions": 0}


def collect():
    need(Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()[1] == KEY,
         "not pinned Planeta host")
    for name, sha in zip(FILES, COMPOSE_HASHES):
        path = Path(name)
        need(path.is_file() and path.resolve() == path and artifact.file_sha(path, 65536) == sha,
             "compose byte identity drift")
    args = ["docker", "compose", "--project-name", PROJECT, "--project-directory", str(ROOT),
            "-f", FILES[0], "-f", FILES[1], "--profile", "*", "config", "--format", "json"]
    cfg = artifact.json_bytes(run(args))
    ids = run(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + PROJECT]).split()
    need(ids and all(re.fullmatch(r"[a-f0-9]{12,64}", x) for x in ids), "invalid container identity")
    containers = {}
    for c in artifact.json_bytes(run(["docker", "inspect", *ids])):
        n = c.get("Config", {}).get("Labels", {}).get("com.docker.compose.service")
        need(n in ("bot", "web", "db") and n not in containers, "unexpected or duplicate service")
        containers[n] = c
    listeners = {}
    for line in run(["ss", "-H", "-ltn"]).splitlines():
        f = line.split()
        if len(f) < 5:
            continue
        addr, sep, port = f[3].rpartition(":")
        if sep and port.isdigit():
            listeners.setdefault(int(port), set()).add(addr)
    return containers, listeners, cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("plan", "source-archive", "image-export", "backup-receipt", "backup-ciphertext", "schema-receipt"):
        parser.add_argument("--" + key, required=True, type=Path)
    a = parser.parse_args()
    p = artifact.json_bytes(sequence.read_small(a.plan))
    verify_plan(p)
    records, mh = artifact.manifest()
    sources, ah = artifact.verify_source(a.source_archive, records)
    need(ah == p["archive_sha256"] and mh == p["source_manifest_sha256"]
         and all(sources.get(k, {}).get("sha256") == v for k, v in OVERLAYS.items()),
         "source artifact/overlay digest mismatch")
    need(artifact.file_sha(artifact.HERE/"requirements-resolved.txt", 65536) == artifact.LOCK_SHA,
         "dependency lock drift")
    image_proof = artifact.verify_image_export(a.image_export, p["candidate_image_id"], sources, ah, mh)
    need(image_proof["image_export_sha256"] == p["image_export_sha256"], "image export hash mismatch")
    result = verify_runtime(p, *collect())
    preview_tag = "planeta-flight-release:" + p["candidate_image_id"].split(":")[1][:16]
    images = artifact.json_bytes(run(["docker", "image", "inspect", artifact.BASE_TAG, preview_tag]))
    need(len(images) == 2 and images[0].get("Id") == IMAGE and
         images[1].get("Id") == p["candidate_image_id"], "candidate/rollback tag does not resolve to pinned immutable ID")
    sequence.verify_image_config(*images)
    schema = sequence.actual_schema()
    publication = sequence.publication_state(sequence.read_small(ROOT/"private_cache/channel_publication.json", 32768))
    need(publication["sha256"] == p["publication_state_sha256"], "publication state changed")
    receipt_raw = sequence.read_small(a.backup_receipt)
    schema_raw = sequence.read_small(a.schema_receipt)
    need(artifact.sha256(receipt_raw) == p["backup_receipt_sha256"]
         and artifact.sha256(schema_raw) == p["schema_receipt_sha256"], "receipt digest mismatch")
    sealed = sequence.sealed_header(a.backup_ciphertext)
    need(sealed["sha256"] == p["backup_ciphertext_sha256"], "sealed backup digest mismatch")
    sequence.verify_backup(artifact.json_bytes(receipt_raw), sealed, publication, schema)
    sequence.verify_schema(artifact.json_bytes(schema_raw), p["candidate_image_id"], schema, records)
    result.update(source_image_provenance_verified=True,
                  candidate_export_verified=True, local_target_metadata_verified=True,
                  backup_receipt_consistent=True, isolated_schema_receipt_consistent=True,
                  independent_signature_or_release_authority_not_verified=True,
                  preview=sequence.preview(p["service"], p["candidate_image_id"], publication))
    print(json.dumps(result, indent=2))

if __name__ == "__main__":
    try:
        main()
    except (Refused, artifact.Refused, sequence.Refused) as e:
        print("FLIGHT_DRY_RUN_REFUSED: " + str(e), file=sys.stderr)
        sys.exit(2)
    except Exception:
        print("FLIGHT_DRY_RUN_REFUSED: invalid local metadata or proof", file=sys.stderr)
        sys.exit(2)
