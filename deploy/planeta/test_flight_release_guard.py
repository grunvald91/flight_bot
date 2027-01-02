import copy
import unittest
import flight_release_guard as g


def fixture():
    p = {"target": g.HOST, "project": g.PROJECT, "compose_files": g.FILES,
         "intent": "offline-dry-run", "source_base": g.BASE, "source_commit": g.artifact.SOURCE,
         "production_enabled": False, "apply": False, "no_deps": True, "db_mutation": False,
         "service": "bot", "candidate_image_id": "sha256:" + "a"*64,
         "rollback_image_id": g.IMAGE, "overlay_sha256": g.OVERLAYS,
         "host_lock": g.sequence.HOST_LOCK, "effective_restart": g.EFFECTIVE_RESTART,
         **{k: "b"*64 for k in g.PROOF_HASHES}}
    cs = {}
    cfg = {"name": g.PROJECT, "services": {}}
    for n in ("bot", "web", "db"):
        cfg["services"][n] = {"profiles": ["cutover"], "restart": "no",
                              "image": "postgres:16" if n == "db" else g.artifact.BASE_TAG}
        cs[n] = {"Config": {"Labels": {"com.docker.compose.project": g.PROJECT,
                    "com.docker.compose.service": n,
                    "com.docker.compose.project.config_files": ",".join(g.FILES[:1] if n == "db" else g.FILES)},
                    "Cmd": ["python", "-m", "bot.main" if n == "bot" else "bot.passenger_web"],
                    "WorkingDir": "/app", "User": "", "Entrypoint": None},
                 "State": {"Running": True, "Health": {"Status": "healthy"}},
                 "Image": g.DB_IMAGE if n == "db" else g.IMAGE,
                 "HostConfig": {"NetworkMode": "host", "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges:true"], "Tmpfs": {"/tmp": ""},
                    "RestartPolicy": {"Name": g.EFFECTIVE_RESTART}},
                 "Mounts": [{"Destination": "/app/private_cache", "RW": True, "Type": "bind",
                             "Source": str(g.ROOT / "private_cache")}]}
        if n == "web":
            cs[n]["Mounts"].append({"Destination": "/run/credentials/profile_kek", "RW": False,
                                    "Type": "bind", "Source": str(g.ROOT / "credentials/profile_kek")})
        elif n == "bot":
            cs[n]["Mounts"].extend([{"Destination": "/app/data", "RW": True, "Type": "bind",
                                     "Source": str(g.ROOT / "data")},
                                    {"Destination": "/app/data/kdmid_entry_rules.csv", "RW": False,
                                     "Type": "bind", "Source": str(g.ROOT / "data/kdmid_entry_rules.csv")}])
        else:
            cs[n]["HostConfig"]["NetworkMode"] = g.DB_NET
            cs[n]["NetworkSettings"] = {"Networks": {g.DB_NET: {"IPAddress": g.DB_ADDR}}}
            cs[n]["Mounts"] = [{"Destination": "/var/lib/postgresql/data", "Type": "volume",
                                "RW": True, "Name": g.DB_VOLUME},
                               {"Destination": "/backup.dump", "Type": "bind",
                                "RW": False, "Source": g.DB_DUMP}]
    return p, cs, {8790: {"127.0.0.1"}}, cfg


class Tests(unittest.TestCase):
    def test_valid(self):
        x = g.verify_runtime(*fixture())
        self.assertFalse(x["applied"])
        self.assertEqual(x["db_actions"], 0)
        self.assertEqual(x["effective_restart"], "unless-stopped")

    def bad(self, edit):
        p, cs, l, cfg = copy.deepcopy(fixture())
        edit(p, cs, l, cfg)
        with self.assertRaises(g.Refused):
            g.verify_runtime(p, cs, l, cfg)

    def test_old_hosts(self):
        for ip in ("188.120.254.223", "155.212.162.47"):
            self.bad(lambda p,cs,l,cfg: p.update(target=ip))

    def test_no_db_or_runtime_actions(self):
        for k,v in (("production_enabled",True),("apply",True),("no_deps",False),("db_mutation",True),("service","db")):
            self.bad(lambda p,cs,l,cfg: p.update({k:v}))

    def test_compose_files(self):
        self.bad(lambda p,cs,l,cfg: cs["web"]["Config"]["Labels"].update(
            {"com.docker.compose.project.config_files":g.FILES[0]}))

    def test_stale_rollback(self):
        self.bad(lambda p,cs,l,cfg: cs["bot"].update(Image="sha256:"+"d"*64))

    def test_db_bind(self):
        self.bad(lambda p,cs,l,cfg: cs["db"]["HostConfig"].update(PortBindings={"5432/tcp":[{}]}))

    def test_credential_rw(self):
        self.bad(lambda p,cs,l,cfg: cs["web"]["Mounts"][1].update(RW=True))

    def test_rule_file_rw(self):
        self.bad(lambda p,cs,l,cfg: cs["bot"]["Mounts"][2].update(RW=True))

    def test_wildcard_web(self):
        self.bad(lambda p,cs,l,cfg: l[8790].add("0.0.0.0"))

    def test_dupe_service(self):
        self.bad(lambda p,cs,l,cfg: cs.update(bot2=cs["bot"]))

    def test_unreviewed_proxy(self):
        self.bad(lambda p,cs,l,cfg: p.update(overlay_sha256={}))

    def test_tag(self):
        self.bad(lambda p,cs,l,cfg: p.update(candidate_image_id="latest"))

    def test_entrypoint_drift(self):
        self.bad(lambda p,cs,l,cfg: cs["bot"]["Config"].update(Cmd=["sh"]))

    def test_extra_plan_field(self):
        self.bad(lambda p,cs,l,cfg: p.update(command="docker compose up"))

    def test_effective_restart_and_common_lock(self):
        self.bad(lambda p,cs,l,cfg: cs["bot"]["HostConfig"]["RestartPolicy"].update(Name="no"))
        self.bad(lambda p,cs,l,cfg: p.update(effective_restart="no"))
        self.bad(lambda p,cs,l,cfg: p.update(host_lock="/tmp/some-other-lock"))

    def test_mount_source_drift(self):
        self.bad(lambda p,cs,l,cfg: cs["bot"]["Mounts"][0].update(Source="/tmp/cache"))
        self.bad(lambda p,cs,l,cfg: cs["web"]["Mounts"][1].update(Source="/tmp/key"))

    def test_db_volume_and_private_address_and_health(self):
        self.bad(lambda p,cs,l,cfg: cs["db"]["Mounts"][0].update(Name="other-db"))
        self.bad(lambda p,cs,l,cfg: cs["db"]["NetworkSettings"]["Networks"][g.DB_NET].update(IPAddress="172.31.82.3"))
        self.bad(lambda p,cs,l,cfg: cs["db"]["State"]["Health"].update(Status="unhealthy"))

    def test_proof_and_source_and_candidate_distinct(self):
        self.bad(lambda p,cs,l,cfg: p.update(source_commit=g.BASE))
        self.bad(lambda p,cs,l,cfg: p.update(candidate_image_id=g.IMAGE))
        self.bad(lambda p,cs,l,cfg: p.update(schema_receipt_sha256="0"*64))

if __name__ == "__main__":
    unittest.main()
