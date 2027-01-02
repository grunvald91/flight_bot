import base64
import copy
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import struct
import tempfile
import unittest
import release_artifact as a
import release_sequence as s
import rehearse_schema as rehearsal

NOW=datetime(2027,1,2,12,0,tzinfo=timezone.utc)
IMG="sha256:"+"a"*64
PUB={"channels":{"moscow":{"chat_id":-100001,"last_published_date":"2027-01-03","last_attempt_status":"published"},
                 "sochi":{"chat_id":-100002,"last_published_date":"2027-01-03","last_attempt_status":"published"}}}
def raw(obj):return json.dumps(obj).encode()

def backup(publication,sealed):
    return {"format":1,"target":s.HOST,"project":s.PROJECT,"captured_utc":NOW.isoformat().replace("+00:00","Z"),
            "scope":sorted(s.BACKUP_SCOPE),"ciphertext_sha256":sealed["sha256"],"ciphertext_bytes":sealed["bytes"],
            "recipient_fingerprint":s.RECOVERY_FP,"schema_sha256":s.SCHEMA_SHA,
            "publication_state_sha256":publication["sha256"],"publication_state_bytes":publication["bytes"],
            "both_app_writers_fenced":True,"pg_dump_list_ok":True,"sqlite_integrity_ok":True,
            "authenticated_restore_verified":True,"private_offsite_verified":True,
            "offsite_repository":"grunvald91/mnebyvpn-backups","offsite_reference":"synthetic-flight-archive"}

def schema():
    return {"format":1,"candidate_image_id":IMG,"postgres_image_id":s.DB_IMAGE,
            "production_schema_sha256":s.SCHEMA_SHA,"rehearsal_before_sha256":s.SCHEMA_SHA,
            "rehearsal_after_bot_sha256":s.SCHEMA_SHA,"rehearsal_after_web_sha256":s.SCHEMA_SHA,
            "database_source_blobs":s.SCHEMA_BLOBS,"network_mode":"none","production_data":False,
            "real_provider_calls":0,"init_db_only":True,"bot_main_started":False,"web_server_started":False}

