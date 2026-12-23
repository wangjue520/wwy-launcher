"""Offline restart tests. Process snapshots, signals, SSH and platform are all simulated."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_detectors, cloud_mirror, cloud_relay
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
import cloud_worker as worker
from launcher_api import cloud


class ProcessTree(unittest.TestCase):
    def test_dependency_phase_no_url(self):
        import cloud_worker as worker
        for line in ("Downloading torch-2.11.0-cp312.whl (530.7 MB)", "Downloading torch (530.7 MB)"):
            self.assertEqual(worker._dependency_phase(line), "正在安装依赖 · torch 530.7 MB")
        self.assertIn("正在安装依赖", worker._dependency_phase("Installing collected packages: numpy, torch"))
        self.assertNotIn("private", worker._dependency_phase("Downloading https://host/private?signature=private"))


    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp/"app"
        self.other = self.temp/"other"
        for folder in (self.root, self.other):
            (folder/"app").mkdir(parents=True)
            (folder/"comfy").mkdir()
            for path in worker.ENTRY.values():
                (folder/path).touch()
        self.proc = self.temp/"proc"
        self.stack.enter_context(mock.patch.object(worker, "PROC", self.proc))
        self.stack.enter_context(mock.patch.object(worker.os, "getpid", return_value=99))
        self.stack.enter_context(mock.patch.object(worker.signal, "SIGKILL", 9, create=True))
        self.kill = self.stack.enter_context(mock.patch.object(worker.os, "kill", side_effect=AssertionError))
        self.stack.enter_context(mock.patch.object(worker, "probe", return_value=False))

    def row(self, parent, *args, cwd=None):
        return (parent, "123", list(args), cwd or self.root)

    def test_exact_tree_and_exclusions(self):
        r = self.row
        rows = {
            1:r(0,"bash","webui.sh"),
            9:r(1,"bash","/scripts/start.d/forge.sh"),
            10:r(9,"bash","webui.sh"),
            11:r(10,"venv/bin/python3.11","-u","launch.py","--port=7860"),
            12:r(11,"python","-c","multiprocessing"),
            13:r(12,"ffmpeg",cwd=self.root/"app"),
            14:r(11,"python","-m","jupyterlab"),
            15:r(14,"other"),
            16:r(11,"sshd"),
            17:r(11,"python","app/main.py"),
            18:r(11,"python","main.py"),
            19:r(11,"python","launch.py",cwd=self.other),
            20:r(11,"python","-m","ipykernel_launcher"),
            21:r(1,"python","-c","launch.py"),
            22:r(1,"python","tool.py","launch.py"),
            23:r(1,"python","foo_launch.py"),
            24:r(1,"python","launch.py",cwd=self.other),
            25:r(1,"python","-m","launch.py"),
            99:r(1,"python","-u","-c","worker"),
            100:r(11,"python","cloud_worker.py"),
            101:r(11,"unrelated",cwd=self.other),
        }
        selected, ports = worker._targets(rows, "webui", self.root)
        self.assertEqual(set(selected), {9,10,11,12,13})
        self.assertEqual(ports, {7860})
        self.assertEqual(set(worker._targets(rows,"trainer",self.root)[0]), {17})
        self.assertEqual(set(worker._targets(rows,"comfy",self.root)[0]), {18})

    def test_do_not_kill_shared_wrapper_or_self_and_ancestors(self):
        r = self.row
        rows = {2:r(1,"bash","webui.sh"), 3:r(2,"python","launch.py"),
                4:r(2,"jupyter"), 5:r(1,"python","launch.py"), 99:r(5,"python","launch.py")}
        self.assertEqual(set(worker._targets(rows,"webui",self.root)[0]), {3})

    def test_ambiguous_ports(self):
        rows = {i:self.row(1,"python","main.py","--port",str(8188+i)) for i in (2,3)}
        with self.assertRaisesRegex(ValueError,"多个"):
            worker._targets(rows,"comfy",self.root)

    def write_proc(self, pid, ppid, args, birth="123", state="S"):
        proc = self.proc/str(pid)
        (proc/"cwd").mkdir(parents=True,exist_ok=True)
        (proc/"stat").write_text(f"{pid} (name ) with spaces) {state} {ppid} "+"0 "*17+birth)
        (proc/"cmdline").write_bytes("\0".join(args).encode()+b"\0")

    def interpreter(self, env):
        path = env/"bin/python3.12"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return str(path)

    def test_running_python_and_plugin_install(self):
        live = self.interpreter(self.temp/"live")
        fallback = self.root/"venv/bin/python"
        fallback.parent.mkdir(parents=True)
        fallback.touch()
        self.write_proc(32, 1, [live, "-u", "-X", "dev", str(self.root/"main.py")])
        self.assertEqual(worker.app_python(self.root, "comfy"), live)
        with mock.patch.object(worker.subprocess, "Popen") as popen, mock.patch.object(worker, "emit"):
            proc = popen.return_value.__enter__.return_value
            proc.wait.return_value = 0
            self.assertEqual(worker.install_requirements(self.root, self.other, "comfy"), "")
            self.assertEqual(popen.call_args.args[0], [live, "-m", "pip", "install", "-r", "requirements.txt"])
            self.assertEqual(popen.call_args.kwargs["cwd"], self.other)
        self.assertNotEqual(worker.app_python(self.root, "trainer"), live)

    def test_python_rejects_decoys_and_uses_comfy_only_fallback(self):
        env = self.temp/"wwy-env"
        self.stack.enter_context(mock.patch.object(worker, "COMFY_ENV", env))
        fallback = env/"bin/python"
        fallback.parent.mkdir(parents=True)
        fallback.touch()
        fake = self.interpreter(self.temp/"unrelated")
        (self.root/"helper.py").touch()
        rows = {1:self.row(0, fake, "-c", "pass", "main.py"),
                2:self.row(0, fake, "helper.py", "main.py"),
                3:self.row(0, fake, str(self.other/"main.py")),
                4:self.row(0, fake, "-m", "main.py"),
                5:self.row(0, fake, "app/main.py")}
        with mock.patch.object(worker, "_processes", return_value=rows), \
             mock.patch.object(worker, "_identity", return_value=(0, "123", "S")):
            self.assertEqual(worker.app_python(self.root, "comfy"), str(fallback))
            self.assertEqual(worker.app_python(self.root, "trainer"), fake)
        self.assertNotEqual(worker.app_python(self.root, "trainer"), str(fallback))

    def test_python_disappearing_reused_and_relative(self):
        live = self.interpreter(self.root/"isolated")
        self.write_proc(47, 1, [live, str(self.root/"main.py")])
        (self.proc/"47"/"cmdline").unlink()
        fallback = worker.app_python(self.root, "comfy")
        self.assertNotEqual(fallback, live)
        rows = {48:self.row(1, "isolated/bin/python3.12", "./main.py")}
        with mock.patch.object(worker, "_processes", return_value=rows):
            self.assertEqual(worker.app_python(self.root, "comfy"), fallback)
            self.write_proc(48, 1, ["other"], birth="999")
            self.assertEqual(worker.app_python(self.root, "comfy"), fallback)
            self.write_proc(48, 1, [live, "main.py"])
            self.assertEqual(worker.app_python(self.root, "comfy"), live)

    def test_fake_proc_and_reused_pid(self):
        args = ["python", str(self.root/"app/main.py")]
        self.write_proc(45, 1, args)
        self.write_proc(46, 45, args, state="Z")
        rows = worker._processes()
        self.assertEqual(set(rows), {45})
        self.assertEqual(rows[45][:2],(1,"123"))
        self.assertEqual(worker._targets(rows,"trainer",self.root)[0], {45:"123"})
        self.write_proc(45, 1, ["sshd"], birth="124")
        with mock.patch.object(worker.os, "pidfd_open", return_value=222, create=True), \
             mock.patch.object(worker.signal,"pidfd_send_signal",create=True) as send, \
             mock.patch.object(worker.os,"close") as close:
            self.assertFalse(worker._signal(45,"123",15))
            send.assert_not_called()
            close.assert_called_once_with(222)
        self.kill.assert_not_called()

    def stop(self):
        return worker.run(dict(op="stop_app",root=str(self.root),kind="webui",port=7860))

    def clock(self):
        self.now = 0
        def sleep(t):
            self.now += t
        self.stack.enter_context(mock.patch.object(worker,"time",mock.Mock(monotonic=lambda:self.now,sleep=sleep)))

    def test_term_kill_wait_for_release_and_forge_lock(self):
        self.clock()
        rows = {12:self.row(1,"python","launch.py"), 13:self.row(12,"child")}
        alive = set(rows)
        signals = []
        def send(pid,birth,sig):
            signals.append((pid,sig))
            if pid == 12 or sig == 9:
                alive.remove(pid)
            return True
        with mock.patch.object(worker,"_processes",return_value=rows), \
             mock.patch.object(worker,"_signal",side_effect=send), \
             mock.patch.object(worker,"_alive",side_effect=lambda p,b:p in alive), \
             mock.patch.object(worker,"_listening",side_effect=lambda ports:self.now<16):
            self.assertEqual(self.stop(),dict(stopped=[12,13],killed=[13]))
        self.assertEqual(signals,[(12,15),(13,15),(13,9)])
        self.assertGreaterEqual(self.now,16)
        with mock.patch.multiple(worker, FORGE=self.root, FORGE_LOCK=self.temp/"lock", LOG=self.temp/"log"), \
             mock.patch.object(worker,"_try_forge_lock",return_value=True) as lock, \
             mock.patch.object(worker,"_forge_command",return_value=["python","launch.py"]), \
             mock.patch.object(worker.subprocess,"Popen",return_value=mock.Mock(pid=123)):
            self.assertTrue(worker._launch_forge(self.root,7860,[],{})["started"])
            lock.assert_called_once()

    def test_unknown_listener_times_out_without_any_kill(self):
        self.clock()
        (self.proc/"net").mkdir(parents=True)
        (self.proc/"net/tcp6").write_text("header\n0: 0000:1EB4 unused 0A\n")
        with mock.patch.object(worker,"_signal") as send, self.assertRaisesRegex(ValueError,"端口"):
            self.stop()
        send.assert_not_called()
        self.assertGreaterEqual(self.now,20)
        self.assertLess(self.now,20.3)

    def test_respawning_process_not_killed_in_loop(self):
        self.clock()
        with mock.patch.object(worker,"discover",return_value=dict(active=True,port=0)), \
             mock.patch.object(worker,"_signal") as send, self.assertRaisesRegex(ValueError,"进程"):
            self.stop()
        send.assert_not_called()


class Restart(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.owner=mock.Mock(cfg={})
        self.s=cloud.Session(self.owner,self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.addCleanup(self.s.sync.stop)
        self.s.sync.initial_delay=60
        self.s.current="other"
        self.s.api=mock.Mock()
        self.info=dict(id="test1",status="running",image_id="image")
        self.s.api.instance.return_value=self.info
        self.s.known["test1"]=dict(self.info)
        self.s.bindings["test1"]=dict(kind="webui",root="/root/wwy-forge",port=7860,
            webui_branch="neo2",config={"extra_args":"--test-flag 42"})
        self.s._connect=mock.Mock()
        self.s.wait=mock.Mock()
        self.old=self.s.tunnels["test1"]=mock.Mock(port=7860,ai=None)
        self.other=self.s.tunnels["other"]=mock.Mock()
        self.forward=self.stack.enter_context(mock.patch.object(cloud.ct,"Forward"))
        self.remote=self.stack.enter_context(mock.patch.object(cloud.ct,"remote",side_effect=self.run_remote))
        self.events=[]
        self.launched=False
        self.fail=False

    def run_remote(self,client,report,op,**kw):
        if op=="discover":
            if self.launched and self.fail:
                return dict(root=kw["root"],port=0,active=False,phase="缺少依赖 example")
            return dict(root=kw["root"],port=kw["port"],active=True,args_match=self.launched)
        if op=="stop_app":
            return dict(stopped=[42], killed=[])
        if op=="adapt_ai":
            return dict(found=True)
        if op=="launch":
            self.launched=True
            return dict(started=True,pid=43)
        raise AssertionError(op)

    def restart(self):
        return self.s.request("restart_app",dict(iid="test1"),observer=self.events.append)

    def test_forge_order_parameters_reuse_ai_and_monitors(self):
        self.s.ai_instances["test1"]="image"
        self.old.ai=mock.Mock(closed=False)
        monitor=self.s._monitors["test1"]=mock.Mock()
        self.s.sync.reconcile()
        watch=self.s.sync.tasks["test1"]
        with mock.patch.object(self.s,"connect_ai") as ai:
            result=self.restart()
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["restart_needed"])
        self.assertRegex(result["message"],r"已重启 Forge · 用时 \d+ 秒")
        self.assertEqual([c.args[2] for c in self.remote.call_args_list],
                         ["discover","adapt_ai","stop_app","launch","discover"])
        self.assertEqual(self.remote.call_args_list[3].kwargs["argv"],cloud.cc.argv(self.s.bindings["test1"]))
        self.assertIn("--test-flag",result["cmd_args"])
        for phrase in ("停止 Forge…","启动 Forge…","等待端口…"):
            self.assertIn(phrase," ".join(self.events))
        self.assertIs(self.s.sync.tasks["test1"],watch)
        self.assertNotIn("test1", self.s.links.discovery)
        self.assertIs(self.s._monitors["test1"],monitor)
        self.assertIs(self.s.tunnels["test1"],self.old)
        self.old.close.assert_not_called()
        ai.assert_not_called()
        self.forward.assert_not_called()
        self.s._connect.assert_not_called()
        self.old.client.close.assert_not_called()
        self.assertEqual(self.s.current,"other")
        self.s.api.call.assert_not_called()
        self.owner.open_url.assert_not_called()

    def test_comfy_port_change_rebuilds_tunnel(self):
        self.s.bindings["test1"]=dict(kind="comfy",root="/opt/ComfyUI",port=8189,config={"extra_args":"--lowvram"})
        result=self.restart()
        self.assertTrue(result["ok"],result)
        self.assertIn("ComfyUI",result["message"])
        self.forward.assert_called_once_with(self.old.client,8189)
        self.assertIn("--lowvram",next(c for c in self.remote.call_args_list if c.args[2]=="launch").kwargs["argv"])
        self.old.retire.assert_called_once()
        self.old.close.assert_not_called()
        self.other.close.assert_not_called()
        self.owner.open_url.assert_not_called()
        self.s._connect.assert_not_called()
        self.assertIn("test1",self.s.sync.tasks)

    def test_trainer_disconnected_reconnect_and_relay(self):
        self.info["image_id"]=self.s.known["test1"]["image_id"]=cloud.TRAINER
        self.s.ai_instances["test1"]=cloud.TRAINER
        self.s.bindings["test1"]=dict(kind="trainer",root="/root/wwy-lora-trainer",port=28100)
        self.old.port=28100
        self.old.client.get_transport.return_value.is_active.return_value=False
        with mock.patch.object(self.s,"connect_ai") as ai:
            result=self.restart()
        self.assertTrue(result["ok"],result)
        self.assertIn("训练器",result["message"])
        self.assertEqual(self.remote.call_args_list[3].kwargs["argv"],[])
        self.forward.assert_called_once()
        ai.assert_called_once_with(self.forward.return_value,"test1",cloud.TRAINER)
        self.s.api.call.assert_not_called()
        self.owner.open_url.assert_not_called()

    def test_bootstrap_bridge_reinstalled_without_redeploy(self):
        self.s.bindings["test1"]["bootstrap"]=True
        with mock.patch.object(cloud.cf, "bridge") as bridge:
            self.assertTrue(self.restart()["ok"])
            bridge.assert_called_once_with(self.old.client,cloud.APP_DIR,"/root/wwy-forge","webui")
        self.assertNotIn("forge",[c.args[2] for c in self.remote.call_args_list])

    def test_stop_timeout_never_launches(self):
        self.remote.side_effect=[dict(root="/root/wwy-forge",port=7860,active=True),
                                 cloud.CloudError("端口仍占用")]
        self.assertIn("端口仍占用",self.restart()["error"])
        self.assertEqual([c.args[2] for c in self.remote.call_args_list],["discover","stop_app"])
        self.old.close.assert_not_called()

    def test_cancel_before_stop_preserves_process(self):
        def observer(text):
            if "停止 Forge" in text:
                self.s.request("cancel",dict(iid="test1"))
        result=self.s.request("restart_app",dict(iid="test1"),observer=observer)
        self.assertIn("未停止应用",result["error"])
        self.assertEqual([c.args[2] for c in self.remote.call_args_list],["discover"])

    def test_ambiguous_discovery_refused_before_signal(self):
        self.s.bindings["test1"]=dict(kind="comfy")
        self.remote.side_effect=[dict(root="/opt/a",choices=["/opt/a","/opt/b"],port=8188,active=True)]
        self.assertIn("唯一",self.restart()["error"])
        self.assertEqual(self.remote.call_count,1)

    def test_early_forge_exit(self):
        self.fail=True
        self.assertIn("Forge 已退出 · 缺少依赖 example",self.restart()["error"])
        self.assertEqual(self.s.wait.call_count,2)
        self.forward.assert_not_called()
        self.old.close.assert_not_called()

    def test_preflight_and_no_power_calls(self):
        self.info["status"]="shutdown"
        self.assertFalse(self.restart()["ok"])
        self.info["status"]="running"
        self.s.known["test1"]["hint"]="other_trainer"
        self.assertFalse(self.restart()["ok"])
        self.s.known["test1"]["hint"]="comfy"
        self.s.bindings.clear()
        self.assertFalse(self.restart()["ok"])
        self.s._connect.assert_not_called()
        self.s.api.call.assert_not_called()

    def test_instance_lock_and_cancel_after_stop(self):
        entered=threading.Event()
        resume=threading.Event()
        def stop(client,report,op,**kw):
            if op=="stop_app":
                entered.set()
                resume.wait(4)
            return self.run_remote(client,report,op,**kw)
        self.remote.side_effect=stop
        with ThreadPoolExecutor(1) as pool:
            job=pool.submit(self.restart)
            try:
                self.assertTrue(entered.wait(2))
                task=self.s.request("status",{})["tasks"]["test1"]
                self.assertEqual(task["op"],"restart_app")
                self.assertIn("停止 Forge",task["status"])
                for op in ("restart_app","release","open","config_update"):
                    self.assertEqual(self.s.request(op,{"iid":"test1"})["busy_iid"],"test1")
                self.s.request("cancel",{"iid":"test1"})
            finally:
                resume.set()
            self.assertIn("应用已停止，点一键启动可重新启动",job.result(2)["error"])
        self.assertFalse(self.launched)
        self.assertFalse(self.s.task_status()["tasks"])
        self.old.close.assert_not_called()
        self.owner.open_url.assert_not_called()
        self.s.api.call.assert_not_called()


class Identify(unittest.TestCase):
    def kind(self, **found):
        rows = {k: dict(dict(port=0, active=False, root=""), **found.get(k, {})) for k in ("comfy", "webui", "trainer")}
        with mock.patch.object(worker, "discover", side_effect=lambda req: rows[req["kind"]]):
            return worker.run(dict(op="identify"))["kind"]

    def test_running_process_beats_a_shared_port(self):
        self.assertEqual(self.kind(webui=dict(port=7860, active=True, root="/w"), trainer=dict(port=7860)), "webui")
        self.assertEqual(self.kind(comfy=dict(port=8188)), "comfy")
        self.assertEqual(self.kind(comfy=dict(active=True), webui=dict(active=True)), "")

