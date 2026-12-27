"""Offline queue, addon and watcher integration. No launcher credentials, GPU or network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_detectors, cloud_mirror, cloud_relay
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
import cloud_files as cf
import cloud_queue as cq
import cloud_worker as worker
from cloud_transport import CloudError
from launcher_api import cloud, outputs
import output_index as oi


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.owner = mock.Mock(cfg={})
        self.s = cloud.Session(self.owner, self.root/"cloud")
        self.s.api = mock.Mock(token="not-a-token")
        self.data = {i:dict(id=i, name="ComfyUI "+i, status="running") for i in "ab"}
        self.s.api.instance.side_effect = self.data.__getitem__
        self.s.api.call.side_effect = lambda op,*_: {"list":list(self.data.values()) if op=="instances" else []}
        self.s.bindings = {i:dict(kind="comfy") for i in "ab"}
        self.s.inventory()
        self.addCleanup(self.cleanup_session)
        self.started = {i:threading.Event() for i in "ab"}
        self.go = {i:threading.Event() for i in "ab"}
        self.calls = []
        self.original = self.s.execute
        self.s.execute = self.execute
        self.paths = []
        for i in range(4):
            path = self.root/(str(i)+".pt")
            path.write_bytes(b"x"*1024)
            self.paths.append(str(path))

    def cleanup_session(self):
        self.s.sync.stop()
        for e in self.go.values():
            e.set()
        self.drain()

    def drain(self):
        q = self.s.queue
        with q.cv:
            self.assertTrue(q.cv.wait_for(lambda: not q.workers, 4))

    def execute(self, op, req):
        if op != "upload":
            return self.original(op, req)
        iid = req["iid"]
        self.calls.append((iid, req["paths"][0]))
        for _ in range(12):
            self.s.report("多连接直传 · 上传 50.0% · 1.00 MB/s")
        self.started[iid].set()
        self.assertTrue(self.go[iid].wait(5))
        self.s.check()
        return dict(message="ok")

    def call(self, op, **args):
        r = self.s.request(op, args)
        self.assertTrue(r["ok"], r)
        return r

    def rows(self):
        return self.call("queue_list")["items"]

    def add(self, iid="a", n=1):
        return self.call("queue_add", iid=iid, kind="upload", paths=self.paths[:n], role="LoRA")["ids"]


class QueueTests(Offline):
    def test_role_is_shown_but_paths_are_not(self):
        """界面要能分清传的是模型还是训练集图片；本机路径不发给界面"""
        self.assertEqual(cq.public({"id": "1", "kind": "upload", "_args": {"role": "input", "paths": ["C:/x.png"]}}),
                         {"id": "1", "kind": "upload", "role": "input"})
        self.assertNotIn("role", cq.public({"id": "2", "kind": "pull", "_args": {}}))

    def test_busy_retries_cancelable(self):
        delays, messages = [], []
        def run(task, op, req):
            task.cancel.wait = lambda delay: delays.append(delay)
            if len(delays) < 2:
                raise cq.TransferBusy("线路忙")
            return {}
        self.s.run_background = run
        self.assertTrue(self.s.request("upload", dict(iid="a", paths=self.paths[:1], role="LoRA"),
                                       observer=messages.append)["ok"])
        self.assertEqual(delays, [5, 15])
        self.assertEqual(messages.count("线路忙，稍后自动重试"), 2)

    def test_pull_queue(self):
        self.s.run_background = mock.Mock(return_value={})
        self.call("queue_add", iid="a", kind="pull", group="output", items=["x.png", "dir/y.png"],
                  local=str(self.root))
        self.drain()
        self.assertEqual([r["status"] for r in self.rows()], ["done", "done"])
        self.assertEqual([c.args[2]["rel"] for c in self.s.run_background.call_args_list], ["x.png", "dir/y.png"])

    def test_upload_reconnect_before_write(self):
        self.s.execute = self.original
        self.s.inspect = mock.Mock(return_value=dict(root="/app", paths={}))
        self.s._connect = mock.Mock(side_effect=[mock.MagicMock(), mock.MagicMock()])
        with mock.patch.object(cf, "remote", side_effect=[TimeoutError(), dict(skip=True)]) as remote:
            self.call("upload", iid="a", paths=self.paths[:1], role="LoRA")
        self.assertEqual(self.s._connect.call_count, 2)
        self.assertIsNot(remote.call_args_list[0].args[0], remote.call_args_list[1].args[0])
        self.assertEqual([c.args[2] for c in remote.call_args_list], ["exists", "exists"])

    def test_busy_stage_and_no_install_replay(self):
        self.s.execute = self.original
        self.s.inspect = mock.Mock(return_value=dict(root="/app", paths={}))
        self.s._connect = mock.MagicMock()
        with mock.patch.object(cf, "remote", side_effect=TimeoutError()):
            with self.assertRaisesRegex(cq.TransferBusy, "检查同名文件.*没有传输任何内容，可以直接重试"):
                self.s.run_background(self.s.background_task("queue","a"), "upload",
                                      dict(iid="a", paths=self.paths[:1], role="LoRA"))
        with mock.patch.object(cf.Files, "_transfer"), mock.patch.object(cf, "remote", side_effect=TimeoutError()) as rpc:
            file = self.root/"script.py"
            file.write_text("pass")
            with self.assertRaises((CloudError, TimeoutError)):
                self.s.run_background(self.s.background_task("queue","a"), "install_addon",
                                      dict(iid="a", path=str(file), addon="script", kind="comfy"))
            self.assertEqual(rpc.call_count, 1)

    def test_unconfirmed_receive_never_claims_resume(self):
        self.s.execute = self.original
        self.s.inspect = mock.Mock(return_value=dict(root="/app", paths={}))
        self.s._connect = mock.MagicMock()
        self.s.relay_method = "direct"
        def remote(client, report, op, **kwargs):
            if op == "receive":
                raise TimeoutError()
            return {"skip":False, "missing":[]}
        with mock.patch.object(cf, "remote", side_effect=remote):
            with self.assertRaisesRegex(cq.TransferBusy, "未能确认上传结果") as result:
                self.s.run_background(self.s.background_task("queue","a"), "upload",
                                      dict(iid="a", paths=self.paths[:1], role="LoRA"))
        self.assertNotIn("续传", str(result.exception))

    def test_parallel_serial_move_and_throttle(self):
        ids = self.add(n=4)
        self.add("b")
        for event in self.started.values():
            self.assertTrue(event.wait(2))
        self.assertEqual(len(self.calls), 2)
        row = self.rows()[0]
        self.assertEqual((row["done_bytes"],row["progress"],row["speed"]), (512,.5,1048576))
        events = [c.kwargs["items"][0] for c in self.owner._emit.call_args_list if c.args == ("cloud_queue","update")]
        self.assertEqual(len([e for e in events if e["id"] == ids[0] and e["progress"]]), 1)
        self.call("queue_move", id=ids[3], to="top")
        self.call("queue_move", id=ids[3], to="down")
        self.call("queue_move", id=ids[2], to="up")
        self.call("queue_move", id=ids[3], to="top")
        self.assertFalse(self.s.request("queue_move", dict(id=ids[0], to="up"))["ok"])
        self.assertFalse(self.s.request("logout", {})["ok"])
        self.assertFalse(self.call("status")["busy"])
        self.call("alias", iid="a", name="A")
        self.go["a"].set()
        self.go["b"].set()
        self.drain()
        self.assertEqual([p for i,p in self.calls if i=="a"], [self.paths[j] for j in (0,3,1,2)])
        self.assertTrue(all(r["status"]=="done" for r in self.rows()))
        self.call("queue_clear",iid="a")
        self.assertEqual([r["iid"] for r in self.rows()], ["b"])

    def test_cancel_and_retry_at_tail(self):
        first, second, third = self.add(n=3)
        self.assertTrue(self.started["a"].wait(2))
        self.call("queue_cancel", id=second)
        self.call("queue_retry", id=second)
        self.call("queue_cancel", id=first)
        self.go["a"].set()
        self.drain()
        self.assertEqual([r["id"] for r in self.rows()], [first, third, second])
        self.assertEqual([r["status"] for r in self.rows()], ["canceled","done","done"])
        self.assertFalse(self.s.request("queue_retry", dict(id=third))["ok"])

    def test_release_cancels_only_target(self):
        self.add(n=2)
        self.add("b")
        self.assertTrue(self.started["a"].wait(2))
        self.call("release", iid="a")
        self.assertEqual([r["error"] for r in self.rows()], ["实例已关机","实例已关机",""])
        for go in self.go.values():
            go.set()
        self.drain()
        self.assertEqual([r["status"] for r in self.rows()], ["canceled","canceled","done"])

    def test_disconnect_pauses_until_resume(self):
        self.s.execute = mock.Mock(side_effect=ConnectionResetError())
        self.add(n=2)
        self.drain()
        self.assertEqual(self.call("queue_list")["paused"], ["a"])
        # 界面靠推送更新：断线暂停要跟着推过去，不然「继续传输」要重开面板才出来
        self.assertEqual(self.owner._emit.call_args.kwargs["paused"], ["a"])
        self.assertEqual([r["status"] for r in self.rows()], ["failed","queued"])
        self.s.execute = self.execute
        self.call("refresh")
        self.assertEqual(len(self.calls), 0)
        self.go["a"].set()
        self.call("queue_resume",iid="a")
        self.drain()
        self.assertEqual(len(self.calls), 1)

    def test_persistence_restart_and_history(self):
        self.add(n=2)
        self.assertTrue(self.started["a"].wait(2))
        new = self.root/"restart"
        new.mkdir()
        payload = json.loads(self.s.queue.path.read_text(encoding="utf8"))
        for i in range(102):
            payload["items"].append(dict(payload["items"][0], id=str(i), status="done", finished=i))
        (new/"queue.json").write_text(json.dumps(payload),encoding="utf8")
        other = cloud.Session(self.owner, new)
        rows = other.request("queue_list", {})["items"]
        self.assertEqual(len(rows), 102)
        self.assertEqual(rows[0]["error"], cq.INTERRUPTED)
        self.assertEqual(rows[1]["status"], "queued")
        self.assertEqual(rows[2]["id"], "2")
        self.assertEqual(rows[-1]["id"], "101")

    def test_disk_error_on_add_does_not_leave_a_runnable_item(self):
        with mock.patch.object(self.s.queue,"_save",side_effect=PermissionError):
            r=self.s.request("queue_add",dict(iid="a",kind="upload",paths=self.paths,role="LoRA"))
        self.assertFalse(r["ok"])
        self.assertFalse(self.rows())
        self.assertFalse(self.calls)

    def test_stopped_while_transferring_and_retry(self):
        self.s.execute=mock.Mock(side_effect=CloudError("请先启动实例"))
        ids=self.add(n=2)
        self.drain()
        self.assertEqual(self.call("queue_list")["paused"],["a"])
        self.s.execute=self.execute
        self.go["a"].set()
        self.call("queue_retry",id=ids[0])
        self.drain()
        self.assertEqual(self.calls,[("a",self.paths[1]),("a",self.paths[0])])

    def test_invalid_batch_never_partially_added(self):
        req = dict(iid="a",kind="upload",role="LoRA",paths=self.paths)
        for change in (dict(paths=self.paths+["missing.pt"]),dict(role="unknown"),
                       dict(kind="script",path=self.paths[0]),dict(kind="plugin",path=self.paths[0]),
                       dict(kind="website",source="invalid",items=[[0,"x.pt"]])):
            self.assertFalse(self.s.request("queue_add", dict(req, **change))["ok"])
        self.data["a"]["status"]="shutdown"
        self.assertFalse(self.s.request("queue_add",req)["ok"])
        self.s.known.clear()
        self.s.bindings.clear()
        self.assertFalse(self.s.request("queue_add",req)["ok"])
        self.assertEqual(self.rows(), [])

    def test_legacy_wait_and_catalog(self):
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.call, "upload", iid="a", role="LoRA", paths=self.paths[:2])
            self.assertTrue(self.started["a"].wait(2))
            self.assertFalse(job.done())
            self.go["a"].set()
            self.assertEqual(job.result(3)["message"], "ok")
        self.s.execute = mock.Mock(return_value={"message":"ok"})
        entry = dict(model="m",version="v",comp="c",option="x")
        with mock.patch("model_catalog.resolve", return_value=(None,None,dict(role="LoRA"),dict(file="model.pt",size=123))):
            self.call("catalog",iid="a",items=[entry,entry])
        self.assertEqual(self.s.execute.call_count,2)
        self.assertEqual(self.rows()[-1]["size"],123)

    def test_website_snapshot_without_saving_links(self):
        self.owner._download_source="civitai"
        self.owner._civitai_version_info={"files":[dict(name="test.pt", _cloud_role="LoRA", downloadUrl="https://test/SECRET")]}
        self.add()
        self.assertTrue(self.started["a"].wait(2))
        self.call("queue_add", iid="a",kind="website",source="civitai",items=[[0,"test.pt"]])
        self.assertNotIn("SECRET", self.s.queue.path.read_text(encoding="utf8"))
        self.owner._download_source="liblib"
        self.s.execute = mock.Mock(return_value={"message":"ok"})
        self.go["a"].set()
        self.drain()
        self.assertEqual(self.s.execute.call_args.args[1]["_website"][0]["downloadUrl"], "https://test/SECRET")


class Addons(Offline):
    def setUp(self):
        super().setUp()
        self.remote = self.root/"remote"
        self.remote.mkdir()
        self.plugin = self.root/"Plugin"
        self.plugin.mkdir()
        self.script = self.root/"script.py"
        self.script.write_bytes(b"# new")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(worker,"emit"))
        self.stack.enter_context(mock.patch.object(cf.Files, "_transfer",
            lambda files,path,role,dest,size: shutil.copyfile(path,dest)))
        self.stack.enter_context(mock.patch.object(cf.Files, "call",
            lambda files,op,**kw: worker.run(dict(op=op, **kw))))

    def files(self, kind="comfy"):
        return cf.Files(self.s,None,self.remote.as_posix(),kind)

    def test_pack_exclusions_backup_and_pip_warning(self):
        for name in (".git","__pycache__",".venv","venv","node_modules","nested"):
            (self.plugin/name).mkdir()
            (self.plugin/name/"x.py").write_bytes(b"abc")
        (self.plugin/"old.pyc").write_bytes(b"abc")
        (self.plugin/"requirements.txt").write_bytes(b"x")
        self.assertEqual(cf.plugin_files(self.plugin),4)
        old = self.remote/"custom_nodes/Plugin"
        old.mkdir(parents=True)
        (old/"old").touch()
        with mock.patch.object(worker.subprocess,"Popen") as pip:
            proc = pip.return_value.__enter__.return_value
            proc.stdout = [b"Collecting pyexample @ https://SECRET", b"error: SECRET"]
            proc.wait.return_value = 1
            result = self.files().addon(self.plugin, "plugin")
        self.assertIn("依赖安装失败", result["warning"])
        self.assertNotIn("SECRET", str(worker.emit.call_args_list))
        self.assertIn("Collecting pyexample", str(worker.emit.call_args_list))
        self.assertEqual(pip.call_args.args[0][1:], ["-m","pip","install","-r","requirements.txt"])
        self.assertEqual(sorted(p.name for p in old.iterdir()), ["nested","requirements.txt"])
        self.assertTrue((self.remote/".wwy-removed/Plugin/old").exists())
        self.assertEqual(result["message"], "已上传插件 Plugin，重启应用后生效")
        worker.run(dict(op="plugin_move",dir=str(old.parent),name="Plugin",kind="comfy",action="restore"))
        self.assertTrue((old/"old").is_file())
        self.assertTrue((self.remote/".wwy-removed/Plugin/nested/x.py").is_file())

    def test_script_routing_backup_and_trainer_rejection(self):
        for kind, folder in (("webui","scripts"), ("comfy","custom_nodes")):
            dest = self.remote/folder/self.script.name
            dest.parent.mkdir()
            dest.write_bytes(b"old")
            self.files(kind).addon(self.script, "script")
            self.assertEqual(dest.read_bytes(), b"# new")
            self.assertEqual(next(dest.parent.glob("script.py.bak-*")).read_bytes(), b"old")
        with self.assertRaises(CloudError):
            self.files("trainer").addon(self.script, "script")
        self.files("webui").addon(self.plugin, "plugin")
        self.assertTrue((self.remote/"extensions/Plugin").is_dir())

    def test_reject_traversal_absolute_and_link(self):
        for name in ("../bad", "C:/bad", "/abs", "x\\..\\bad", "link"):
            z = self.root/"bad.zip"
            with zipfile.ZipFile(z,"w") as arc:
                member = zipfile.ZipInfo(name)
                if name=="link":
                    member.external_attr = stat.S_IFLNK << 16
                arc.writestr(member,b"../bad")
            with self.assertRaises(ValueError):
                worker.extract_plugin(z, self.remote)
        self.assertFalse((self.root/"bad").exists())

    def test_limits_before_queue(self):
        with self.script.open("wb") as f:
            f.truncate((20 << 20) + 1)
        with mock.patch.object(Path, "stat", autospec=True, side_effect=self.large_file(Path.stat)):
            (self.plugin/"large").touch()
            for kind, path in (("script",self.script), ("plugin",self.plugin)):
                result = self.s.request("queue_add",dict(iid="a",kind=kind,path=str(path)))
                self.assertFalse(result["ok"])
                self.assertIn("超过",result["error"])
        self.assertFalse(self.rows())

    @staticmethod
    def large_file(original):
        def stat_for_test(path,*a,**kw):
            st = original(path,*a,**kw)
            if path.name == "large":
                return SimpleNamespace(st_mode=st.st_mode,st_size=(2 << 30)+1)
            return st
        return stat_for_test

    def test_queue_installs_both_kinds(self):
        self.s._connect = mock.Mock(return_value=mock.Mock())
        self.s.inspect = mock.Mock(return_value=dict(root="/remote",paths={}))
        target=self.remote
        with mock.patch.object(cf.Files, "_transfer", lambda files,path,role,dest,size:shutil.copyfile(path,target/Path(dest).name)), \
             mock.patch.object(cf.Files, "call", lambda files,op,**kw: worker.run(dict(kw,op=op,
                 root=str(target),stage=str(target/Path(kw["stage"]).name),dir=str(target/"custom_nodes")))):
            for kind,path in [("plugin",self.plugin),("script",self.script)]:
                self.call("queue_add",iid="a",kind=kind,path=str(path))
            self.drain()
        self.assertEqual([r["status"] for r in self.rows()],["done","done"])
        self.assertTrue((target/"custom_nodes/script.py").is_file())
        self.assertTrue((target/"custom_nodes/Plugin").is_dir())



class SyncTests(Offline):
    def test_refresh_per_instance_copies_events_and_stop(self):
        self.s.sync.initial_delay = .01
        self.s._connect = mock.Mock(side_effect=lambda info: mock.Mock(iid=info["id"]))
        self.s.inspect = mock.Mock(return_value=dict(root="/app", paths={}))
        signal = threading.Event()
        completed = set()
        def event(scope, *args, **kw):
            if scope == "cloud_sync" and kw["copied"]:
                completed.add(kw["iid"])
                if completed == {"a", "b"}:
                    signal.set()
        self.owner._emit.side_effect = event
        self.data["c"] = dict(id="c", name="unknown", status="running")
        with mock.patch.object(cf.Files, "sync_outputs", return_value=dict(copied=2)) as sync:
            self.call("refresh")
            self.assertTrue(signal.wait(3))
            self.assertEqual(sync.call_count, 2)
            self.assertEqual(self.owner.outputs_scan.call_count, 2)
            states = self.call("sync_state")["instances"]
            self.assertEqual(states["c"]["state"], "off")
            self.assertEqual(states["a"]["text"], "多路直传 · 已同步 2 个输出")
            self.assertFalse(self.call("status")["busy"])
            self.data["a"]["status"] = "shutdown"
            self.call("refresh")
            self.assertEqual(set(self.s.sync.tasks), {"b"})
            self.call("sync_stop",iid="b")
            self.assertEqual(self.call("sync_state")["instances"]["b"]["state"], "off")
            self.assertFalse(self.s.sync.tasks)
            self.call("sync_preference", enabled=False)
            self.call("refresh")
            self.assertFalse(self.s.sync.tasks)
            self.call("sync_preference", enabled=True)
            self.assertEqual(set(self.s.sync.tasks), {"b"})
            self.call("release",iid="b")
            self.assertFalse(self.s.sync.tasks)

    def test_history_never_delays_newest_page(self):
        files = cf.Files(self.s,None,"/app","comfy")
        files.sync_outputs = mock.Mock(side_effect=[dict(copied=1,more=True,offset=0),
            dict(copied=0,more=True,offset=64), dict(copied=2,more=False,offset=0),
            dict(copied=0,more=True,offset=64)])
        page=files.watch_outputs(self.root,464)
        self.assertEqual(page["offset"],464)
        page=files.watch_outputs(self.root,page["offset"])
        self.assertEqual(files.sync_outputs.call_args.kwargs["offset"],464)
        self.assertEqual(page["offset"],-1)
        self.assertFalse(files.watch_outputs(self.root,-1)["more"])
        self.assertEqual(files.sync_outputs.call_count,4)

    def test_login_restore_and_logout(self):
        self.s.remember=True
        with mock.patch.object(cloud.ct,"protect",side_effect=lambda b,*a:b), mock.patch.object(cloud.ct,"XGC",return_value=self.s.api):
            self.s.save()
            self.call("login", restore=True)
            self.assertEqual(set(self.s.sync.tasks), {"a","b"})
            self.call("logout")
            self.assertFalse(self.s.sync.tasks)

    def test_open_and_error_backoff(self):
        event = threading.Event()
        self.owner._emit.side_effect = lambda *a,**kw: event.set() if kw.get("state")=="error" else None
        self.s.sync.initial_delay = .01
        self.s.open_instance = mock.Mock(return_value=dict(connected=True))
        self.s._connect = mock.Mock(side_effect=ConnectionResetError())
        self.data["b"]["status"] = "stopped"
        self.s.inventory()
        self.call("open", iid="a")
        self.assertTrue(event.wait(2))
        states = self.call("sync_state")["instances"]
        self.assertEqual(states["a"]["state"], "error")
        self.assertIn("30 秒", states["a"]["text"])
        self.assertEqual(states["b"]["state"], "off")

    def test_output_counts_alias_and_detail(self):
        with mock.patch.object(oi, "DATA_DIR",str(self.root)), mock.patch.object(oi, "DB_PATH",":memory:"):
            idx = oi.OutputIndex()
        self.addCleanup(idx.db.close)
        for i,(iid,missing) in enumerate([("local",0),("xgc:a",0),("xgc:a",0),("xgc:a",1),("xgc:old12345",0)]):
            idx.db.execute("INSERT INTO outputs(path,iid,missing,size,mtime) VALUES (?,?,?,?,?)",
                           (str(self.root/f"{i}.png"),iid,missing,1,1))
        owner=SimpleNamespace(_out_index=idx,_out_base="",_out_token="",_xgc=self.s,
                              cfg={},_runners={"local":mock.Mock()})
        self.call("alias",iid="a",name="别名")
        self.s.known["b"]["status"]="stopped"
        with mock.patch.object(outputs.api_library,"_all_instance_cfgs",return_value=[("local","本机",{})]), \
             mock.patch.object(outputs,"_output_sources",return_value=[("xgc:old12345",[]),("xgc:empty",[])]):
            result=outputs._api_outputs_info(owner)
            rows={r["id"]:r for r in result["instances"]}
            self.assertEqual(rows["xgc:a"],dict(id="xgc:a",name="仙宫云 · 别名",count=2,running=True,cloud=True,trainer=False,gone=False,hidden=False))
            self.assertEqual(rows["local"],dict(id="local",name="本机",count=1,running=True,cloud=False,hidden=False))
            self.assertFalse(rows["xgc:b"]["running"])
            self.assertEqual(rows["xgc:b"]["name"],"仙宫云 · ComfyUI b")
            self.assertEqual(rows["xgc:old12345"]["name"],"仙宫云 · 12345")
            self.assertNotIn("xgc:empty",rows)      # 不在账号里、也没有同步下来的文件
            self.assertEqual(outputs._api_outputs_detail(owner,2)["instance_name"],rows["xgc:a"]["name"])
