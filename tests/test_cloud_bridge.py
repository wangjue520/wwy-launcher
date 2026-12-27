"""桥接插件：ComfyUI 自己报目录 → 云端读 → 启动器按它传模型 / 重启；导出给用户自己装的压缩包。"""
import base64
import hashlib
import importlib.util
import json
import os
import sys
import socket
import struct
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT/"app"))
import cloud_bridge as cb
import cloud_config as cc
import cloud_files as cf
import cloud_images as ci
import cloud_transport as ct
import cloud_worker as cw
import cloud_ws as ws


def load_where():
    spec = importlib.util.spec_from_file_location("wwy_where", cb.SOURCE/"where.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()

    def patch(self, obj, **values):
        for k, v in values.items():
            p = mock.patch.object(obj, k, v)
            p.start()
            self.addCleanup(p.stop)


class WhereTests(Case):
    def test_pick_prefers_default_then_first_writable(self):
        w = load_where()
        a, b = self.top/"a", self.top/"b"
        a.mkdir(), b.mkdir()
        self.assertEqual(w.pick([str(a), str(b)], [str(b)]), str(b))
        self.assertEqual(w.pick([str(a), str(b)], [str(self.top/"没登记")]), str(a))
        self.patch(w, writable=lambda p: p == str(b))
        self.assertEqual(w.pick([str(a), str(b)], [str(a)]), str(b))
        self.patch(w, writable=lambda p: False)
        self.assertEqual(w.pick([str(a)]), "")

    def test_writable_folder_not_created_yet(self):
        w = load_where()
        self.assertTrue(w.writable(str(self.top/"还没建"/"loras")))
        (self.top/"file").write_text("x")
        self.assertFalse(w.writable(str(self.top/"file")))

    def test_write_falls_back_and_cleans_dead(self):
        w = load_where()
        blocked = self.top/"blocked"
        blocked.write_text("这里是个文件，建不了文件夹")
        good = self.top/"good"
        good.mkdir()
        (good/"999999.json").write_text("{}")
        path = w.write({"pid": os.getpid()}, [str(blocked), str(good)])
        self.assertEqual(Path(path), good/("%d.json" % os.getpid()))
        self.assertEqual([p.name for p in good.iterdir()], [Path(path).name])

    def test_start_does_nothing_off_linux(self):
        w = load_where()
        with mock.patch.object(w.sys, "platform", "win32"), mock.patch.object(w, "write") as write:
            w.start()
        write.assert_not_called()


class WorkerTests(Case):
    def setUp(self):
        super().setUp()
        self.proc, self.folder = self.top/"proc", self.top/"bridge"
        self.proc.mkdir(), self.folder.mkdir()
        self.ports = set()
        self.patch(cw, PROC=self.proc, BRIDGE_DIRS=(self.folder,), probe=lambda p, kind: p in self.ports)

    def comfy(self, name):
        root = self.top/name
        (root/"comfy").mkdir(parents=True)
        for f in ("main.py", "folder_paths.py"):
            (root/f).write_text("")
        return root

    def process(self, pid, args, cwd, birth="77"):
        d = self.proc/str(pid)
        d.mkdir()
        (d/"stat").write_text("%d (py) S 1 " % pid + " ".join(["0"]*17) + " " + birth + " 0")
        (d/"cmdline").write_bytes("\0".join(args).encode()+b"\0")
        (d/"environ").write_bytes(b"")
        return d

    def report(self, pid, root, port, birth="77", paths=None, **extra):
        # Windows 上跑测试时盘符开头的路径会被当成无效，路径字段用 Linux 写法
        row = dict(format=1, pid=pid, birth=birth, port=port, root=str(root), cwd=str(root), python="/env/bin/python",
                   argv=["run.py", "--port", str(port)], paths=paths or {"models": "/data/m", "LoRA": "/data/m/loras"})
        row.update(extra)
        (self.folder/("%d.json" % pid)).write_text(json.dumps(row), encoding="utf-8")

    def test_wrapper_process_on_low_port_is_found(self):
        root = self.comfy("奇怪的名字")
        self.process(5, ["/env/bin/python", "/opt/run.py"], root)
        self.report(5, root, 80)
        self.ports = {80}
        got = cw.discover({"kind": "comfy", "expected": ["--port", "80"]})
        self.assertEqual((got["root"], got["port"], got["active"], got["bridge"]), (str(root), 80, True, True))
        self.assertEqual(got["paths"], {"models": "/data/m", "LoRA": "/data/m/loras"})
        self.assertEqual((got["python"], got["command"]), ("/env/bin/python", ["run.py", "--port", "80"]))
        self.assertTrue(got["args_match"])

    def test_original_command_is_kept_without_plugin(self):
        root = self.comfy("ComfyUI")
        self.process(5, ["python", "main.py", "--listen", "0.0.0.0", "--port", "80"], root)
        self.patch(cw, _entry=lambda args, cwd, kind: (root, 1), app_python=lambda *a: "/env/python")
        got = cw.discover({"kind": "comfy"})
        self.assertEqual(got["command"], ["main.py", "--listen", "0.0.0.0", "--port", "80"])
        self.assertNotIn("bridge", got)
        self.assertEqual(cb.shown({"kind": "comfy"}, got), "--listen 0.0.0.0 --port 80")

    def test_dead_reused_or_broken_reports_are_ignored(self):
        root = self.comfy("ComfyUI")
        self.report(8, root, 8188)                         # 进程不在了
        self.process(9, ["python", "x.py"], root, birth="100")
        self.report(9, root, 8188, birth="99")             # 编号被别的进程用了
        self.process(10, ["python", "x.py"], root)
        self.report(10, root, 8188, format=2)
        (self.folder/"11.json").write_text("{坏的")
        self.assertEqual(cw.bridges(), [])

    def test_bad_paths_are_dropped(self):
        root = self.comfy("ComfyUI")
        self.process(5, ["python", "x.py"], root)
        self.report(5, root, 8188, paths={"LoRA": "/a/../etc", "VAE": "relative", "别的": "/x", "output": "/out"})
        self.assertEqual(cw.bridges()[0]["paths"], {"output": "/out"})

    def test_two_comfy_prefers_reachable_and_honours_choice(self):
        a, b = self.comfy("a"), self.comfy("b")
        for pid, root, port in ((5, a, 8188), (6, b, 9000)):
            self.process(pid, ["python", "x.py"], root)
            self.report(pid, root, port)
        self.ports = {9000}
        self.assertEqual(cw.discover({"kind": "comfy"})["root"], str(b))
        self.ports = {8188, 9000}
        got = cw.discover({"kind": "comfy", "root": str(b)})
        self.assertEqual((got["root"], got["port"]), (str(b), 9000))
        self.assertEqual(cw.discover({"kind": "comfy", "port": 9000})["port"], 9000)

    def test_bridge_does_not_affect_other_kinds(self):
        root = self.comfy("ComfyUI")
        self.process(5, ["python", "x.py"], root)
        self.report(5, root, 8188)
        self.assertNotIn("bridge", cw.discover({"kind": "trainer"}))

    def test_stop_targets_include_wrapped_process(self):
        root = self.comfy("ComfyUI")
        self.process(5, ["/env/bin/python", "/opt/run.py"], root)
        self.report(5, root, 80)
        rows = {5: (1, "77", ["/env/bin/python", "/opt/run.py"], root)}
        self.assertEqual(cw._targets(rows, "comfy", root), ({5: "77"}, {80}))
        self.assertEqual(cw._targets(rows, "webui", root), ({}, set()))

    def test_find_comfy_by_content(self):
        deep = self.comfy("autodl/apps/AI工作台")
        self.comfy("site-packages/ComfyUI")
        self.assertEqual(cw.find_comfy(self.top), [deep])
        self.assertEqual(cw.find_comfy(self.top, depth=1), [])

    def test_bare_python_is_resolved_from_process_path(self):
        root = self.comfy("ComfyUI")
        env = self.top/"env"
        env.mkdir()
        exe = env/("python.exe" if os.name == "nt" else "python")
        exe.write_text("")
        exe.chmod(0o755)
        d = self.process(5, ["python", "main.py"], root)
        (d/"environ").write_bytes(("PATH=%s\0A=1\0" % env).encode())
        self.patch(cw, _processes=lambda: {5: (1, "77", ["python", "main.py"], root)})
        self.assertEqual(os.path.normcase(cw.app_python(root, "comfy")), os.path.normcase(str(exe)))

    def test_relaunch_uses_original_command(self):
        root = self.comfy("ComfyUI")
        self.patch(cw, LOG=self.top/"log")
        with mock.patch.object(cw.subprocess, "Popen") as popen:
            popen.return_value.pid = 3
            cw.launch(dict(kind="comfy", root=str(root), port=80, argv=["--port", "80"], python=sys.executable,
                           command=["run.py", "--listen", "0.0.0.0"], cwd=str(self.top)))
            self.assertEqual(popen.call_args[0][0], [sys.executable, "run.py", "--listen", "0.0.0.0"])
            self.assertEqual(popen.call_args[1]["cwd"], str(self.top))
            cw.launch(dict(kind="comfy", root=str(root), port=80, argv=["--port", "80"], python="/没有"))
            self.assertEqual(popen.call_args[0][0][1:], ["main.py", "--port", "80"])


class RestartTests(Case):
    """经网页通道连着时重启：应用一停通道就断"""
    def setUp(self):
        super().setUp()
        self.patch(cw, RESTART=self.top/"state"/"restart.json")
        self.stop = mock.Mock(return_value={})
        self.launch = mock.Mock(return_value={"pid": 5})
        self.patch(cw, stop_app=self.stop, launch=self.launch)
        self.patch(cw.os, waitpid=mock.Mock(return_value=(5, 0)))
        if not hasattr(os, "WNOHANG"):
            p = mock.patch.object(cw.os, "WNOHANG", 1, create=True)
            p.start()
            self.addCleanup(p.stop)
        self.req = dict(id="r1", kind="comfy", root="/r", port=80, old_port=80, argv=["--bad"], original=["main.py"])

    def state(self):
        return json.loads(cw.RESTART.read_text())

    def test_ready(self):
        self.patch(cw, probe=lambda port, kind: port == 80)
        cw._restart(self.req)
        self.assertEqual(self.state(), {"id": "r1", "state": "ready"})
        self.assertEqual(cw.relaunch({"id": "r1", "result": True})["state"], "ready")
        self.assertEqual(cw.relaunch({"id": "别的", "result": True}), {})

    def test_bad_options_restore_original_command(self):
        self.patch(cw, probe=lambda port, kind: self.launch.call_count == 2)
        cw._restart(self.req)
        self.assertEqual(self.state(), {"id": "r1", "state": "ready", "restored": True})
        self.assertEqual(self.launch.call_args[0][0]["command"], ["main.py"])

    def test_restore_uses_the_original_folder(self):
        self.patch(cw, probe=lambda port, kind: self.launch.call_count == 2)
        cw._restart(dict(self.req, original=["ComfyUI/main.py"], original_cwd="/root"))
        self.assertEqual(self.launch.call_args[0][0]["cwd"], "/root")

    def test_stop_refused_starts_nothing(self):
        self.stop.side_effect = ValueError("端口仍被占用")
        cw._restart(self.req)
        self.launch.assert_not_called()
        self.assertEqual((self.state()["state"], self.state()["error"]), ("failed", "端口仍被占用"))

    def test_original_command_failing_is_reported(self):
        self.patch(cw, probe=lambda port, kind: False)
        cw._restart(dict(self.req, command=["main.py"]))
        self.assertEqual((self.state()["state"], self.launch.call_count), ("failed", 1))

    def session(self, acquire):
        links = mock.Mock()
        links.acquire.side_effect = acquire
        return mock.Mock(links=links, inspect=mock.Mock(return_value={"port": 80}))

    def test_launcher_waits_until_channel_returns(self):
        s = self.session([ConnectionResetError(), ct.Unreachable("x"), "new", "new"])
        with mock.patch.object(ct, "remote", side_effect=[{"started": True}, {"state": "launching"},
                                                          {"state": "ready", "restored": True}]) as remote:
            got = cb.restart(s, "iid", {}, "old", {"kind": "comfy", "root": "/r", "port": 80},
                             {"port": 80, "command": ["main.py"]}, {"port": 80, "python": "/p"})
        self.assertEqual(got[:2], ("new", {"port": 80}))
        self.assertIn("恢复", got[2])
        self.assertEqual((remote.call_args_list[0].kwargs["port"], remote.call_args_list[0].kwargs["python"]), (80, "/p"))
        self.assertEqual(s.links.forget.call_count, 2)

    def test_launcher_reports_failure_and_timeout(self):
        profile = {"kind": "comfy", "root": "/r", "port": 80}
        with mock.patch.object(ct, "remote", side_effect=[{}, {"state": "failed", "error": "端口仍被占用"}]):
            with self.assertRaisesRegex(ct.CloudError, "端口仍被占用"):
                cb.restart(self.session(["c"]), "iid", {}, "old", profile, {}, {})
        with mock.patch.object(ct, "remote", return_value={}), self.assertRaisesRegex(ct.CloudError, "一直连不上"):
            cb.restart(self.session([]), "iid", {}, "old", profile, {}, {}, limit=-1)


class LauncherTests(Case):
    def test_role_paths_and_manual_models_folder(self):
        meta = {"paths": {"models": "/data/m", "LoRA": "/disk2/loras", "output": "/o"}}
        got = cb.merge(dict(meta), {"paths": {}})
        files = cf.Files(types.SimpleNamespace(report=None), None, "/root/ComfyUI", "comfy", got["paths"])
        self.assertEqual(files.directory("LoRA"), "/disk2/loras")
        self.assertEqual(files.directory("VAE"), "/root/ComfyUI/models/vae" if "models" not in got["paths"] else "/data/m/vae")
        got = cb.merge(dict(meta), {"paths": {"models": "/mine"}})
        files = cf.Files(types.SimpleNamespace(report=None), None, "/root/ComfyUI", "comfy", got["paths"])
        self.assertEqual(files.directory("LoRA"), "/mine/loras")
        self.assertEqual(files.directory("output"), "/o")

    def test_relaunch_rules(self):
        meta = dict(port=80, python="/p", command=["main.py"], cwd="/c")
        self.assertEqual(cb.relaunch(meta, {"kind": "comfy", "port": 0}),
                         dict(port=80, python="/p", command=["main.py"], cwd="/c"))
        self.assertNotIn("command", cb.relaunch(meta, {"kind": "comfy", "port": 0, "config": {"extra_args": "--x"}}))
        self.assertNotIn("command", cb.relaunch(meta, {"kind": "comfy", "port": 9000}))
        self.assertEqual(cb.relaunch(meta, {"kind": "webui", "port": 0}), {})

    def test_low_ports_allowed(self):
        self.assertEqual(ci.options({"kind": "comfy", "port": "80"})["port"], 80)
        self.assertIn("80", cc.argv({"kind": "comfy", "port": 80}))
        for port in (-1, 70000):
            with self.assertRaises(ci.CloudError):
                ci.options({"kind": "comfy", "port": port})

    def test_button_works_without_login(self):
        from launcher_api import cloud
        owner = mock.Mock(cfg={})
        session = cloud.Session(owner, self.top/"home")
        self.addCleanup(session.sync.stop)
        self.patch(cb, downloads=lambda: self.top)
        got = session.request("bridge_zip", {})
        self.assertTrue(got["ok"], got)
        owner.reveal_in_explorer.assert_called_once_with(got["path"])
        self.patch(cb, build=mock.Mock(side_effect=PermissionError("拒绝访问")))
        self.assertIn("没有存下来", session.request("bridge_zip", {})["error"])

    def test_export_zip(self):
        shown = []
        owner = types.SimpleNamespace(reveal_in_explorer=shown.append)
        self.patch(cb, downloads=lambda: self.top)
        for _ in range(2):                                   # 重复下载直接覆盖
            got = cb.export(owner)
        self.assertEqual(shown[-1], got["path"])
        folder = self.top/cb.FOLDER
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["wwy_launcher_bridge.zip", "使用方法.txt"])
        with zipfile.ZipFile(got["path"]) as z:
            names = z.namelist()
        self.assertIn("wwy_launcher_bridge/__init__.py", names)
        self.assertIn("wwy_launcher_bridge/where.py", names)
        self.assertIn("wwy_launcher_bridge/web/wwy_bridge.js", names)
        self.assertFalse([n for n in names if "__pycache__" in n])


