import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import release_artifact as a

FILES = {"bot/main.py": b"print('synthetic')\n", "database/models.py": b"x=1\n",
         "data/cities.json": b"[]", "tests/test_x.py": b"assert True\n",
         "pytest.ini": b"[pytest]\n", "requirements.txt": b"# synthetic\n"}

def records_for(files):
    return {name: {"path": name, "blob": hashlib.sha1(b"blob " + str(len(data)).encode() +
            bytes([0]) + data).hexdigest(), "mode": "100644", "size": len(data)}
            for name, data in files.items()}

def tar_bytes(entries):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as t:
        for name, data, mode, kind in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.type = kind
            if kind == tarfile.REGTYPE:
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
            else:
                info.linkname = "other"
                t.addfile(info)
    return out.getvalue()

def file_entry(name, data, mode=0o644, kind=tarfile.REGTYPE):
    return name, data, mode, kind


class ArtifactTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.archive = self.root/"source.tar"
        self.records = records_for(FILES)
        self.entries = [file_entry("source/"+name,data) for name,data in FILES.items()]
        self.archive.write_bytes(tar_bytes(self.entries))

    def tearDown(self):
        self.temp.cleanup()

    def test_reviewed_manifest_and_lock(self):
        records, mh = a.manifest()
        self.assertEqual(len(records),162)
        self.assertEqual(records["bot/telegram_transport.py"]["mode"],"100644")
        self.assertEqual(a.file_sha(a.HERE/"requirements-resolved.txt",65536),a.LOCK_SHA)
        self.assertEqual(len(mh),64)

    def test_source_correspondence(self):
        found, ah = a.verify_source(self.archive,self.records)
        self.assertEqual(set(found),set(FILES))
        self.assertEqual(found["database/models.py"]["sha256"],a.sha256(FILES["database/models.py"]))
        self.assertEqual(ah,a.sha256(self.archive.read_bytes()))

    def test_source_rejects_unreviewed_or_changed_or_omitted_file(self):
        cases = [self.entries + [file_entry("source/bot/evil.py",b"evil")],
                 self.entries[:-1], [file_entry("source/bot/main.py",b"changed")] + self.entries[1:],
                 self.entries + [file_entry("source/bot/main.py",FILES["bot/main.py"])]]
        for e in cases:
            self.archive.write_bytes(tar_bytes(e))
            with self.assertRaises(a.Refused):
                a.verify_source(self.archive,self.records)

    def test_source_rejects_traversal_link_mode_and_symlink_archive(self):
        for bad in (file_entry("../escape",b"x"),
                    file_entry("source/bot/main.py",b"",kind=tarfile.SYMTYPE),
                    file_entry("source/bot/main.py",FILES["bot/main.py"],0o755)):
            self.archive.write_bytes(tar_bytes([bad]+self.entries[1:]))
            with self.assertRaises(a.Refused):
                a.verify_source(self.archive,self.records)
        link=self.root/"link";link.symlink_to(self.archive)
        with self.assertRaises(a.Refused):
            a.verify_source(link,self.records)

    def test_prepare_archive_uses_git_object_not_modified_worktree(self):
        repo=self.root/"git";repo.mkdir()
        subprocess.run(["git","init","-q",str(repo)],check=True)
        for name,data in FILES.items():
            p=repo/name;p.parent.mkdir(exist_ok=True);p.write_bytes(data)
        subprocess.run(["git","-C",str(repo),"add","."],check=True)
        subprocess.run(["git","-C",str(repo),"-c","user.name=fixture","-c","user.email=fixture@example.test",
                        "commit","-qm","synthetic"],check=True)
        commit=subprocess.check_output(["git","-C",str(repo),"rev-parse","HEAD"],text=True).strip()
        (repo/"bot/main.py").write_text("dirty worktree")
        out=self.root/"git-source.tar"
        with patch.object(a,"SOURCE",commit),patch.object(a,"manifest",return_value=(self.records,"1"*64)):
            ah=a.prepare_archive(repo,out)
        result,_=a.verify_source(out,self.records)
        self.assertEqual(result["bot/main.py"]["sha256"],a.sha256(FILES["bot/main.py"]))
        self.assertEqual(len(ah),64)

    def test_prepare_context_has_only_reviewed_files_and_recipe(self):
        out=self.root/"ctx"
        with patch.object(a,"manifest",return_value=(self.records,"1"*64)):
            r=a.prepare_context(self.archive,out)
        self.assertFalse(r["build_executed"])
        self.assertEqual({p.relative_to(out/"source").as_posix() for p in (out/"source").rglob("*") if p.is_file()},set(FILES))
        self.assertTrue((out/"Dockerfile").is_file())
        with patch.object(a,"manifest",return_value=(self.records,"1"*64)),self.assertRaises(a.Refused):
            a.prepare_context(self.archive,out)

    def image(self, *, extra=None, missing_whiteout=False, wrong_label=False, wrong_diff=False,
              wrong_base=False, gzip_copy=False, omitted_file=False):
        source,ah=a.verify_source(self.archive,self.records)
        mh="2"*64
        base=tar_bytes([file_entry("base/synthetic",b"base")])
        white=[file_entry("app/.wh."+root,b"") for root in a.ROOTS]
        if missing_whiteout:white=white[:-1]
        removal=tar_bytes(white)
        copied=[file_entry("app/"+name,data) for name,data in FILES.items()]
        if omitted_file:copied=copied[:-1]
        if extra:copied.append(file_entry("app/evil",extra))
        copy_layer=tar_bytes(copied)
        diff=["sha256:"+a.sha256(x) for x in (base,removal,copy_layer)]
        base_layers=diff[:1]
        if wrong_base:base_layers=["sha256:"+"f"*64]
        if wrong_diff:diff[2]="sha256:"+"e"*64
        labels={"org.opencontainers.image.source":"https://github.com/"+a.REPO,
                "org.opencontainers.image.revision":a.SOURCE,
                "flight.release.source-archive-sha256":ah,
                "flight.release.source-manifest-sha256":mh,
                "flight.release.dependency-lock-sha256":a.LOCK_SHA,
                "flight.release.base-image-id":a.BASE_IMAGE}
        if wrong_label:labels["org.opencontainers.image.revision"]="wrong"
        config=json.dumps({"architecture":"amd64","os":"linux",
                           "rootfs":{"diff_ids":diff},"config":{"Labels":labels}}).encode()
        names=["layer0.tar","layer1.tar","layer2.tar"]
        manifest=json.dumps([{"Config":"config.json","Layers":names}]).encode()
        outer=self.root/"image.tar"
        samples=[file_entry("manifest.json",manifest),file_entry("config.json",config),
                 file_entry(names[0],base),file_entry(names[1],removal),
                 file_entry(names[2],gzip.compress(copy_layer) if gzip_copy else copy_layer)]
        outer.write_bytes(tar_bytes(samples))
        return outer,"sha256:"+a.sha256(config),source,ah,mh,base_layers

    def test_image_matches_id_base_layers_and_all_source_content(self):
        for gz in (False,True):
            path,img,source,ah,mh,base=self.image(gzip_copy=gz)
            result=a.verify_image_export(path,img,source,ah,mh,base_layers=base)
            self.assertEqual(result["source_files_verified"],len(FILES))
            self.assertEqual(result["image_id"],img)

    def test_image_rejects_wrong_id_missing_whiteout_and_unsafe_contents(self):
        for opts in ({},{"extra":b"unreviewed"},{"missing_whiteout":True},{"omitted_file":True},
                     {"wrong_label":True},{"wrong_diff":True},{"wrong_base":True}):
            path,img,src,ah,mh,base=self.image(**opts)
            if not opts:img="sha256:"+"f"*64
            with self.assertRaises(a.Refused):
                a.verify_image_export(path,img,src,ah,mh,base_layers=base)

if __name__=="__main__":
    unittest.main()
