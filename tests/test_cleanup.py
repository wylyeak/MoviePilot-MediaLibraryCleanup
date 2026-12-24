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

    def candidates(self, count):
        self.cfg["limit"] = 60
        src, lib = self.files[0]
        paths = []
        for i in range(count):
            a,b = src.with_name(f"{i}.mp4"),lib.with_name(f"{i}.mp4")
            a.write_bytes(b"video")
            os.link(a,b)
            paths.append((a,b))
        r = self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        for a,_ in paths:
            a.unlink()
        return [b for _,b in paths]

    def test_over_limit(self):
        n = 69
        paths = self.candidates(n)
        baseline = worker.state.read_bytes()
        for mode,code in [("--preview",0),("--apply",3)]:
            r = self.child(mode)
            self.assertEqual(r.returncode,code,r.stderr)
            self.assertIn(f"LIMIT_EXCEEDED {n} 60",r.stderr)
            self.assertEqual({x[3:] for x in r.stdout.splitlines() if x.startswith("候选 ")},set(map(str,paths)))
            self.assertEqual(worker.state.read_bytes(),baseline)
            self.assertTrue(all(p.exists() for p in paths))
            self.assertFalse(list(self.home.glob("delete-*")))

    def test_one_over(self):
        paths = self.candidates(61)
        self.assertEqual(self.child("--apply").returncode,3)
        self.assertTrue(all(p.exists() for p in paths))

    def check_allowed(self, n):
        paths = self.candidates(n)
        baseline = worker.state.read_bytes()
        r = self.child("--preview")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertNotIn("LIMIT_EXCEEDED",r.stderr)
        self.assertEqual(worker.state.read_bytes(),baseline)
        r = self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertTrue(all(not p.exists() for p in paths))
        self.assertEqual(json.loads(worker.state.read_text())["count"],2)

    def test_at_limit(self):
        self.check_allowed(60)

    def test_below_limit(self):
        self.check_allowed(59)

    def set_count(self, count):
        row = json.loads(worker.state.read_text())
        row["count"] = count
        worker.state.write_text(json.dumps(row))

    def test_zero_limit_only(self):
        paths = self.candidates(69)
        self.cfg.update(limit="0",drop=20)
        saved = worker.state.read_bytes()
        r = self.child("--preview")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(r.stdout.count("候选 /"),69)
        self.assertNotIn("LIMIT_EXCEEDED",r.stderr)
        self.assertEqual(worker.state.read_bytes(),saved)
        self.assertTrue(all(p.exists() for p in paths))
        r = self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertTrue(all(not p.exists() for p in paths))

    def test_zero_drop_only(self):
        paths = self.candidates(61)
        self.set_count(100)
        self.cfg.update(limit=60,drop="0")
        saved = worker.state.read_bytes()
        self.assertEqual(self.child("--apply").returncode,3)
        self.assertEqual(worker.state.read_bytes(),saved)
        self.assertTrue(all(p.exists() for p in paths))
        self.cfg["limit"]=61
        self.assertEqual(self.child("--apply").returncode,0)
        self.assertTrue(all(not p.exists() for p in paths))

    def test_both_zero(self):
        paths = self.candidates(69)
        self.set_count(100)
        self.cfg.update(limit=0,drop=0)
        saved = worker.state.read_bytes()
        r = self.child("--preview")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(worker.state.read_bytes(),saved)
        self.assertTrue(all(p.exists() for p in paths))
        r = self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertTrue(all(not p.exists() for p in paths))
        self.assertTrue(all(a.exists() and b.exists() for a,b in self.files))

    def test_drop_boundary(self):
        paths = self.candidates(6)
        self.cfg.update(limit=0,drop=20)
        self.set_count(11)
        saved = worker.state.read_bytes()
        for mode in ("--preview","--apply"):
            r = self.child(mode)
            self.assertNotEqual(r.returncode,0)
            self.assertIn("媒体库数量异常减少",r.stderr)
            self.assertEqual(worker.state.read_bytes(),saved)
            self.assertTrue(all(p.exists() for p in paths))
        self.set_count(10)
        self.assertEqual(self.child("--apply").returncode,0)
        self.assertTrue(all(not p.exists() for p in paths))

    def test_invalid_numbers(self):
        for key,high in (("limit",500),("drop",99),("days",3650),("grace",8760)):
            cfg = self.cfg.copy()
            cfg.pop(key)
            with self.assertRaises(RuntimeError):
                worker.configure(cfg)
            for value in [None,""," ","00" if key in ("limit","drop") else "-0",True,False,0.0,-1,"abc","0.0",high+1]:
                with self.subTest(key=key,value=value),self.assertRaises(RuntimeError):
                    worker.configure(dict(cfg,**{key:value}))
            worker.configure(dict(cfg,**{key:str(high)}))
        with self.assertRaises(RuntimeError):
            worker.configure(dict(self.cfg,days="0"))

    def test_plugin(self):
        import importlib.util
        from unittest.mock import Mock
        spec = importlib.util.spec_from_file_location("fixture_plugin",MODULE/"__init__.py")
        plugin = importlib.util.module_from_spec(spec)
        modules = {name:Mock() for name in ("app.sdk.plugin","app.sdk.logging","app.schemas.types","apscheduler.triggers.cron")}
        modules["app.sdk.plugin"]._PluginBase = object
        with patch.dict(sys.modules,modules):
            spec.loader.exec_module(plugin)
        plugin.DATA = self.home
        obj = plugin.MediaLibraryCleanup()
        obj.init_plugin(dict(enabled=True,preview=False,details=False))
        obj.system_pairs = lambda: self.cfg["mappings"]
        obj.post_message = Mock()
        paths = self.candidates(69)
        preview,apply = self.child("--preview"),self.child("--apply")
        with patch.object(plugin,"subprocess",Mock()) as proc:
            proc.TimeoutExpired = subprocess.TimeoutExpired
            proc.run.return_value = preview
            ok = obj.manual_preview()
            self.assertTrue(ok["success"])
            page = json.dumps(obj.get_page(),ensure_ascii=False)
            self.assertIn("预览警告",page)
            self.assertTrue(all("候选 "+str(p) in page for p in paths))
            before = obj.post_message.call_count
            proc.run.return_value = preview
            self.assertEqual(obj.manual_preview(silent=True),ok)
            self.assertEqual(obj.post_message.call_count,before)
            self.assertTrue(obj.cfg["notify_error"])
            proc.run.return_value = apply
            blocked = obj.manual_run()
            self.assertFalse(blocked["success"])
            for response in (ok,blocked):
                self.assertEqual(set(response),{"success","message","data"})
                self.assertRegex(response["message"],"69.*60.*未删除任何文件")
            with self.assertRaisesRegex(RuntimeError,"69.*60"):
                obj.run()
            self.assertIn("清理已中止",obj.post_message.call_args.kwargs["text"])
            proc.run.return_value = subprocess.CompletedProcess([],1,"已删除 示例.mp4",apply.stderr+"其他异常")
            failure = obj.manual_run()
            self.assertFalse(failure["success"])
            self.assertNotIn("未删除",failure["message"])
            proc.run.side_effect = subprocess.TimeoutExpired([],300)
            self.assertNotIn("未删除",obj.manual_run()["message"])
            for key in ("days","limit","drop","grace"):
                obj.init_plugin(dict(enabled=True,preview=False,**{key:"" if key!="days" else "0"}))
                proc.run.reset_mock()
                for method in (obj.manual_run,obj.manual_preview):
                    response = method()
                    self.assertFalse(response["success"])
                    self.assertIn(plugin.NUMBER_FIELDS[key][0],response["message"])
                with self.assertRaisesRegex(RuntimeError,"配置无效"):
                    obj.run()
                proc.run.assert_not_called()
            obj.init_plugin(dict(enabled=True,preview=False,limit="0",drop="0"))
            with patch.object(obj,"execute",return_value={"success":True,"output":"完成"}) as execute:
                for method,mode in [(obj.manual_preview,True),(obj.manual_run,False),(obj.run,False)]:
                    method()
                    execute.assert_called_with(obj.cfg,mode)
            obj.stop_service()
            disabled = obj.manual_run()
            self.assertFalse(disabled["success"])
            self.assertEqual(set(disabled),set(ok))

    def show(self, keep=False):
        src,lib=self.files[0]
        folder=lib.parent/"Example (2026)"/"Season 1"
        folder.mkdir(parents=True)
        a=src.with_name("episode.mp4")
        p=folder/"Show S01E01.mp4"
        a.write_bytes(b"video")
        os.link(a,p)
        if keep:
            os.link(src,folder/"Show S01E02.mp4")
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        a.unlink()
        return p

    def preview_digest(self):
        r=self.child("--preview")
        self.assertEqual(r.returncode,0,r.stderr)
        return r.stdout.strip().splitlines()[-1].split()[-1]

    def test_linked_show_art(self):
        p=self.show()
        folder=p.parent
        pairs=[(folder/"poster.jpg",folder.parent/"season01-poster.jpg"),
               (folder.parent/"backdrop.jpg",folder.parent/"fanart.jpg")]
        for a,b in pairs:
            a.write_bytes(b"art")
            os.link(a,b)
        self.cfg["expected_plan"]=self.preview_digest()
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn("删除合计 1 视频 4 附属文件",r.stdout)
        self.assertFalse(folder.parent.exists())

    def test_external_art_link(self):
        p=self.show()
        a=p.parent/"poster.jpg"
        b=p.parent.parent/"season01-poster.jpg"
        x=self.files[0][0].with_name("poster.jpg")
        a.write_bytes(b"art")
        os.link(a,b)
        os.link(a,x)
        before=x.stat()
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertFalse(p.exists())
        self.assertEqual(r.stdout.count("保留附属文件"),2)
        self.assertTrue(a.exists() and b.exists() and x.exists())
        self.assertEqual(x.read_bytes(),b"art")
        self.assertEqual(x.stat().st_ctime_ns,before.st_ctime_ns)

    def test_retained_episode(self):
        p=self.show(keep=True)
        art=p.parent/"poster.jpg"
        art.write_bytes(b"art")
        os.link(art,p.parent.parent/"season01-poster.jpg")
        os.link(art,p.with_suffix(".jpg"))
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn("保留附属文件",r.stdout)
        self.assertFalse(p.exists())
        self.assertEqual(art.stat().st_nlink,3)
        self.assertTrue((p.parent/"Show S01E02.mp4").exists())

    def test_video_link_stays(self):
        p=self.show()
        os.link(p,p.parent/"other.mp4")
        r=self.child("--apply")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(p.stat().st_nlink,2)
        self.assertFalse(list(self.home.glob("delete-*")))

    def test_symlink_art(self):
        p=self.show()
        x=self.files[0][0]
        p.with_suffix(".jpg").symlink_to(x)
        r=self.child("--apply")
        self.assertNotEqual(r.returncode,0)
        self.assertTrue(p.exists() and x.exists())

    def test_preview_changed(self):
        p=self.show()
        a=p.with_suffix(".jpg")
        a.write_bytes(b"art")
        self.cfg["expected_plan"]=self.preview_digest()
        before=worker.state.read_bytes()
        a.write_bytes(b"changed")
        r=self.child("--apply")
        self.assertNotEqual(r.returncode,0)
        self.assertIn("预览与执行清单不一致",r.stderr)
        self.assertEqual(before,worker.state.read_bytes())
        self.assertTrue(p.exists() and a.exists())
        self.assertFalse(list(self.home.glob("delete-*")))

    def test_racing_link(self):
        p=self.show()
        a=p.with_suffix(".jpg")
        a.write_bytes(b"art")
        move={p:worker.identity(p)}
        known=json.loads(worker.state.read_text())["known"]
        digest=worker.prepare_batch(move)[2]
        x=self.files[0][0].with_name("outside.jpg")
        orig=os.unlink
        def race(name,**kwargs):
            orig(name,**kwargs)
            if name==p.name:
                os.link(a,x)
        with patch.object(worker.os,"unlink",race),self.assertRaisesRegex(RuntimeError,"链接已变化"):
            worker.delete_confirmed(move,known,digest)
        self.assertTrue(a.exists() and x.exists())

    def test_racing_episode(self):
        p=self.show()
        a=p.parent/"poster.jpg"
        a.write_bytes(b"art")
        move={p:worker.identity(p)}
        known=json.loads(worker.state.read_text())["known"]
        digest=worker.prepare_batch(move)[2]
        orig=os.unlink
        def race(name,**kwargs):
            orig(name,**kwargs)
            if name==p.name:
                (p.parent/"new.mp4").write_bytes(b"new")
        with patch.object(worker.os,"unlink",race),self.assertRaisesRegex(RuntimeError,"不符合清理条件"):
            worker.delete_confirmed(move,known,digest)
        self.assertTrue(a.exists())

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