class Server:
    """最小的 WebSocket 服务：收到什么回什么（可以加 ping、拆碎、收到 bye 就关）"""
    def __init__(self, status="101 Switching Protocols", chunk=0):
        self.status, self.chunk, self.pongs, self.masked = status, chunk, [], []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        f = c.makefile("rb")
        key = b""
        while (row := f.readline().strip()):
            if row.lower().startswith(b"sec-websocket-key:"):
                key = row.split(b":")[1].strip()
        accept = base64.b64encode(hashlib.sha1(key+ws._GUID).digest())
        # 第一帧和握手一起到
        c.sendall(b"HTTP/1.1 " + self.status.encode() + b"\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
                  + self.frame(2, b"SSH-hi\n") + self.frame(9, b"ping"))
        try:
            while True:
                a, b = f.read(2)
                size = b & 127
                if size > 125:
                    size = int.from_bytes(f.read(2 if size == 126 else 8), "big")
                self.masked.append(bool(b & 128))
                mask = f.read(4)
                data = bytes(x ^ mask[i % 4] for i, x in enumerate(f.read(size)))
                if a & 15 == 10:
                    self.pongs.append(data)
                elif data == b"bye":
                    c.sendall(self.frame(2, b"last") + self.frame(8, b""))
                else:
                    c.sendall(self.frame(2, data))
        except (OSError, ValueError):
            c.close()

    @staticmethod
    def frame(op, data):
        size = len(data)
        head = bytes([128 | op]) + (bytes([size]) if size < 126 else b"\x7e"+struct.pack(">H", size)
                                    if size < 65536 else b"\x7f"+struct.pack(">Q", size))
        return head + data


