#!/usr/bin/env python3
"""Planeta Flight local read-only release guard, no SSH, no Docker writes."""
import argparse,hashlib,json,pathlib,re,subprocess,sys

HOST="62.173.154.194"
KEY="AAAAC3NzaC1lZDI1NTE5AAAAICKPg929ZjIGv9QtH7NF9dnoFDvFI31fWFbxRodnCWKh"
PROJECT="planeta-flight-prod-candidate"
ROOT=pathlib.Path("/root/migration-20270101/staging/flight-prod-candidate")
BASE="49f2ececcce873f146e8cef90a181730787de1fb"
IMAGE="sha256:ac90ccc18f288fd30da38602c534dd64472c4e73b5528b0ab804fb1a1bd80836"
DB_IMAGE="sha256:8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084"
FILES=[str(ROOT/"compose.yaml"),str(ROOT/"compose.data.override.yaml")]
OVERLAYS={"bot/main.py":"dd8955e255c90e4bf62f84fb271c60aed7a2507b08e5611eb57ae78c24ce4ade","bot/widgets/browse.py":"d631ff96cc681c38374f30327948161e649f7d2bffb9d5e5ec5ba48c846a3d1d","bot/telegram_transport.py":"5a4afac639548d37adb15e29ad8ce7e93c06ce7f11acfb68dead341f50ac29b4"}
class Refused(ValueError):pass
def need(ok,label):
 if not ok:raise Refused(label)
def fields(o,allowed):need(isinstance(o,dict) and set(o)==set(allowed),"invalid redacted plan fields")
def digest(v,prefix=""):
 return isinstance(v,str) and re.fullmatch(prefix+"[0-9a-f]{64}",v) is not None and v!=prefix+"0"*64
def pairs(x):
 d={}
 for k,v in x:need(k not in d,"duplicate JSON key");d[k]=v
 return d
def filehash(path):
 h=hashlib.sha256()
 with path.open("rb") as f:
  for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
 return h.hexdigest()
def run(argv):
 try:return subprocess.check_output(argv,stderr=subprocess.DEVNULL,timeout=30,text=True)
 except Exception:raise Refused("local metadata command failed") from None
def verify_plan(p):
 fields(p,{"target","project","compose_files","intent","source_base","production_enabled","apply","no_deps","db_mutation","service","candidate_image_id","rollback_image_id","archive_sha256","overlay_sha256"})
 need(p["target"]==HOST and p["project"]==PROJECT and p["compose_files"]==FILES,"wrong target/project/compose")
 need(p["intent"]=="offline-dry-run" and p["production_enabled"] is False and p["apply"] is False and p["no_deps"] is True and p["db_mutation"] is False,"unsafe release intent")
 need(p["source_base"]==BASE and p["overlay_sha256"]==OVERLAYS,"unreviewed source or proxy overlay")
 need(p["service"] in ("bot","web"),"only one application service")
 need(digest(p["candidate_image_id"],"sha256:") and p["rollback_image_id"]==IMAGE and digest(p["archive_sha256"]),"invalid candidate/rollback/source digest")
