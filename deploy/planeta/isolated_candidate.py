#!/usr/bin/env python3
"""Disposable GitHub runner only. No production data/credentials or application startup."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import release_artifact as a
import release_sequence as s

HERE=Path(__file__).resolve().parent
OUT=Path(os.environ["RUNNER_TEMP"])/"flight-candidate-evidence"
WORK=Path(os.environ["RUNNER_TEMP"])/"flight-candidate-work"
OLD_PYTHON="sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"
OLD_DB="sha256:8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084"
ACCEPT="application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"

def cmd(*args, capture=False):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None).stdout

def hexsha(raw):
    return "sha256:"+hashlib.sha256(raw).hexdigest()

def get(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}),timeout=60) as r:
        return r.read(),r.headers

def pin(repo,tag,expected_config):
    query=urllib.parse.urlencode({"service":"registry.docker.io","scope":"repository:library/"+repo+":pull"})
    raw,_=get("https://auth.docker.io/token?"+query)
    token=json.loads(raw)["token"]
    hdr={"Authorization":"Bearer "+token,"Accept":ACCEPT}
    origin="https://registry-1.docker.io/v2/library/"+repo
    raw,h=get(origin+"/manifests/"+tag,hdr)
    index=hexsha(raw)
    assert h.get("Docker-Content-Digest")==index
    obj=json.loads(raw)
    if "manifests" in obj:
        rows=[m for m in obj["manifests"] if m.get("platform",{}).get("os")=="linux" and m.get("platform",{}).get("architecture")=="amd64"]
        assert len(rows)==1
        digest=rows[0]["digest"]
        raw,h=get(origin+"/manifests/"+digest,hdr)
        assert hexsha(raw)==digest==h.get("Docker-Content-Digest")
        obj=json.loads(raw)
    else:
        digest=index
    assert digest==tag, "immutable registry manifest drift"
    cfg=obj["config"]["digest"]
    assert cfg==expected_config, "immutable registry config drift"
    raw,_=get(origin+"/blobs/"+cfg,hdr)
    assert hexsha(raw)==cfg
    parsed=json.loads(raw)
    assert (parsed["os"],parsed["architecture"])==("linux","amd64")
    ref="docker.io/library/"+repo+"@"+digest
    cmd("docker","pull","--platform","linux/amd64",ref)
    local=json.loads(cmd("docker","image","inspect",ref,capture=True))[0]
    assert local["Id"]==cfg and local["RootFS"]["Layers"]==parsed["rootfs"]["diff_ids"]
    return {"reference":ref,"immutable_manifest_requested":tag,"index_digest":None,"manifest_digest":digest,"config_digest":cfg,"rootfs_diff_ids":local["RootFS"]["Layers"]}

def wheelhouse(base):
    wheels=WORK/"wheels";wheels.mkdir()
    lock=HERE/"requirements-resolved.txt"
    assert hashlib.sha256(lock.read_bytes()).hexdigest()==a.LOCK_SHA
    cmd("docker","run","--rm","--platform","linux/amd64","-v",str(wheels)+":/wheels","-v",str(lock)+":/input/versions.txt:ro",base["reference"],"python","-m","pip","--isolated","download","--disable-pip-version-check","--index-url","https://pypi.org/simple","--only-binary=:all:","--no-deps","--dest","/wheels","-r","/input/versions.txt")
    pins=[]
    for line in lock.read_text().splitlines():
        name,version=line.split("==")
        raw,_=get("https://pypi.org/pypi/"+urllib.parse.quote(name)+"/"+urllib.parse.quote(version)+"/json")
        urls={x["filename"]:x["digests"]["sha256"] for x in json.loads(raw)["urls"] if x["packagetype"]=="bdist_wheel"}
        matches=[p for p in wheels.glob("*.whl") if p.name in urls]
        assert len(matches)==1,(name,len(matches))
        p=matches[0]; digest=hashlib.sha256(p.read_bytes()).hexdigest()
        assert digest==urls[p.name]
        pins.append({"name":name,"version":version,"filename":p.name,"sha256":digest})
    assert len(pins)==len(list(wheels.iterdir()))==61
    locked="".join(f'{p["name"]}=={p["version"]} --hash=sha256:{p["sha256"]}\n' for p in pins)
    prior=HERE/"requirements-isolated-amd64-hashed.txt"
    assert prior.read_bytes()==locked.encode(), "wheel hash lock drift from source-controlled verified receipt"
    (WORK/"requirements-hashed.txt").write_text(locked)
    (OUT/"requirements-hashed.txt").write_text(locked)
    (OUT/"wheel-receipt.json").write_text(json.dumps(pins,indent=2)+"\n")
    return hashlib.sha256(locked.encode()).hexdigest()

def export_proof(tag,sources,base,archive_hash,manifest_hash,hash_lock):
    path=WORK/(tag.replace(":","-")+".tar")
    cmd("docker","image","save","--output",str(path),tag)
    image=json.loads(cmd("docker","image","inspect",tag,capture=True))[0]
    with tarfile.open(path,"r:") as t:
        members={}
        for m in t:
            name=a.safe_path(m.name);a.need(name not in members and (m.isdir() or m.isfile()),"unsafe export")
            members[name]=m
        rows=a.json_bytes(a.member_bytes(t,members,"manifest.json",1024*1024))
        assert len(rows)==1
        row=rows[0];cfgraw=a.member_bytes(t,members,row["Config"],1024*1024)
        assert hexsha(cfgraw)==image["Id"]
        cfg=a.json_bytes(cfgraw)
        assert (cfg["os"],cfg["architecture"])==("linux","amd64")
        layers=cfg["rootfs"]["diff_ids"]
        assert layers[:len(base["rootfs_diff_ids"])]==base["rootfs_diff_ids"]
        assert len(layers)==len(row["Layers"])
        labels=cfg["config"]["Labels"]
        assert labels["org.opencontainers.image.revision"]==a.SOURCE
        assert labels["flight.release.source-archive-sha256"]==archive_hash
        assert labels["flight.release.source-manifest-sha256"]==manifest_hash
        assert labels["flight.release.wheel-lock-sha256"]==hash_lock
        for i,(name,digest) in enumerate(zip(row["Layers"],layers)):
            a.inspect_layer(t,members[a.safe_path(name)],digest,"copy" if i==len(layers)-1 else None,sources)
    receipt={"image_id":image["Id"],"export_sha256":a.file_sha(path,a.MAX_EXPORT),"bytes":path.stat().st_size,"rootfs_diff_ids":layers,"source_files_verified":len(sources)}
    path.unlink() # retain immutable receipt, not a potentially huge image archive
    return receipt

def main():
    assert os.environ.get("GITHUB_ACTIONS")=="true" and os.environ.get("RUNNER_ENVIRONMENT")=="github-hosted"
    OUT.mkdir(); WORK.mkdir()
    python=pin("python","sha256:c0f2c86bffc717a7b42cb53ff6022ff5f51f25f355ef496fca4b06b316e78fcd","sha256:723f5e668f1236dad0dddf33cafd94cf6761ae91d42885cc04213133fb41d6d9")
    pg=pin("postgres","sha256:73e58c1416f6a41db12def341b6ae0b2da6f279e7a8474c866ea7f81c5634986","sha256:ed7ec702e8139f8857382358c4cdd18602c4f57bfc30e03d7f53ddc1ca3fe4e5")
    print("VERIFIED_OFFICIAL_REGISTRY_CONFIGS",python["config_digest"],pg["config_digest"],flush=True)
    hash_lock=wheelhouse(python)
    archive=WORK/"source.tar"
    a.prepare_archive(Path(os.environ["GITHUB_WORKSPACE"])/"reviewed-source",archive)
    a.prepare_context(archive,WORK/"context")
    manifest,mh=a.manifest();sources,ah=a.verify_source(archive,manifest)
    import shutil
    shutil.move(str(WORK/"wheels"),str(WORK/"context"/"wheels"))
    shutil.copyfile(WORK/"requirements-hashed.txt",WORK/"context"/"requirements-hashed.txt")
    (WORK/"context"/".dockerignore").write_text("")
    dockerfile=f"""FROM {python["reference"]}
