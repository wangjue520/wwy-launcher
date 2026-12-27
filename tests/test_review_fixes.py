"""这一轮全面审查修掉的问题，每条一个用例。不联网、不碰真实云端。"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"app"))
import browser_open
import cloud_bridge
import cloud_download
import cloud_folders
import cloud_gpu
import cloud_transport as ct
import cloud_worker as worker
import diagnose
import launch_tuning as lt
import output_index as oi
import proxy_manager as pm
import updater
from cloud_transport import CloudError
from launcher_api import cloud
from launcher_api import send as api_send

IID = "machine-1first"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def patch(self, obj, name, *a, **k):
        p = mock.patch.object(obj, name, *a, **k)
        self.addCleanup(p.stop)
        return p.start()


class Cloud(Base):
    def setUp(self):
        super().setUp()
        self.s = cloud.Session(mock.Mock(cfg={}), str(self.tmp))
        self.addCleanup(self.s.sync.stop)
        self.s.api = mock.Mock(token="offline")

    def test_shutdown_is_not_blocked_by_the_final_sync(self):
        """补同步超时后选「仍然关机」：关机请求必须真的发出去"""
        entered = threading.Event()

        def execute(op, req):
            if op == "release":
                return {"released": True}
            entered.set()
            while True:
                self.s.wait(.05)
        self.patch(self.s, "execute", side_effect=execute)
        out = []
        t = threading.Thread(target=lambda: out.append(self.s.request("background_sync", {"iid": IID})))
        t.start()
        self.assertTrue(entered.wait(5))
        self.assertEqual(self.s.request("release", {"iid": IID}), {"ok": True, "released": True})
        t.join(5)
        self.assertFalse(out[0]["ok"])

    def test_sync_waiting_for_the_gate_can_be_stopped(self):
        """后台同步占着的时候，排在后面的补同步也要能停"""
        gate = self.s.sync.gate(IID)
        gate.acquire()
        self.addCleanup(gate.release)
        self.patch(self.s, "execute", return_value={"released": True})
        t = threading.Thread(target=self.s.request, args=("background_sync", {"iid": IID}))
        t.start()
        while not self.s._tasks:
            time.sleep(.01)
        self.assertTrue(self.s.request("release", {"iid": IID})["ok"])
        t.join(5)
        self.assertFalse(t.is_alive())

    def test_other_work_still_blocks_shutdown(self):
        entered, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)
        self.patch(self.s, "execute", side_effect=lambda op, req: (entered.set(), go.wait(5)) and {})
        t = threading.Thread(target=self.s.request, args=("save_options", {"iid": IID}))
        t.start()
        self.assertTrue(entered.wait(5))
        self.assertFalse(self.s.request("release", {"iid": IID})["ok"])
        go.set()
        t.join(5)

    def test_deploy_can_be_cancelled_after_it_got_an_instance(self):
        task = cloud._Task("deploy", IID)
        self.s._tasks[IID] = task
        self.s.request("cancel", {"iid": "deploy"})
        self.assertTrue(task.cancel.is_set())

    def test_browser_download_survives_until_it_is_uploaded(self):
        q = self.s.queue
        with q.stage() as folder:
            file = Path(folder)/"a.safetensors"
            file.write_bytes(b"x")
            q.sweep()
            self.assertTrue(file.exists())
            row = dict(id="1", iid=IID, status="failed", _args=dict(iid=IID, paths=[str(file)]), _app="comfy", kind="upload")
            q.rows.append(row)
        self.assertTrue(file.exists())            # 失败的还能重试
        row["status"] = "done"
        q.sweep()
        self.assertFalse(Path(folder).exists())


class Queue(Base):
    def session(self, now):
        s = mock.Mock()
        s.wait.side_effect = lambda n: now.__setitem__(0, now[0] + n)
        return s

    def run_wait(self, minutes, query):
        now, sent = [1000.0], []
        self.patch(cloud_gpu.time, "monotonic", side_effect=lambda: now[0])

        def submit(gpu):
            sent.append(now[0]-1000)
            raise CloudError("可用GPU不足")

        def ready():
            now[0] += query
            return True
        with self.assertRaises(cloud_gpu.NotStarted):
            cloud_gpu.wait_stock(self.session(now), ["a", "b"], True, minutes, submit, ready, "尚未开机")
        return sent

    def test_never_submits_after_the_deadline(self):
        """查询慢、电脑睡过去：到点以后不能再提交开机"""
        self.assertLessEqual(max(self.run_wait(5, 40)), 305)
        self.assertEqual(set(self.run_wait(5, 7200)), {0})

    def test_normal_wait_uses_the_whole_time(self):
        self.assertEqual(max(self.run_wait(5, 0)), 300)


class Worker(Base):
    def install(self, body):
        root = self.tmp/"ComfyUI"
        (root/"comfy").mkdir(parents=True, exist_ok=True)
        (root/"main.py").write_text("")
        meta = dict(choices=[str(root)], root=str(root), active=True, paths={}, port=8188, command=["main.py"])
        self.patch(worker, "discover", return_value=meta)
        self.patch(worker, "_local_get", return_value=(body, ""))
        return worker.run(dict(op="bridge_install", root=str(root), port=8188, files={}))

    def test_unknown_queue_is_not_idle(self):
        self.assertIsNone(self.install(None)["busy"])
        self.assertIsNone(self.install(b"{}")["busy"])
        self.assertIs(self.install(b'{"queue_running":[],"queue_pending":[]}')["busy"], False)
        self.assertIs(self.install(b'{"queue_running":[[1]],"queue_pending":[]}')["busy"], True)

    def test_jupyter_install_does_not_restart_when_unknown(self):
        j = mock.MagicMock()
        j.__enter__.return_value = j
        j.run.return_value = dict(port=8188, loaded=False, changed=True, busy=None, command=["main.py"])
        self.patch(cloud_bridge.cloud_jupyter, "Jupyter", return_value=j)
        self.patch(cloud_bridge, "files", return_value=[])
        with self.assertRaisesRegex(CloudError, "没有重启"):
            cloud_bridge.by_jupyter(mock.Mock(), dict(id=IID), dict(root="", port=8188))
        self.assertEqual([c.args[0] for c in j.run.call_args_list], ["bridge_install"])

    def test_comfy_waits_for_the_image_own_start_script(self):
        self.patch(worker, "_processes", return_value={9: (1, "1", ["/bin/bash", "/root/start.d/wwy-comfy.sh"], self.tmp)})
        popen = self.patch(worker.subprocess, "Popen")
        self.assertEqual(worker.launch(dict(kind="comfy", root=str(self.tmp), port=8188)), dict(started=False))
        popen.assert_not_called()

    def test_linked_model_can_be_downloaded(self):
        store, models = self.tmp/"store", self.tmp/"models"
        store.mkdir()
        models.mkdir()
        (store/"a").write_bytes(b"model")
        os.utime(store/"a", (1, 1))
        try:
            (models/"a.safetensors").symlink_to(store/"a")
        except OSError:
            self.skipTest("这台电脑不能建符号链接")
        req = dict(dir=str(models), files=[("a.safetensors", None, None)])
        with self.assertRaises(ValueError):
            worker.download_info(req)
        got = worker.download_info(dict(req, links=True))["a.safetensors"]
        self.assertEqual((got["path"], got["size"]), (str((store/"a").resolve()), 5))
        with self.assertRaises(ValueError):
            worker.download_info(dict(req, links=True, files=[("../store/a", None, None)]))


class Local(Base):
    def test_token_never_reaches_the_log(self):
        url = "https://user:pw@x.example:8443/lab?token=SECRET#SECRET2"
        for result in (dict(return_value=False), dict(side_effect=OSError("打不开 " + url))):
            with mock.patch.object(browser_open.webbrowser, "open", **result), \
                    mock.patch("builtins.print") as out:
                self.assertFalse(browser_open._open_system(url))
            text = str(out.call_args_list)
            self.assertIn("https://x.example:8443/lab", text)
            for secret in ("SECRET", "pw@"):
                self.assertNotIn(secret, text)

    def test_proxy_password_is_not_sent_out(self):
        self.patch(pm, "_orig_env_proxy", return_value="http://alice:examplePwd@proxy.example:8080")
        self.patch(pm, "auto_state", return_value=dict(state="env", url="", label=""))
        self.patch(pm, "auto_enabled", return_value=True)
        self.patch(pm, "current", return_value="")
        text = pm.describe({})
        self.assertIn("proxy.example:8080", text)
        self.assertNotIn("examplePwd", text)
        log = diagnose.redact("ProxyError http://alice:examplePwd@proxy.example:8080 / https://a.b/c")
        self.assertNotIn("examplePwd", log)
        self.assertIn("@proxy.example:8080 / https://a.b/c", log)

    def test_retry_never_drops_the_login(self):
        for text in ("launch.py: error: argument --gradio-auth: expected one argument",
                     "launch.py: error: unrecognized arguments: --api-auth a:b"):
            self.assertEqual(lt.safe_cfg(dict(extra_args="--gradio-auth --api-auth a:b"), str(self.tmp), text), (None, []))

    @unittest.skipUnless(os.name == "nt", "只有 Windows 会存到 exFAT")
    def test_exfat_folder(self):
        """不支持硬链接的盘也能存；已有同名文件时照样不覆盖"""
        self.patch(cloud_download.os, "link", side_effect=OSError(1, "不支持"))
        a, b = self.tmp/"a", self.tmp/"b"
        a.write_bytes(b"1")
        cloud_download._publish(a, b)
        self.assertEqual((a.exists(), b.read_bytes()), (False, b"1"))
        a.write_bytes(b"2")
        with self.assertRaises(FileExistsError):
            cloud_download._publish(a, b)
        self.assertEqual(b.read_bytes(), b"1")

    def test_other_instances_port_is_not_ours(self):
        """两个 ComfyUI：B 没回应时不能去问 A 的 8188"""
        def runner(port):
            r = mock.Mock(url=f"http://127.0.0.1:{port}", port=str(port))
            r.running.return_value = True
            return r
        api = mock.Mock(_runners=dict(a=runner(8188), b=runner(8189)))
        api._runner = api._runners.get
        api.instance_cfg.return_value = dict(port="8188")
        self.assertEqual(api_send._send_bases(api, "b", 8188), ["http://127.0.0.1:8189"])
        self.assertEqual(api_send._send_bases(api, "a", 8188), ["http://127.0.0.1:8188"])
        api._runners["a"].running.return_value = False
        self.assertIn("http://127.0.0.1:8188", api_send._send_bases(api, "b", 8188))


class Sending(Base):
    def test_picture_changed_while_connecting(self):
        """连云端的几秒里换了图：发出去的还是点按钮时那张"""
        s = cloud.Session(mock.Mock(cfg={}, _meta_meta="A"), str(self.tmp))
        self.addCleanup(s.sync.stop)
        s.api = mock.Mock(token="offline")
        got = []

        def execute(op, req):
            s.owner._meta_meta = "B"
            got.append(api_send._send_meta(s.owner, req["src"]))
            return {}
        self.patch(s, "execute", side_effect=execute)
        s.request("send", dict(iid=IID, target="comfy", src={"from": "meta"}))
        self.assertEqual(got, ["A"])
        self.assertEqual(api_send._send_meta(s.owner, {"from": "meta"}), "B")

    def test_new_sync_folder_after_the_old_one_is_gone(self):
        rec, old, new = self.tmp/"rec", self.tmp/"old", self.tmp/"new"
        for p in (rec, old, new):
            p.mkdir()
        first = cloud_folders.Runs(rec, self.tmp/"legacy", old).place("lora")
        self.assertEqual(first, old/"lora")
        shutil.rmtree(old)
        with self.assertRaises(CloudError):             # 没另选：可能只是移动硬盘没插，照旧提示
            cloud_folders.Runs(rec, self.tmp/"legacy", old).place("lora")
        self.assertEqual(cloud_folders.Runs(rec, self.tmp/"legacy", new).place("lora"), new/"lora")


_TABS = """
const fs=require("fs"), src=fs.readFileSync(process.argv[1],"utf8").replace(/\\r/g,"");
const a=src.search(/^ *let focused = /m), h=src.indexOf("function hold()"), pad=/( *)$/.exec(src.slice(0,h))[1];
const code=src.slice(a, src.indexOf("\\n"+pad+"}\\n", h)+pad.length+3);
const sleep=ms=>new Promise(r=>setTimeout(r,ms)), out=[];
function tab(name,focus){
  const on={};
  const fetchApi=(u,o)=>new Promise((ok,no)=>{const t=setTimeout(()=>{out.push(name);ok({});},30);
    o.signal.addEventListener("abort",()=>{clearTimeout(t);no(Object.assign(new Error("x"),{name:"AbortError"}));});});
  const t=new Function("document","window","fetch",code+"\\nreturn {poll,touch};")(
    {hasFocus:()=>focus,addEventListener(){}},{addEventListener(){}},fetchApi);
  (async()=>{for(;;){await t.poll("/x");await sleep(1);}})();
  return t;
}
(async()=>{
  if(!navigator.locks){console.log("SKIP");process.exit(0);}
  const a=tab("A",true); await sleep(20); const b=tab("B",false); await sleep(200);
  const one=[...new Set(out)].join(""); out.length=0;
  b.touch(); await sleep(60); out.length=0; await sleep(200);
  const two=[...new Set(out)].join(""); out.length=0;
  a.touch(); await sleep(60); out.length=0; await sleep(200);
  console.log(JSON.stringify([one,two,[...new Set(out)].join("")])); process.exit(0);
})();
"""


class Tabs(Base):
    def test_only_the_last_used_tab_polls(self):
        """开着几个标签页：只有最后点过的那个去取，别的不能轮流抢"""
        node = shutil.which("node")
        if not node:
            self.skipTest("没有 node")
        for js in ("comfyui/wwy_launcher_bridge/web/wwy_bridge.js", "webui/wwy_launcher_bridge/javascript/wwy_launcher_bridge.js"):
            r = subprocess.run([node, "-e", _TABS, str(ROOT/"assets"/js)], capture_output=True, text=True, encoding="utf-8", timeout=30)
            if "SKIP" in r.stdout:
                self.skipTest("node 太旧，没有 navigator.locks")
            self.assertEqual(r.stdout.strip(), '["A","B","A"]', js + r.stderr[-600:])


class Outputs(Base):
    def test_replaced_picture_goes_back_to_the_local_instance(self):
        from launcher_api import outputs
        cache = self.tmp/"launcher_data/cloud/outputs/abc"
        rec = cache/".synced"
        rec.mkdir(parents=True)
        mine = self.tmp/"out"
        mine.mkdir()
        pic = mine/"ComfyUI_00001_.png"
        pic.write_bytes(b"cloud")
        cloud_folders.record(rec, pic)
        (rec/"k.json").write_text(json.dumps(dict(path=str(pic), size=5, mtime=pic.stat().st_mtime)), "utf8")
        with mock.patch.object(oi, "DATA_DIR", str(self.tmp)), mock.patch.object(oi, "DB_PATH", ":memory:"):
            index = oi.OutputIndex()
        self.addCleanup(index.db.close)
        self.patch(outputs, "APP_DIR", str(self.tmp))

        def scan(sources):
            index.scan(sources, owned=cloud_folders.owned(self.tmp/"launcher_data/cloud"), replaced=outputs._replaced_check())
            return index.instance_counts()
        local = [("local", [str(mine)])]
        self.assertEqual(scan(local), {"xgc:abc": 1})
        pic.write_bytes(b"a new local picture")
        self.assertEqual(scan(local), {"local": 1})
        self.assertEqual(scan(local), {"local": 1})

    def test_own_files_in_the_default_folder_are_kept(self):
        from launcher_api import outputs
        home = self.tmp/"launcher_data/cloud/outputs/t"
        (home/".synced").mkdir(parents=True)
        for n in ("synced.png", "mine.png", "edited.png"):
            (home/n).write_bytes(b"12345")
        for n in ("synced.png", "edited.png"):
            (home/".synced"/(n+".json")).write_text(json.dumps(dict(path=str(home/n), size=5, mtime=(home/n).stat().st_mtime)), "utf8")
        (home/"edited.png").write_bytes(b"edited by me")
        with mock.patch.object(oi, "DATA_DIR", str(self.tmp)), mock.patch.object(oi, "DB_PATH", ":memory:"):
            index = oi.OutputIndex()
        self.addCleanup(index.db.close)
        index.scan([("xgc:t", [str(home)])])
        self.patch(outputs, "APP_DIR", str(self.tmp))
        self.patch(outputs, "_outidx", return_value=index)
        self.patch(outputs.ml, "send_to_trash", side_effect=lambda p: os.remove(p) or True)
        r = outputs._trash_synced(mock.Mock(), "xgc:t")
        self.assertEqual((r["deleted"], r["kept"]), (1, 2))
        self.assertEqual(sorted(p.name for p in home.glob("*.png")), ["edited.png", "mine.png"])


@unittest.skipUnless(shutil.which("git"), "没有 git")
class Detached(Base):
    def git(self, folder, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=folder, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_detached_head_is_never_overwritten(self):
        up, me = self.tmp/"up", self.tmp/"me"
        up.mkdir()
        self.git(up, "init", "-q", "-b", updater.BRANCH)
        (up/"a.txt").write_text("1")
        self.git(up, "add", ".")
        self.git(up, "commit", "-qm", "1")
        self.git(self.tmp, "clone", "-q", str(up), str(me))
        self.git(me, "checkout", "-q", "--detach")
        (up/"a.txt").write_text("2")
        self.git(up, "commit", "-qam", "2")
        (me/"a.txt").write_text("mine")
        self.git(me, "commit", "-qam", "mine")
        self.patch(updater, "APP_DIR", str(me))
        import mirror_manager
        self.patch(mirror_manager, "resolve_github_mode", return_value=False)
        with self.assertRaisesRegex(updater.UpdateError, "什么都没有动"):
            updater._update_via_git(shutil.which("git"), {}, None)
        self.assertEqual((me/"a.txt").read_text(), "mine")
        self.git(me, "reset", "-q", "--hard", "HEAD~1")        # 没有自己的改动：照常更新
        updater._update_via_git(shutil.which("git"), {}, None)
        self.assertEqual((me/"a.txt").read_text(), "2")


class WebuiPoll(Base):
    def test_only_the_last_used_live_tab_gets_it(self):
        """两个标签页都在等：给最后用过的那个；断开的旧连接不能把东西取走"""
        import types
        spec = importlib.util.spec_from_file_location("wwy_ext_poll", ROOT/"assets/webui/wwy_launcher_bridge/scripts/wwy_launcher_bridge.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        routes = {}
        app = mock.Mock()
        app.get.side_effect = app.post.side_effect = lambda path, **k: lambda f: routes.setdefault(path, f)
        reg = next(getattr(m, n) for n in dir(m) if callable(getattr(m, n)) and getattr(getattr(m, n), "__code__", None)
                   and "/wwy_bridge/poll" in str(getattr(m, n).__code__.co_consts))
        with mock.patch.dict(sys.modules, {"fastapi": types.SimpleNamespace(Request=object)}):
            args = [app if i == (reg.__code__.co_argcount-1) else None for i in range(reg.__code__.co_argcount)]
            reg(*args)

        def request(t, gone=False):
            async def is_disconnected():
                return gone
            return types.SimpleNamespace(query_params={"t": str(t)}, is_disconnected=is_disconnected)

        async def go():
            m.POLL_WAIT = 1
            dead = asyncio.ensure_future(routes["/wwy_bridge/poll"](request(9, True)))
            old = asyncio.ensure_future(routes["/wwy_bridge/poll"](request(1)))
            new = asyncio.ensure_future(routes["/wwy_bridge/poll"](request(5)))
            await asyncio.sleep(.05)
            m.put({"id": "x"})
            return [(await f)["item"] for f in (dead, old, new)]
        self.assertEqual(asyncio.run(go()), [None, None, {"id": "x"}])
        self.assertEqual(m._tabs, {})


class RealRunFinds(Base):
    """隔离副本里真跑时发现的问题"""

    def test_library_rejected_inside_instance_leaves_no_folders(self):
        from launcher_api import library
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "ComfyUI")
            os.makedirs(root)
            api = mock.Mock(cfg={})
            with mock.patch.object(library, "_all_instance_cfgs", return_value=[("a", "测试", {"webui_root": root})]):
                r = library._api_library_set(api, os.path.join(root, "库"), True)
            self.assertFalse(r["ok"])
            self.assertEqual(os.listdir(root), [])

    def test_near_tag_uses_the_online_tag_list(self):
        import version_manager as vm
        git = shutil.which("git")
        if not git:
            self.skipTest("没有 git")
        with tempfile.TemporaryDirectory() as d:
            def run(*a):
                return subprocess.run([git, "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                      capture_output=True, text=True, check=True).stdout.strip()
            run("init", "-q")
            shas = []
            for i in range(3):
                run("commit", "-q", "--allow-empty", "-m", str(i))
                shas.append(run("rev-parse", "HEAD"))
            run("tag", "2.33", shas[0])          # 本地只拉过旧标签，2.34 只在线上列表里
            self.assertEqual(vm.local_info(git, d)["near_tag"], "2.33")
            tags = [{"name": "2.35", "commit": "f" * 40}, {"name": "2.34", "commit": shas[1]}, {"name": "2.33", "commit": shas[0]}]
            self.assertEqual(vm.local_info(git, d, known_tags=tags)["near_tag"], "2.34")


if __name__ == "__main__":
    unittest.main()
