#!/usr/bin/env python3
"""Offline Flight source/context/image-export verifier. No Docker/SSH/API calls."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile

HERE = Path(__file__).resolve().parent
SOURCE = "4e746a34229f1622e01cd9ddb5e2eda83e6c047b"
REPO = "grunvald91/flight_bot"
BASE_IMAGE = "sha256:ac90ccc18f288fd30da38602c534dd64472c4e73b5528b0ab804fb1a1bd80836"
BASE_TAG = "planeta-flight-clean:49f2ece-proxy"
BASE_LAYERS = [
    "sha256:5b11032656790007429937b1b817bd11c005fbae30d9dc7733e7fadbe47c8f92",
    "sha256:b6acbce72696d172637ac57a33944636932e891e6893a5e57b39112403c611a9",
    "sha256:73d1522365e9043532eca237c2fb0a75517baf98522504b948000c2766400eb5",
    "sha256:457314a949a5d884fa2e812da4471eae05455cec6119a15dce8b2bfe2e44b451",
    "sha256:22aa6e6bd658f7c7115b09a69543f111ae504b868c8de791cd847bec8cb90500",
    "sha256:020a9d8f4154e12adf17f16272269879c92f6608126bf69931d83ac10acb07f7",
    "sha256:9475b3c49e0ae5bb626b2693d652fe021b09400327f0a48d97b6b7985115f2e8",
    "sha256:ffb7434eaf637467f1b4b71d35e8f7630e981c241aa3ac52680b0f99edceb18e",
    "sha256:71205728ed58b2ecdf25d738f4790ef12b51bd1ae6c8e44880d03785f2ce974d",
    "sha256:9b33fa98f5e2cbb8ec25eb1a199a16c99394eefeae35cf3e15df919ad91dbef5",
    "sha256:8961e9a65a092ace7b842e13c3f5b95ed6de46a23e6afbe6ca9fa7c1e39ffbc5",
    "sha256:86de806308ddb60a6326f0664335cec80aaeb468617dd73ecb255b7463a78258",
    "sha256:0caa120a7b561011293a3d31837b68029c50148619ed8ac43e98123725b987b9",
    "sha256:c60f2264899842b392a343c033127e56fa8a9105145d01aba18098ea4b13fe77",
    "sha256:c57242c3fdc8dca73b5ecd08143a2c8072b30b809bc3a0f8fd2c7dcc0cd0cf1a"
]
LOCK_SHA = "a09165d3f9787381ae55394101cc131c90435e0690e6c445296f4b75d7f1ecfe"
ROOTS = ("bot", "database", "data", "tests", "pytest.ini", "requirements.txt")
MAX_SOURCE = 32 * 1024**2
MAX_LAYER = 2 * 1024**3
MAX_EXPORT = 4 * 1024**3

class Refused(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise Refused(reason)


def unique(pairs):
    out = {}
    for key, value in pairs:
        need(key not in out, "duplicate JSON key")
        out[key] = value
    return out


def json_bytes(raw):
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (TypeError, ValueError, UnicodeError):
        raise Refused("invalid JSON document") from None


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def file_sha(path, bound):
    need(path.is_file() and path.resolve() == path and 0 < path.stat().st_size <= bound,
         "unsafe artifact file")
    before = path.stat()
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    after = path.stat()
    need((before.st_ino, before.st_size, before.st_mtime_ns) ==
         (after.st_ino, after.st_size, after.st_mtime_ns), "artifact changed")
    return h.hexdigest()


def safe_path(name):
    need(isinstance(name, str) and 0 < len(name) <= 500, "invalid tar path")
    if name.startswith("./"):
        name = name[2:]
    name = name.rstrip("/")
    p = PurePosixPath(name)
    need(name and not p.is_absolute() and p.as_posix() == name
         and all(x not in ("", ".", "..") for x in name.split("/"))
         and "\\" not in name and "\x00" not in name, "unsafe tar path")
    return name


def source_path(name):
    return (name in ROOTS[-2:] or
            any(name.startswith(root + "/") for root in ROOTS[:4]))


def allowed_dirs(files, prefix=""):
    return {str(p) for n in files for p in PurePosixPath(prefix + n).parents
            if str(p) != "."}


def manifest(path=HERE / "source-manifest.json"):
    path = path.resolve(strict=True)
    raw = path.read_bytes()
    need(len(raw) <= MAX_SOURCE, "oversized source manifest")
    data = json_bytes(raw)
    need(set(data) == {"format", "source_commit", "source_repository", "files"}
         and data["format"] == 1 and data["source_commit"] == SOURCE
         and data["source_repository"] == REPO, "wrong reviewed source manifest")
    records = {}
    for item in data["files"]:
        need(set(item) == {"path", "blob", "mode", "size"}, "invalid manifest record")
        name = safe_path(item["path"])
        need(source_path(name) and name not in records and
             not any(x.startswith(".") for x in name.split("/")) and
             item["mode"] in ("100644", "100755") and
             type(item["size"]) is int and 0 <= item["size"] <= MAX_SOURCE and
             re.fullmatch(r"[a-f0-9]{40}", item["blob"]) is not None,
             "unsafe manifest source record")
        records[name] = item
    need(records and len(records) <= 5000 and
         sum(x["size"] for x in records.values()) <= MAX_SOURCE, "manifest size/scope")
    need(all(any(n == root or n.startswith(root + "/") for n in records) for root in ROOTS),
         "incomplete runtime source roots")
    return records, sha256(raw)


def verify_source(path, records):
    path = path.absolute()
    archive_hash = file_sha(path, MAX_SOURCE)
    found = {}
    dirs = allowed_dirs(records, "source/")
    with tarfile.open(path, "r:") as t:
        seen = set()
        for m in t:
            name = safe_path(m.name)
            need(name not in seen, "duplicate source archive entry")
            seen.add(name)
            if m.isdir():
                need(name in dirs, "unexpected source directory")
                continue
            need(m.isfile() and name.startswith("source/"), "nonregular source archive entry")
            rel = name.removeprefix("source/")
            spec = records.get(rel)
            need(spec is not None and m.size == spec["size"] and
                 m.mode & 0o777 == int(spec["mode"][-3:], 8), "source file metadata mismatch")
            raw = t.extractfile(m).read()
            blob = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + bytes([0]) + raw).hexdigest()
            need(blob == spec["blob"], "source Git blob mismatch")
            found[rel] = {"sha256": sha256(raw), "size": len(raw), "mode": m.mode & 0o777}
    need(set(found) == set(records), "source archive incomplete")
    need(file_sha(path, MAX_SOURCE) == archive_hash, "source archive changed")
    return found, archive_hash


def prepare_archive(repo, destination):
    repo = repo.resolve(strict=True)
    destination = destination.absolute()
    need(not destination.exists() and destination.parent.resolve() == destination.parent,
         "archive destination must be new and canonical")
    records, _ = manifest()
    # Exact Git object only; NEVER archive a working tree or a live server directory.
    check = subprocess.run(["git", "-C", str(repo), "rev-parse", SOURCE + "^{commit}"],
                           capture_output=True, text=True, check=True, timeout=10)
    need(check.stdout.strip() == SOURCE, "reviewed source commit unavailable")
    created = False
    try:
        with destination.open("xb") as out:
            created = True
            subprocess.run(["git", "-C", str(repo), "-c", "tar.umask=0022", "archive", "--format=tar", "--prefix=source/",
                            SOURCE, *ROOTS], stdout=out, stderr=subprocess.DEVNULL,
                           check=True, timeout=60)
        return verify_source(destination, records)[1]
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def prepare_context(archive, destination):
    records, manifest_hash = manifest()
    files, archive_hash = verify_source(archive, records)
    destination = destination.absolute()
    need(not destination.exists() and destination.parent.resolve() == destination.parent,
         "build context must be new and canonical")
    need(file_sha(HERE / "requirements-resolved.txt", 65536) == LOCK_SHA, "dependency lock drift")
    destination.mkdir(mode=0o700)
    # No tar.extract/all; only reviewed regular paths into a newly created root.
    with tarfile.open(archive, "r:") as t:
        for m in t:
            if not m.isfile():
                continue
            name = safe_path(m.name)
            rel = name.removeprefix("source/")
            need(rel in files, "source context drift")
            raw = t.extractfile(m).read()
            need(sha256(raw) == files[rel]["sha256"], "source changed before extraction")
            out = destination / name
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("xb") as f:
                f.write(raw)
            out.chmod(files[rel]["mode"])
    (destination / "Dockerfile").write_bytes((HERE / "Dockerfile.app-only").read_bytes())
    (destination / ".dockerignore").write_text("*\n!Dockerfile\n!source/\n!source/**\n")
    return {"source_archive_sha256": archive_hash, "source_manifest_sha256": manifest_hash,
            "dependency_lock_sha256": LOCK_SHA, "base_image_id": BASE_IMAGE,
            "build_executed": False, "source_files": len(files)}


def member_bytes(t, members, path, limit):
    m = members.get(safe_path(path))
    need(m is not None and m.isfile() and 0 < m.size <= limit, "missing/oversized image member")
    return t.extractfile(m).read()


class HashReader:
    def __init__(self, stream):
        self.stream = stream
        self.hash = hashlib.sha256()
        self.count = 0

    def read(self, size=1024 * 1024):
        # tarfile stream reads are bounded; prohibit unbounded decompression.
        if size < 0:
            raise Refused("unbounded layer read")
        data = self.stream.read(size)
        self.count += len(data)
        need(self.count <= MAX_LAYER, "uncompressed layer exceeds bound")
        self.hash.update(data)
        return data


def inspect_layer(t, member, expected_digest, mode, files):
    raw = t.extractfile(member)
    magic = raw.read(2)
    raw.seek(0)
    stream = gzip.GzipFile(fileobj=raw) if magic == b"\x1f\x8b" else raw
    reader = HashReader(stream)
    if mode:
        seen, whiteouts, found = set(), set(), {}
        dirs = allowed_dirs(files, "app/")
        expected_whiteouts = {"app/.wh." + r for r in ROOTS}
        with tarfile.open(fileobj=reader, mode="r|") as layer:
            for m in layer:
                name = safe_path(m.name)
                need(name not in seen, "duplicate image layer entry")
                seen.add(name)
                if m.isdir():
                    need(name in ({"app"} if mode == "remove" else dirs),
                         "unexpected image directory change")
                elif mode == "remove":
                    need(name in expected_whiteouts and m.size == 0 and
                         (m.isfile() or (m.ischr() and m.devmajor == m.devminor == 0)),
                         "unexpected app-removal layer change")
                    whiteouts.add(name)
                else:
                    need(name.startswith("app/") and m.isfile(), "nonregular image source entry")
                    rel = name.removeprefix("app/")
                    spec = files.get(rel)
                    need(spec is not None and m.size == spec["size"] and
                         m.mode & 0o777 == spec["mode"], "image source metadata drift")
                    data = layer.extractfile(m).read()
                    need(sha256(data) == spec["sha256"], "image source content drift")
                    found[rel] = True
        need(whiteouts == expected_whiteouts if mode == "remove" else set(found) == set(files),
             "image did not replace the complete reviewed source")
    while reader.read():
        pass
    need("sha256:" + reader.hash.hexdigest() == expected_digest, "image layer digest mismatch")


def verify_image_export(path, image_id, sources, archive_hash, manifest_hash, *, base_layers=None):
    path = path.absolute()
    need(re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) is not None, "invalid image ID")
    export_hash = file_sha(path, MAX_EXPORT)
    expected_base = BASE_LAYERS if base_layers is None else base_layers
    with tarfile.open(path, "r:") as t:
        members = {}
        for m in t:
            name = safe_path(m.name)
            need(name not in members and (m.isdir() or m.isfile()), "unsafe image export entry")
            members[name] = m
        need(len(members) <= 10000, "too many image export entries")
        rows = json_bytes(member_bytes(t, members, "manifest.json", 1024 * 1024))
        need(isinstance(rows, list) and len(rows) == 1, "exactly one image required")
        row = rows[0]
        config = member_bytes(t, members, row["Config"], 1024 * 1024)
        need("sha256:" + sha256(config) == image_id, "image config does not match immutable ID")
        cfg = json_bytes(config)
        need(cfg.get("architecture") == "amd64" and cfg.get("os") == "linux", "wrong image platform")
        diff_ids = cfg.get("rootfs", {}).get("diff_ids", [])
        layers = row.get("Layers", [])
        need(len(diff_ids) == len(layers) == len(expected_base) + 2
             and diff_ids[:len(expected_base)] == expected_base
             and len(set(layers)) == len(layers), "candidate image lineage drift")
        labels = cfg.get("config", {}).get("Labels") or {}
        expected = {"org.opencontainers.image.source": "https://github.com/" + REPO,
                    "org.opencontainers.image.revision": SOURCE,
                    "flight.release.source-archive-sha256": archive_hash,
                    "flight.release.source-manifest-sha256": manifest_hash,
                    "flight.release.dependency-lock-sha256": LOCK_SHA,
                    "flight.release.base-image-id": BASE_IMAGE}
        need(all(labels.get(k) == v for k, v in expected.items()), "candidate provenance labels drift")
        for i, (name, digest) in enumerate(zip(layers, diff_ids)):
            need(re.fullmatch(r"sha256:[a-f0-9]{64}", digest) is not None, "invalid layer digest")
            m = members.get(safe_path(name))
            need(m is not None and m.isfile() and 0 < m.size <= MAX_LAYER, "missing layer")
            mode = "remove" if i == len(layers)-2 else "copy" if i == len(layers)-1 else None
            inspect_layer(t, m, digest, mode, sources)
    need(file_sha(path, MAX_EXPORT) == export_hash, "image export changed")
    return {"image_id": image_id, "image_export_sha256": export_hash,
            "source_files_verified": len(sources), "base_layers_verified": len(expected_base)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    a = sub.add_parser("archive")
    a.add_argument("--repo", type=Path, required=True)
    a.add_argument("--output", type=Path, required=True)
    c = sub.add_parser("context")
    c.add_argument("--archive", type=Path, required=True)
    c.add_argument("--output", type=Path, required=True)
    v = sub.add_parser("verify-image")
    v.add_argument("--archive", type=Path, required=True)
    v.add_argument("--image-export", type=Path, required=True)
    v.add_argument("--image-id", required=True)
    args = p.parse_args()
    if args.command == "archive":
        result = {"source_archive_sha256": prepare_archive(args.repo, args.output)}
    elif args.command == "context":
        result = prepare_context(args.archive, args.output)
    else:
        records, mh = manifest()
        files, ah = verify_source(args.archive, records)
        result = verify_image_export(args.image_export, args.image_id, files, ah, mh)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        raise SystemExit("FLIGHT_ARTIFACT_REFUSED: " + str(exc)) from None
    except Exception:
        raise SystemExit("FLIGHT_ARTIFACT_REFUSED: invalid artifact or local input") from None
