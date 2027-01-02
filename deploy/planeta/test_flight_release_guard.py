import copy,unittest
import flight_release_guard as g
def fixture():
 p={"target":g.HOST,"project":g.PROJECT,"compose_files":g.FILES,"intent":"offline-dry-run","source_base":g.BASE,"production_enabled":False,"apply":False,"no_deps":True,"db_mutation":False,"service":"bot","candidate_image_id":"sha256:"+"a"*64,"rollback_image_id":g.IMAGE,"archive_sha256":"b"*64,"overlay_sha256":g.OVERLAYS}
 cs={};cfg={"name":g.PROJECT,"services":{n:{"profiles":["cutover"]} for n in ("bot","web","db")}}
 for n in ("bot","web","db"):
  cs[n]={"Config":{"Labels":{"com.docker.compose.project":g.PROJECT,"com.docker.compose.service":n,"com.docker.compose.project.config_files":",".join(g.FILES[:1] if n=="db" else g.FILES)},"Cmd":["python","-m","bot.main" if n=="bot" else "bot.passenger_web"]},"State":{"Running":True},"Image":g.DB_IMAGE if n=="db" else g.IMAGE,"HostConfig":{"NetworkMode":"host","ReadonlyRootfs":True,"CapDrop":["ALL"],"SecurityOpt":["no-new-privileges:true"]},"Mounts":[{"Destination":"/app/private_cache","RW":True,"Type":"bind"}]}
  if n=="web":cs[n]["Mounts"].append({"Destination":"/run/credentials/profile_kek","RW":False,"Type":"bind"})
  if n=="bot":cs[n]["Mounts"].extend([{"Destination":"/app/data","RW":True,"Type":"bind"},{"Destination":"/app/data/kdmid_entry_rules.csv","RW":False,"Type":"bind"}])
 return p,cs,{8790:{"127.0.0.1"}},cfg
class Tests(unittest.TestCase):
 def test_valid(self):
  x=g.verify_runtime(*fixture());self.assertFalse(x["applied"]);self.assertEqual(x["db_actions"],0)
 def bad(self,edit):
  p,cs,l,cfg=copy.deepcopy(fixture());edit(p,cs,l,cfg)
  with self.assertRaises(g.Refused):g.verify_runtime(p,cs,l,cfg)
 def test_old_hosts(self):
  for ip in ("188.120.254.223","155.212.162.47"):self.bad(lambda p,cs,l,cfg:p.update(target=ip))
 def test_no_db_or_runtime_actions(self):
  for k,v in (("production_enabled",True),("apply",True),("no_deps",False),("db_mutation",True),("service","db")):self.bad(lambda p,cs,l,cfg:p.update({k:v}))
 def test_compose_files(self):self.bad(lambda p,cs,l,cfg:cs["web"]["Config"]["Labels"].update({"com.docker.compose.project.config_files":g.FILES[0]}))
 def test_stale_rollback(self):self.bad(lambda p,cs,l,cfg:cs["bot"].update(Image="sha256:"+"d"*64))
 def test_db_bind(self):self.bad(lambda p,cs,l,cfg:cs["db"]["HostConfig"].update(PortBindings={"5432/tcp":[{}]}))
 def test_credential_rw(self):self.bad(lambda p,cs,l,cfg:cs["web"]["Mounts"][1].update(RW=True))
 def test_rule_file_rw(self):self.bad(lambda p,cs,l,cfg:cs["bot"]["Mounts"][2].update(RW=True))
 def test_wildcard_web(self):self.bad(lambda p,cs,l,cfg:l[8790].add("0.0.0.0"))
 def test_dupe_service(self):self.bad(lambda p,cs,l,cfg:cs.update(bot2=cs["bot"]))
 def test_unreviewed_proxy(self):self.bad(lambda p,cs,l,cfg:p.update(overlay_sha256={}))
 def test_tag(self):self.bad(lambda p,cs,l,cfg:p.update(candidate_image_id="latest"))
 def test_entrypoint_drift(self):self.bad(lambda p,cs,l,cfg:cs["bot"]["Config"].update(Cmd=["sh"]))
 def test_extra_plan_field(self):self.bad(lambda p,cs,l,cfg:p.update(command="docker compose up"))
if __name__=="__main__":unittest.main()