def verify_runtime(p,containers,listeners,cfg):
 verify_plan(p)
 need(cfg.get("name")==PROJECT and set(cfg.get("services",{}))=={"bot","web","db"},"compose inventory drift")
 need(set(containers)=={"bot","web","db"},"runtime inventory drift")
 for name,c in containers.items():
  labels=c.get("Config",{}).get("Labels",{})
  need(labels.get("com.docker.compose.project")==PROJECT and labels.get("com.docker.compose.service")==name,"runtime identity drift")
  expected=FILES[:1] if name=="db" else FILES
  need(labels.get("com.docker.compose.project.config_files","").split(",")==expected,"actual compose files drift")
  need(c.get("State",{}).get("Running") is True,"existing service not running")
  need(c.get("Image")==(DB_IMAGE if name=="db" else IMAGE),"current image drift")
  hc=c.get("HostConfig",{})
  if name=="db":
   need(not any(hc.get("PortBindings",{}).values()),"DB published unexpectedly")
   continue
  need(cfg["services"][name].get("profiles")==["cutover"],"app profile drift")
  need(hc.get("NetworkMode")=="host" and hc.get("ReadonlyRootfs") is True and "ALL" in hc.get("CapDrop",[]) and any(x.startswith("no-new-privileges") for x in hc.get("SecurityOpt",[])),"app isolation drift")
  command=["python","-m","bot.main" if name=="bot" else "bot.passenger_web"]
  need(c.get("Config",{}).get("Cmd")==command,"entrypoint drift")
  mounts=c.get("Mounts",[])
  expected_mounts={"/app/private_cache":True}
  if name=="web":expected_mounts["/run/credentials/profile_kek"]=False
  else:expected_mounts.update({"/app/data":True,"/app/data/kdmid_entry_rules.csv":False})
  need(len(mounts)==len(expected_mounts) and {m.get("Destination") for m in mounts}==set(expected_mounts),"mount scope drift")
  for m in mounts:need(m.get("RW") is expected_mounts[m["Destination"]] and m.get("Type")=="bind","mount access drift")
 need(listeners.get(8790)=={"127.0.0.1"},"web loopback bind drift")
 return {"result":"DRY_RUN_VALIDATED","target":HOST,"project":PROJECT,"service":p["service"],"profile":"cutover","candidate_image_id":p["candidate_image_id"],"rollback_image_id":IMAGE,"production_enabled":False,"applied":False,"db_actions":0,"network_actions":0}
def collect():
 need(pathlib.Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()[1]==KEY,"not pinned Planeta host")
 for path in map(pathlib.Path,FILES):need(path.is_file() and path.resolve()==path,"unsafe compose path")
 args=["docker","compose","--project-name",PROJECT,"--project-directory",str(ROOT),"-f",FILES[0],"-f",FILES[1],"--profile","*","config","--format","json"]
 cfg=json.loads(run(args));ids=run(["docker","ps","-aq","--filter","label=com.docker.compose.project="+PROJECT]).split()
 need(ids and all(re.fullmatch(r"[a-f0-9]{12,64}",x) for x in ids),"invalid container identity")
 containers={}
 for c in json.loads(run(["docker","inspect",*ids])):
  n=c.get("Config",{}).get("Labels",{}).get("com.docker.compose.service")
  need(n in ("bot","web","db") and n not in containers,"unexpected or duplicate service");containers[n]=c
 listeners={}
 for line in run(["ss","-H","-ltn"]).splitlines():
  f=line.split()
  if len(f)<5:continue
  addr,sep,port=f[3].rpartition(":")
  if sep and port.isdigit():listeners.setdefault(int(port),set()).add(addr)
 return containers,listeners,cfg
def main():
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument("--plan",required=True,type=pathlib.Path);parser.add_argument("--source-root",required=True,type=pathlib.Path);parser.add_argument("--source-archive",required=True,type=pathlib.Path);a=parser.parse_args()
 need(a.plan.is_file() and not a.plan.is_symlink() and a.plan.stat().st_size<=65536,"unsafe plan")
 p=json.loads(a.plan.read_text(),object_pairs_hook=pairs);verify_plan(p)
 need(a.source_archive.is_file() and not a.source_archive.is_symlink() and filehash(a.source_archive)==p["archive_sha256"],"source archive digest mismatch")
 need(a.source_root.is_dir() and a.source_root.resolve()==a.source_root,"unsafe source root")
 for path,sha in OVERLAYS.items():
  f=a.source_root/path;need(f.is_file() and f.resolve()==f and filehash(f)==sha,"source overlay digest mismatch")
 result=verify_runtime(p,*collect());image=json.loads(run(["docker","image","inspect",p["candidate_image_id"]]))
 need(len(image)==1 and image[0].get("Id")==p["candidate_image_id"],"candidate immutable image missing")
 result.update(artifact_bytes_verified=True,local_target_metadata_verified=True,candidate_image_present=True,apply_command_generated=False)
 print(json.dumps(result,indent=2))
if __name__=="__main__":
 try:main()
 except Refused as e:print("FLIGHT_DRY_RUN_REFUSED: "+str(e),file=sys.stderr);sys.exit(2)
 except Exception:print("FLIGHT_DRY_RUN_REFUSED: invalid local metadata",file=sys.stderr);sys.exit(2)