WORKDIR /app
COPY requirements-hashed.txt /tmp/requirements-hashed.txt
COPY wheels/ /tmp/wheels/
RUN python -m pip --isolated install --disable-pip-version-check --no-index --no-deps --require-hashes --find-links=/tmp/wheels -r /tmp/requirements-hashed.txt && python -m pip check && rm -rf /tmp/wheels /tmp/requirements-hashed.txt
LABEL org.opencontainers.image.revision="{a.SOURCE}" flight.release.source-archive-sha256="{ah}" flight.release.source-manifest-sha256="{mh}" flight.release.wheel-lock-sha256="{hash_lock}"
COPY source/ /app/
"""
    (WORK/"context"/"Dockerfile").write_text(dockerfile)
    tag="flight-isolated:synthetic"
    cmd("docker","build","--pull=false","--network=none","--platform","linux/amd64","-t",tag,str(WORK/"context"))
    proof=export_proof(tag,sources,python,ah,mh,hash_lock)
    # Verify actual installed distributions without starting application code.
    version_check="import importlib.metadata as m,json; print(json.dumps({x.metadata[\"Name\"].lower().replace(\"_\",\"-\"):x.version for x in m.distributions()}))"
    installed=json.loads(cmd("docker","run","--rm","--network","none",proof["image_id"],"python","-c",version_check,capture=True))
    expected={line.split("==")[0].lower().replace("_","-"):line.split("==")[1] for line in (HERE/"requirements-resolved.txt").read_text().splitlines()}
    assert all(installed.get(k)==v for k,v in expected.items()) and set(installed)-set(expected)<={"pip","setuptools","wheel"}
    # Deliberately distinct immutable rollback image with identical reviewed source,
    # dependency bytes and runtime filesystem, but a different provenance label.
    rollback_context=WORK/"rollback";rollback_context.mkdir()
    (rollback_context/"Dockerfile").write_text("FROM "+tag+"\nLABEL flight.release.synthetic-rollback=true\n")
    cmd("docker","build","--pull=false","--network=none","--platform","linux/amd64","-t","flight-isolated:rollback",str(rollback_context))
    rollback=export_proof("flight-isolated:rollback",sources,python,ah,mh,hash_lock)
    assert rollback["image_id"]!=proof["image_id"] and rollback["rootfs_diff_ids"]==proof["rootfs_diff_ids"]
    print("VERIFIED_CANDIDATE_EXPORT",proof["image_id"],proof["export_sha256"],flush=True)
    print("VERIFIED_ROLLBACK_EXPORT",rollback["image_id"],rollback["export_sha256"],flush=True)
    print("VERIFIED_WHEEL_LOCK_SHA256",hash_lock,flush=True)
    receipt={"purpose":"DISPOSABLE_SYNTHETIC_ONLY_NOT_LIVE_RELEASE_AUTHORITY","source_commit":a.SOURCE,"source_archive_sha256":ah,"source_manifest_sha256":mh,"python":python,"postgres":pg,"exact_old_python_config":python["config_digest"]==OLD_PYTHON,"exact_old_postgres_config":pg["config_digest"]==OLD_DB,"previous_application_image_equivalence":False,"wheel_lock_sha256":hash_lock,"candidate":proof,"rollback":rollback,"exact_61_installed_versions_verified":True,"prior_wheel_artifact_id":18463721272}
    (OUT/"build-receipt.json").write_text(json.dumps(receipt,indent=2)+"\n")
    # Use only disposable data and a private Unix socket; never app startup.
    sock="flight-synthetic-socket";db="flight-synthetic-db"
    cmd("docker","volume","create",sock)
    try:
        cmd("docker","run","-d","--name",db,"--network","none","-e","POSTGRES_USER=flight_schema_rehearsal","-e","POSTGRES_DB=flight_schema_rehearsal","-e","POSTGRES_HOST_AUTH_METHOD=trust","-v",sock+":/var/run/postgresql",pg["reference"],"postgres","-c","listen_addresses=")
        import time
        for _ in range(60):
            p=subprocess.run(["docker","exec",db,"pg_isready","-U","flight_schema_rehearsal","-d","flight_schema_rehearsal"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            if p.returncode==0:break
            time.sleep(1)
        else:raise RuntimeError("disposable PG not ready")
        state=WORK/"synthetic-publication.json"
        now=dt.datetime.now(ZoneInfo("Europe/Moscow"))
        date=(now.date()+dt.timedelta(days=1)).isoformat()
        state.write_text(json.dumps({"channels":{"moscow":{"chat_id":-10001,"last_published_date":date,"last_attempt_status":"published"},"sochi":{"chat_id":-10002,"last_published_date":date,"last_attempt_status":"published"}}}))
        prior=s.publication_state(state.read_bytes(),now)
        def init(image):
            cmd("docker","run","--rm","--network","none","--read-only","--cap-drop","ALL","--security-opt","no-new-privileges:true","--tmpfs","/tmp","-v",sock+":/run/flight-schema-rehearsal:ro","-v",str(state)+":/run/synthetic-publication.json:ro","-v",str(HERE/"rehearse_schema.py")+":/tmp/rehearse_schema.py:ro","-e","FLIGHT_SCHEMA_REHEARSAL=1","-e","BOT_TOKEN=123456:synthetic_rehearsal_only","-e","PYTHONPATH=/app",image,"python","-B","/tmp/rehearse_schema.py")
        def schema():
            raw=subprocess.check_output(["docker","exec",db,"pg_dump","--schema-only","--no-owner","--no-acl","-U","flight_schema_rehearsal","-d","flight_schema_rehearsal"])
            return s.schema_fingerprint(raw)
        # First initialize *synthetic* empty database, then prove idempotency
        # and simulated rollback via distinct immutable images with identical reviewed source.
        init(rollback["image_id"])
        before=schema()
        init(proof["image_id"]); after=schema()
        init(rollback["image_id"]); rolled=schema()
        assert before==after==rolled and s.publication_state(state.read_bytes(),now)==prior
        (OUT/"synthetic-rehearsal.json").write_text(json.dumps({"scope":"synthetic empty DB initialized from distinct rollback image, not live schema; same-source distinct-config image rollback smoke only","schema_before":before,"schema_after":after,"schema_after_rollback":rolled,"publication_state_unchanged":True,"two_synthetic_channels_acknowledged":True,"publication_state_sha256":prior["sha256"],"no_application_startup":True,"candidate_id":proof["image_id"],"rollback_id":rollback["image_id"]},indent=2)+"\n")
        print("SYNTHETIC_NETWORK_NONE_SCHEMA_AND_ROLLBACK_PASS",before,flush=True)
    finally:
        subprocess.run(["docker","rm","-f",db],check=False,stdout=subprocess.DEVNULL)
        subprocess.run(["docker","volume","rm",sock],check=False,stdout=subprocess.DEVNULL)

if __name__=="__main__":
    main()