class ProofTests(unittest.TestCase):
    def test_publication_ack_and_hash(self):
        st=s.publication_state(raw(PUB),NOW)
        self.assertTrue(st["both_acknowledged"])
        self.assertEqual(st["departure_date"],"2027-01-03")
        self.assertEqual(st["sha256"],a.sha256(raw(PUB)))

    def test_publication_refuses_missing_stale_or_duplicate_bindings(self):
        for change in (
            lambda x:x["channels"].pop("sochi"),
            lambda x:x["channels"]["moscow"].update(last_published_date="2027-01-02"),
            lambda x:x["channels"]["sochi"].update(last_attempt_status="no_valid_fares"),
            lambda x:x["channels"]["sochi"].update(chat_id=-100001),
        ):
            data=copy.deepcopy(PUB);change(data)
            with self.assertRaises(s.Refused):s.publication_state(raw(data),NOW)

    def test_schema_fingerprint_normalizes_only_random_tokens(self):
        first=b"\\restrict abc\nCREATE TABLE public.synthetic (id integer);\n\\unrestrict abc\n"
        second=b"\\restrict xyz\nCREATE TABLE public.synthetic (id integer);\n\\unrestrict xyz\n"
        self.assertEqual(s.schema_fingerprint(first),s.schema_fingerprint(second))
        self.assertNotEqual(s.schema_fingerprint(first),s.schema_fingerprint(second.replace(b"integer",b"text")))
        with self.assertRaises(s.Refused):s.schema_fingerprint(first+b"COPY public.synthetic FROM stdin;\n")

    def test_schema_receipt_refuses_any_live_or_changed_schema(self):
        rec,_=a.manifest()
        s.verify_schema(schema(),IMG,s.SCHEMA_SHA,rec)
        for k,v in (("network_mode","host"),("production_data",True),("real_provider_calls",1),
                    ("bot_main_started",True),("web_server_started",True),
                    ("rehearsal_after_bot_sha256","f"*64),("candidate_image_id","sha256:"+"b"*64)):
            bad={**schema(),k:v}
            with self.assertRaises(s.Refused):s.verify_schema(bad,IMG,s.SCHEMA_SHA,rec)
        with self.assertRaises(s.Refused):s.verify_schema(schema(),IMG,"f"*64,rec)
        bad=copy.deepcopy(rec);bad["database/models.py"]["blob"]="f"*40
        with self.assertRaises(s.Refused):s.verify_schema(schema(),IMG,s.SCHEMA_SHA,bad)

    def test_backup_receipt_exact_fresh_scope_and_publication(self):
        publication=s.publication_state(raw(PUB),NOW)
        sealed={"sha256":"b"*64,"bytes":1000}
        b=backup(publication,sealed)
        s.verify_backup(b,sealed,publication,s.SCHEMA_SHA,NOW)
        cases=({"captured_utc":(NOW-timedelta(minutes=16)).isoformat()},
               {"scope":sorted(s.BACKUP_SCOPE-{"private_cache/channel_publication.json"})},
               {"publication_state_sha256":"f"*64},{"both_app_writers_fenced":False},
               {"authenticated_restore_verified":False},{"private_offsite_verified":False},
               {"ciphertext_bytes":999},{"offsite_repository":"public/repo"},
               {"recipient_fingerprint":"f"*64})
        for change in cases:
            with self.assertRaises(s.Refused):
                s.verify_backup({**b,**change},sealed,publication,s.SCHEMA_SHA,NOW)

    def test_sealed_header_and_hash_not_plaintext(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp).resolve()/"backup.mnebak"
            header={"format":"MNEBYVPN-SEALED-V1","key_fingerprint_sha256":s.RECOVERY_FP,
                    "encrypted_data_key":base64.b64encode(b"x"*384).decode(),
                    "nonce":base64.b64encode(b"z"*12).decode(),"cipher":"AES-256-GCM",
                    "key_wrap":"RSA-OAEP-SHA256"}
            def put(h,payload=b"ciphertext"+b"x"*16):
                r=raw(h);p.write_bytes(b"MNEBYVPN-SEALED-V1\n"+struct.pack(">I",len(r))+r+payload)
            put(header)
            self.assertEqual(s.sealed_header(p)["sha256"],a.sha256(p.read_bytes()))
            put({**header,"key_fingerprint_sha256":"f"*64})
            with self.assertRaises(s.Refused):s.sealed_header(p)
            p.write_bytes(b"plaintext")
            with self.assertRaises(s.Refused):s.sealed_header(p)

    def test_preview_scope_lock_restart_and_rollback_never_db(self):
        st=s.publication_state(raw(PUB),NOW)
        for service in ("bot","web"):
            r=s.preview(service,IMG,st)
            self.assertEqual(r["host_lock"],"/run/lock/planeta-cd-host.lock")
            self.assertFalse(r["applied"]);self.assertFalse(r["apply_authorized"])
            self.assertFalse(r["force_publication"])
            self.assertFalse(r["schema_restore_automatic"])
            self.assertEqual(list(r["image_override_preview"]["services"]),[service])
            self.assertEqual(r["image_override_preview"]["services"][service]["restart"],"unless-stopped")
            self.assertEqual(r["rollback_override_preview"]["services"][service]["restart"],"unless-stopped")
            for cmd in r["apply_preview_not_executed"]+r["rollback_preview_not_executed"]:
                self.assertEqual(cmd[-1],service)
                self.assertNotIn("down",cmd);self.assertNotIn("--build",cmd)
            self.assertIn("--no-deps",r["apply_preview_not_executed"][1])
            self.assertIn("--no-deps",r["rollback_preview_not_executed"][1])
        with self.assertRaises(s.Refused):s.preview("db",IMG,st)

    def test_image_config_cannot_add_secret_env_or_change_entrypoint(self):
        conf={"Env":["PATH=/usr/local/bin"],"Cmd":["python","-m","bot.main"],"WorkingDir":"/app","User":""}
        base={"Id":s.IMAGE,"Config":conf}
        candidate={"Id":IMG,"Config":copy.deepcopy(conf)}
        s.verify_image_config(base,candidate)
        candidate["Config"]["Env"].append("UNREVIEWED=value")
        with self.assertRaises(s.Refused):s.verify_image_config(base,candidate)

    def test_rehearsal_guard_forbids_real_network_or_provider_token(self):
        env={"FLIGHT_SCHEMA_REHEARSAL":"1","BOT_TOKEN":rehearsal.FAKE_TOKEN}
        rehearsal.check_isolation(env,["lo"],True)
        for e,interfaces,ok in ((env,["lo","eth0"],True),(env,["lo"],False),
                                ({**env,"BOT_TOKEN":"real"},["lo"],True),
                                ({**env,"TELEGRAM_PROXY_URL":"http://synthetic"},["lo"],True),
                                ({**env,"DATABASE_URL":"unreviewed"},["lo"],True)):
            with self.assertRaises(rehearsal.Refused):rehearsal.check_isolation(e,interfaces,ok)

if __name__=="__main__":
    unittest.main()