class WebChannelTests(Case):
    def setUp(self):
        super().setUp()
        self.patch(ws, _found={}, _finding={})
        self.info = dict(id="abcdefgh12345678", password="x", ssh_domain="a.example", ssh_port="22",
                         web_url="https://abcdefgh12345678-80.container.x-gpu.com")

    def serve(self, **kw):
        server = Server(**kw)
        self.addCleanup(server.sock.close)
        return server

    def read(self, s, n):
        data = b""
        while len(data) < n:
            got = s.recv(65536)
            if not got:
                break
            data += got
        return data

    def test_round_trip_all_frame_sizes(self):
        server = self.serve()
        s = ws.open_ws("127.0.0.1", "/x", server.port, tls=False)
        self.addCleanup(s.close)
        s.settimeout(10)
        self.assertEqual(self.read(s, 7), b"SSH-hi\n")
        for size in (1, 125, 126, 65535, 65536, 300000):
            data = os.urandom(size)
            s.sendall(data)
            self.assertEqual(self.read(s, size), data)
        self.assertEqual(server.pongs, [b"ping"])
        self.assertTrue(all(server.masked))

    def test_slow_reader_loses_nothing(self):
        server = self.serve()
        s = ws.open_ws("127.0.0.1", "/x", server.port, tls=False)
        self.addCleanup(s.close)
        s.settimeout(20)
        self.read(s, 7)
        data = os.urandom(3 << 20)
        t = threading.Thread(target=s.sendall, args=(data,), daemon=True)
        t.start()
        time.sleep(.5)                      # 这段时间不收，两边都会攒满
        self.assertEqual(hashlib.sha1(self.read(s, len(data))).digest(), hashlib.sha1(data).digest())

    def test_close_delivers_the_tail(self):
        server = self.serve()
        s = ws.open_ws("127.0.0.1", "/x", server.port, tls=False)
        self.addCleanup(s.close)
        s.settimeout(10)
        self.read(s, 7)
        s.sendall(b"bye")
        self.assertEqual(self.read(s, 99), b"last")

    def test_refused_upgrade(self):
        server = self.serve(status="503 No")
        with self.assertRaises(ConnectionError):
            ws.open_ws("127.0.0.1", "/x", server.port, tls=False)

    def test_host_only_for_the_same_instance(self):
        self.assertEqual(ws.host_for(self.info, 8188), "abcdefgh12345678-8188.container.x-gpu.com")
        self.assertEqual(ws.host_for({"id": "abcdefgh12345678", "web_url": "https://other-80.evil.com"}, 80),
                         "abcdefgh12345678-80.container.x-gpu.com")
        self.assertEqual(ws.host_for({"id": "../x"}, 80), "")

    def test_finds_port_once_for_many_dials(self):
        calls = []
        self.patch(ws, _hello=lambda info, p: calls.append(p) or (p if p == 9001 else 0))
        info = dict(self.info, app_port=9001)
        ts = [threading.Thread(target=ws.find, args=(info,)) for _ in range(8)]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(len(calls), len(set(calls)))        # 每个端口最多问一次
        self.assertLessEqual(set(calls), {9001, *ws.PORTS})
        self.assertTrue(ws.preferred(info["id"]))

    def connect(self, login, dial=None):
        with mock.patch.object(ct, "_login", side_effect=login) as m, \
                mock.patch.object(ws, "dial", return_value=dial) as d:
            try:
                return ct.connect(self.info, {}, None), m, d
            except Exception as exc:
                return exc, m, d

    def test_direct_entry_first(self):
        got, login, dial = self.connect(["client"])
        self.assertEqual(got, "client")
        dial.assert_not_called()

    def test_falls_back_to_web_channel(self):
        client = types.SimpleNamespace()
        got, login, dial = self.connect([ConnectionResetError(), client], dial="sock")
        self.assertIs(got, client)
        self.assertTrue(client._wwy_web)
        self.assertEqual(login.call_args[0][3], "sock")

    def test_no_ssh_entry_at_all(self):
        self.info["ssh_port"] = ""
        client = types.SimpleNamespace()
        got, login, dial = self.connect([client], dial="sock")
        self.assertEqual((got, login.call_count), (client, 1))
        got, login, dial = self.connect([])
        self.assertIsInstance(got, ct.Unreachable)
        self.assertIn("没有开放 SSH", str(got))

    def test_wrong_password_never_tries_another_way(self):
        import paramiko
        got, login, dial = self.connect([paramiko.AuthenticationException()], dial="sock")
        self.assertIsInstance(got, paramiko.AuthenticationException)
        dial.assert_not_called()
        got, _, dial = self.connect([ct.CloudError("SSH 主机指纹改变")], dial="sock")
        self.assertIn("指纹", str(got))
        dial.assert_not_called()

    def test_plugin_gone_returns_to_direct_entry(self):
        ws._found[self.info["id"]] = (8188, time.monotonic()+99)
        got, login, dial = self.connect(["client"], dial=None)
        self.assertEqual((got, login.call_count), ("client", 1))
        self.assertEqual(len(login.call_args[0]), 3)


if __name__ == "__main__":
    unittest.main()
