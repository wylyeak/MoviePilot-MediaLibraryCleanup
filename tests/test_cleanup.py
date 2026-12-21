"""Run with python3 -B tests/test_cleanup.py on a supported Linux host."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1]/"plugins.v3"/"medialibrarycleanup"
sys.path.insert(0, str(MODULE))
import cleanup as worker


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root/"data"
        self.home = self.root/"state"
        self.home.mkdir()
        self.cfg = dict(limit=10, drop=30, grace=0, days=30, videos=True,
                        nfo=True, images=True, empty=True, subtitles=False, mappings=[])
        self.files = []
        for n in ("one", "two"):
            src = self.data/n/"download"
            lib = self.data/n/"media"
            src.mkdir(parents=True)
            (lib/"电影").mkdir(parents=True)
            self.cfg["mappings"].append(dict(source=str(src), library=str(lib), categories=["电影"]))
            a, b = src/"file.mp4", lib/"电影"/"file.mp4"
            a.write_bytes(b"fixture")
            os.link(a,b)
            self.files.append((a,b))
        dev = self.root.stat().st_dev
        self.dev = f"{os.major(dev)}:{os.minor(dev)}"
        self.table = {self.root:[("ext4","disk","/",self.dev)]}
        for key, value in dict(home=self.home, state=self.home/"owners.json",
                               mount_table=lambda:self.table).items():
            m = patch.object(worker,key,value)
            m.start()
            self.addCleanup(m.stop)
        worker.configure(self.cfg)

    def test_alias(self):
        src,lib = self.files[0]
        for path in (src.parent,lib.parents[1]):
            self.table[path]=[("ext4","disk","/same",self.dev)]
        with self.assertRaises(RuntimeError):
            worker.mounts()

    def test_mounts(self):
        pins = worker.mounts()
        self.table[self.data]=[("zfs","pool","/",self.dev)]
        with self.assertRaises(RuntimeError):
            worker.validate_pins(pins,worker.mounts())
        del self.table[self.data]
        for path in [self.files[0][0].parent,self.files[0][1].parents[1]]:
            self.table[path]=[("ext4","disk",str(path),self.dev)]
        self.assertEqual(len(worker.mounts()),3)

    def test_missing_or_nested(self):
        self.table[self.files[0][1].parent]=[("ext4","disk","/",self.dev)]
        with self.assertRaises(RuntimeError):
            worker.mounts()
        self.table={Path("/"):[("ext4","disk","/",self.dev)]}
        with self.assertRaises(RuntimeError):
            worker.mounts()

    def test_wrong_device(self):
        self.table[self.data]=[("ext4","disk","/data","0:0")]
        with self.assertRaises(RuntimeError):
            worker.mounts()

    def test_overlap(self):
        for path in [self.home, self.files[1][1].parent, self.data]:
            self.cfg["mappings"][0]["source"]=str(path)
            worker.configure(self.cfg)
            with self.assertRaises(RuntimeError):
                worker.mounts()

    def test_shared_source(self):
        src = self.files[0][0].parent
        self.cfg["mappings"][1]["source"]=str(src)
        worker.configure(self.cfg)
        worker.mounts()
        os.link(self.files[1][1],src/"second.mp4")
        self.assertEqual(worker.inventory()[str(self.files[1][1])][1],[str(src/"second.mp4")])

    def test_symlink(self):
        alias = self.root/"alias"
        alias.symlink_to(self.files[0][0].parent)
        self.cfg["mappings"][0]["source"]=str(alias)
        worker.configure(self.cfg)
        with self.assertRaises(RuntimeError):
            worker.mounts()

    def test_source_removed_from_settings(self):
        self.assertEqual(self.child("--apply").returncode,0)
        self.cfg["mappings"].pop()
        r=self.child("--apply")
        self.assertNotEqual(r.returncode,0)
        self.assertIn("缺少原下载映射",r.stderr)
        self.assertTrue(all(b.exists() for _,b in self.files))

    def test_no_cross_pair_baseline(self):
        a,b=self.files[0]
        a.unlink()
        os.link(b,self.files[1][0].parent/"other.mp4")
        r=self.child("--apply")
        self.assertNotEqual(r.returncode,0)
        self.assertIn("缺少可验证",r.stderr)
        self.assertFalse(worker.state.exists())

    def test_cross_pair(self):
        other=self.files[1][1].parent/"other.mp4"
        os.link(self.files[0][0],other)
        self.assertEqual(worker.inventory()[str(other)][1],[])

    def test_protected(self):
        for bad in ("relative", "/a/../b", "/data/pic", "/"):
            self.cfg["mappings"][0]["source"]=bad
            with self.assertRaises(RuntimeError):
                worker.configure(self.cfg)

    def child(self, mode):
        # Install the real kernel restrictions only in an isolated child.
        code = """
import sys, json, os
from pathlib import Path
import cleanup as w
w.home=Path(sys.argv[1])
w.state=w.home/'owners.json'
w.mount_table=lambda:{w.home.parent:[('ext4','disk','/',sys.argv[2])]}
if sys.argv[3]=='readonly':
    w.configure(json.load(sys.stdin))
    w.mounts()
    w.protect(True)
    for src in w.source_for.values():
        p=src/'file.mp4'
        for op in [lambda:p.write_bytes(b'oops'), p.unlink, lambda:p.chmod(0o600)]:
            try: op()
            except PermissionError: continue
            raise AssertionError('source mutation allowed')
else:
    w.main(sys.argv[3])
"""
        return subprocess.run([sys.executable,"-B","-c",code,str(self.home),self.dev,mode],
                              cwd=MODULE,input=json.dumps(self.cfg),text=True,
                              capture_output=True,timeout=20)

    def test_readonly(self):
        r=self.child("readonly")
        self.assertEqual(r.returncode,0,r.stderr)

    def test_end_to_end(self):
        a,b=self.files[0]
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertTrue(b.exists())
        a.unlink()
        r=self.child("--preview")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn("候选",r.stdout)
        self.assertTrue(b.exists())
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertFalse(b.exists())
        self.assertTrue(all(p.exists() for p in self.files[1]))


if __name__=="__main__":
    unittest.main()
