"""桥接插件自动安装：云端找到正在用的 custom_nodes；SSH 不通走 Jupyter；打开实例时顺手装。"""
import base64
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT/"app"))
import cloud_bridge as cb
import cloud_jupyter as cj
import cloud_worker as cw
import cloud_ws as ws
from cloud_transport import CloudError, Unreachable

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
INFO = dict(id="abcdefgh1234", status="running", jupyter_url="https://abcdefgh1234-8888.container.x-gpu.com/lab",
            jupyter_token="秘密".encode().hex())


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


class TargetTests(Case):
    """云端：不同镜像的目录和启动方式"""

    def comfy(self, name):
        root = self.top/name
        (root/"comfy").mkdir(parents=True)
        (root/"main.py").write_text("")
        return root

    def install(self, roots, rows=(), active=False, paths=None, bridge=False, port=0, command=None, queue=None):
        meta = dict(choices=[str(r) for r in roots], active=active, paths=paths or {}, port=port)
        if bridge:
            meta["bridge"] = True
        if command:
            meta["command"] = command
        self.patch(cw, discover=lambda req: meta, _local_get=lambda *a: (queue, ""),
                   _processes=lambda: {n+50: (1, "7", args, cwd) for n, (args, cwd) in enumerate(rows)})
        return cw.run(dict(op="bridge_install", kind="comfy", files=cb.files()))

    def installed(self, folder):
        return (Path(folder)/cb.NAME/"__init__.py").is_file() and (Path(folder)/cb.NAME/"web"/"wwy_bridge.js").is_file()

    def test_plain(self):
        root = self.comfy("ComfyUI")
        got = self.install([root], active=True, port=8188, command=["main.py"], queue=b'{"queue_running":[],"queue_pending":[]}')
        self.assertEqual(got["folder"], str(root/"custom_nodes"))
        self.assertTrue(self.installed(got["folder"]))
        self.assertEqual((got["changed"], got["busy"], got["loaded"]), (True, False, False))
        self.assertFalse(self.install([root], active=True)["changed"])                    # 再装一次什么都不动
        self.assertEqual([p for p in (root/"custom_nodes").rglob("*.part")], [])

    def test_old_version_is_updated_and_neighbours_untouched(self):
        root = self.comfy("ComfyUI")
        old = root/"custom_nodes"/cb.NAME
        old.mkdir(parents=True)
        (old/"__init__.py").write_text("旧的", encoding="utf-8")
        (root/"custom_nodes"/"别人的.py").write_text("x")
        self.assertTrue(self.install([root], active=True)["changed"])
        self.assertTrue(self.installed(root/"custom_nodes"))
        self.assertEqual((root/"custom_nodes"/"别人的.py").read_text(), "x")

    def test_reported_folder_wins(self):
        """--base-directory、插件自己报的 custom_nodes：装到那里，不是程序旁边"""
        root = self.comfy("app")
        got = self.install([root], active=True, paths={"plugins": str(self.top/"data"/"custom_nodes")})
        self.assertTrue(self.installed(self.top/"data"/"custom_nodes"))
        self.assertFalse((root/"custom_nodes").exists())
        self.assertEqual(got["folder"], str(self.top/"data"/"custom_nodes"))

    def test_wrapper_among_copies(self):
        """磁盘上有好几份，用别的名字的 Python 启动：看谁在用"""
        a, b = self.comfy("a"), self.comfy("b")
        got = self.install([a, b], [(["/env/bin/py-comfy", "-u", str(b/"main.py")], self.top), (["bash"], a)])
        self.assertEqual(got["root"], str(b))
        got = self.install([a, b], [(["python3", "/opt/run.py", "--base-directory=" + str(self.top/"d")], a)])
        self.assertEqual(got["folder"], str(self.top/"d"/"custom_nodes"))

    def test_ambiguous_asks_and_writes_nothing(self):
        a, b = self.comfy("a"), self.comfy("b")
        got = self.install([a, b])
        self.assertEqual(got, {"choices": [str(a), str(b)]})
        self.assertFalse((a/"custom_nodes").exists() or (b/"custom_nodes").exists())
        both = [(["python", str(a/"main.py")], a), (["python", str(b/"main.py")], b)]
        self.assertIn("choices", self.install([a, b], both, active=True))

    def test_not_found_blocked_busy(self):
        with self.assertRaisesRegex(ValueError, "没有找到"):
            self.install([])
        root = self.comfy("ComfyUI")
        got = self.install([root], active=True, port=80, command=["main.py", "--disable-all-custom-nodes"],
                           queue=b'{"queue_running":[[1]],"queue_pending":[]}')
        self.assertTrue(got["blocked"] and got["busy"])

    def test_readonly_folder_says_where(self):
        root = self.comfy("ComfyUI")
        (root/"custom_nodes").write_text("是个文件")
        with self.assertRaisesRegex(ValueError, "写不进"):
            self.install([root])

    def test_names_cannot_escape(self):
        root = self.comfy("ComfyUI")
        self.patch(cb, files=lambda: {"../../evil.py": ""})
        with self.assertRaises(ValueError):
            self.install([root])
        self.assertFalse((root/"evil.py").exists())


class FakeJupyter:
    """够用的 JupyterLab：建内核、执行一段代码、删内核。真的在子进程里跑收到的代码"""

    def __init__(self, status=201, split=1, silent=False):
        self.status, self.split, self.silent = status, split, silent
        self.seen, self.alive = [], 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        with c:
            head = b""
            while b"\r\n\r\n" not in head:
                head += c.recv(1)
            text = head.decode("latin-1")
            line = text.split("\r\n")[0]
            fields = {k.lower(): v.strip() for k, _, v in (r.partition(":") for r in text.split("\r\n")[1:])}
            left = int(fields.get("content-length") or 0)       # 请求体要读完：没读完就关，Windows 会让对方收到 10054
            while left > 0:
                left -= len(c.recv(left)) or left
            self.seen.append((line, fields.get("authorization", "")))
            if "upgrade" in fields:
                return self.channel(c, fields)
            body = b'{"id":"k1"}' if line.startswith("POST") else b""
            code = self.status if line.startswith("POST") else 204
            self.alive += 1 if line.startswith("POST") else -1
            c.sendall(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (code, len(body)) + body)

    def send(self, c, msg):
        data = json.dumps(msg).encode()
        size = max(1, len(data)//self.split)
        parts = [data[i:i+size] for i in range(0, len(data), size)]
        for n, part in enumerate(parts):
            first = (0x80 if n == len(parts)-1 else 0) | (1 if n == 0 else 0)
            c.sendall(bytes([first, 126]) + len(part).to_bytes(2, "big") + part)

    def channel(self, c, fields):
        import contextlib
        import io
        accept = base64.b64encode(hashlib.sha1(fields["sec-websocket-key"].encode()+GUID).digest())
        c.sendall(b"HTTP/1.1 101 X\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "+accept+b"\r\n\r\n")
        f = c.makefile("rb")
        op, size = f.read(2)
        size &= 0x7F
        size = int.from_bytes(f.read(2 if size == 126 else 8), "big") if size > 125 else size
        mask = f.read(4)
        data = f.read(size)
        self.op = op & 15
        msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        if self.silent:
            time.sleep(6)
            return
        parent = {"msg_id": msg["header"]["msg_id"]}
        self.send(c, dict(msg_type="status", parent_header={"msg_id": "别人的"}, content=dict(execution_state="idle")))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(msg["content"]["code"], {})
        text = out.getvalue()
        for piece in (text[:5], text[5:]):
            self.send(c, dict(msg_type="stream", parent_header=parent, content=dict(name="stdout", text=piece)))
        self.send(c, dict(msg_type="status", parent_header=parent, content=dict(execution_state="idle")))


class JupyterTests(Case):
    def open(self, server, info=INFO):
        self.addCleanup(server.sock.close)
        self.patch(cj.Jupyter, tls=False)
        j = cj.Jupyter(info)
        j.host, j.port = "127.0.0.1", server.port
        return j

    def test_runs_worker_and_cleans_up(self):
        for split in (1, 7):
            s = FakeJupyter(split=split)
            with mock.patch.dict(os.environ, {"MPLBACKEND": "module://inline"}), self.open(s) as j:
                with self.assertRaisesRegex(CloudError, "未知任务"):
                    j.run("没有这个")
                self.assertEqual(j.run("exists", dest=str(self.top/"没有的文件")), {"skip": False})
            self.assertEqual((s.op, s.alive), (1, 0))                  # 文本帧；内核删干净了
            self.assertTrue(all(auth == "token " + INFO["jupyter_token"] for _, auth in s.seen))
            self.assertFalse(any(INFO["jupyter_token"] in line for line, _ in s.seen))    # 令牌不进网址

    def test_address_shapes(self):
        for url, base in (("https://a-8888.x-gpu.com/lab?token=abc", ""), ("https://a-8888.x-gpu.com", ""),
                          ("https://a.x-gpu.com/jupyter/lab/", "/jupyter"), ("https://a.x-gpu.com/lab/tree/root", ""),
                          ("https://a.x-gpu.com/tree", "")):
            j = cj.Jupyter(dict(status="running", jupyter_url=url))
            self.assertEqual(j.base, base, url)
        self.assertEqual(cj.Jupyter(dict(status="running", jupyter_url="https://a.b/lab?token=abc")).headers["Authorization"], "token abc")

    def test_closed_by_author(self):
        with self.assertRaisesRegex(CloudError, "没有开放 Jupyter"):
            cj.Jupyter(dict(INFO, jupyter_url=""))
        for status in (302, 403):
            with self.assertRaisesRegex(CloudError, "Jupyter 不让进"):
                self.open(FakeJupyter(status=status)).__enter__()

    def test_timeout_and_cancel(self):
        with self.open(FakeJupyter(silent=True)) as j:
            with self.assertRaisesRegex(CloudError, "没有在时间内"):
                j.run("perf", timeout=2.5)

            def stop():
                raise CloudError("已停止等待")
            j.check = stop
            with self.assertRaisesRegex(CloudError, "已停止等待"):
                j.run("perf")


class Remote:
    """假的 Jupyter：按操作返回写好的结果"""
    def __init__(self, row, states=({"state": "ready"},)):
        self.row, self.states, self.calls = row, list(states), []

    def __call__(self, info, check):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def run(self, op, report=None, **kw):
        self.calls.append((op, kw))
        if op == "bridge_install":
            return dict(self.row)
        return self.states.pop(0) if kw.get("result") else dict(started=True)


ROW = dict(root="/r", folder="/r/custom_nodes", changed=True, port=80, active=True, loaded=False,
           command=["main.py", "--port", "80"], cwd="/r", python="/env/python", blocked=False, busy=False)
COMFY = dict(kind="comfy", root="", port=0)


class FlowTests(Case):
    def setUp(self):
        super().setUp()
        self.session = mock.Mock()
        self.finds = [80]
        self.patch(ws, find=lambda info: self.finds.pop(0) if len(self.finds) > 1 else self.finds[0], forget=lambda iid: None)

    def jupyter(self, row=(), **kw):
        r = Remote(dict(ROW, **dict(row)), **kw)
        self.patch(cj, Jupyter=r)
        return r

    def test_jupyter_installs_restarts_with_original_command(self):
        r = self.jupyter(states=[{}, {"state": "launching"}, {"state": "ready"}])
        self.assertTrue(cb.by_jupyter(self.session, INFO, COMFY)["ready"])
        kw = r.calls[1][1]
        self.assertEqual((kw["command"], kw["python"], kw["cwd"], kw["port"]), (ROW["command"], "/env/python", "/r", 80))

    def test_jupyter_never_interrupts_or_guesses(self):
        for row, text in ((dict(busy=True), "正在跑图"), (dict(command=[]), "认不出")):
            r = self.jupyter(row)
            with self.assertRaisesRegex(CloudError, text):
                cb.by_jupyter(self.session, INFO, COMFY)
            self.assertEqual([c[0] for c in r.calls], ["bridge_install"])
        r = self.jupyter(dict(port=0, active=False))
        self.assertNotIn("ready", cb.by_jupyter(self.session, INFO, COMFY))          # 还没启动：等它自己起来
        r = self.jupyter(dict(changed=False, loaded=True))
        self.assertTrue(cb.by_jupyter(self.session, INFO, COMFY)["ready"])
        self.assertEqual(len(r.calls), 1)                                            # 已经在用了，不重启

    def test_restart_failure_is_told(self):
        self.jupyter(states=[{"state": "failed", "error": "起不来"}])
        with self.assertRaisesRegex(CloudError, "起不来"):
            cb.by_jupyter(self.session, INFO, COMFY)

    def test_button_uses_ssh_first(self):
        self.patch(cb.ct, remote=mock.Mock(return_value=dict(ROW)))
        r = self.jupyter()
        got = cb.install(self.session, INFO, COMFY)
        self.assertEqual((got["can_restart"], got["ready"], r.calls), (True, False, []))
        self.assertIn("/r/custom_nodes", got["message"])
        cb.ct.remote.return_value = dict(ROW, blocked=True)
        self.assertIn("不会生效", cb.install(self.session, INFO, COMFY)["warning"])
        cb.ct.remote.return_value = dict(choices=["/a", "/b"])
        self.assertEqual(cb.install(self.session, INFO, COMFY)["choices"], ["/a", "/b"])

    def test_button_falls_back_and_explains(self):
        self.session.links.acquire.side_effect = Unreachable("入口不通")
        self.jupyter()
        self.assertTrue(cb.install(self.session, INFO, COMFY)["ready"])
        self.patch(cj, Jupyter=mock.Mock(side_effect=CloudError("这个镜像没有开放 Jupyter")))
        with self.assertRaisesRegex(CloudError, "装不了.*没有开放 Jupyter"):
            cb.install(self.session, INFO, COMFY)
        self.session.links.acquire.side_effect = CloudError("密码不对")
        with self.assertRaisesRegex(CloudError, "密码不对"):
            cb.install(self.session, INFO, COMFY)

    def test_quiet_never_breaks_opening(self):
        remote = mock.Mock(return_value=dict(ROW))
        self.patch(cb.ct, remote=remote)
        self.assertIn("自动装好", cb.quiet(self.session, None, COMFY))
        self.assertEqual(cb.quiet(self.session, None, COMFY, True), "")        # 正要重启，不用再说「下次生效」
        for row in (dict(ROW, changed=False), dict(ROW, active=False, port=0), dict(choices=["/a", "/b"])):
            remote.return_value = row
            self.assertEqual(cb.quiet(self.session, None, COMFY), "")
        remote.side_effect = CloudError("没有找到 ComfyUI 文件夹")
        self.assertEqual(cb.quiet(self.session, None, COMFY), "")
        remote.reset_mock()
        cb.quiet(self.session, None, dict(kind="webui"))
        remote.assert_not_called()
        remote.side_effect = ConnectionError()
        with self.assertRaises(ConnectionError):
            cb.quiet(self.session, None, COMFY)

    def test_early(self):
        e = cb.Early()
        calls = []

        def go(result):
            def run(*a):
                calls.append(1)
                if isinstance(result, Exception):
                    raise result
                return result
            self.patch(cb, by_jupyter=run)
        go(OSError())
        self.assertFalse(e.attempt(self.session, INFO, COMFY, 10))        # SSH 可能马上就通，先不动
        self.assertEqual(calls, [])
        self.assertFalse(e.attempt(self.session, INFO, COMFY, 41))
        self.assertFalse(e.attempt(self.session, INFO, COMFY, 45))        # 隔一会儿再试
        self.assertEqual(len(calls), 1)
        go(dict(ROW, ready=True))
        self.assertTrue(e.attempt(self.session, INFO, COMFY, 70))
        go(CloudError("没有开放 Jupyter"))
        self.assertFalse(e.attempt(self.session, INFO, COMFY, 100))
        self.assertFalse(e.attempt(self.session, INFO, COMFY, 500))       # 说清楚原因以后不再试
        self.assertEqual((len(calls), e.note), (3, "没有开放 Jupyter"))
        self.assertFalse(cb.Early().attempt(self.session, INFO, dict(kind="trainer"), 99))
        shut, there = dict(INFO, ssh_port=""), dict(INFO, ssh_port=22)
        self.assertFalse(e.shut(shut, 100))                               # 刚开机，端口可能还没分下来
        self.assertTrue(e.shut(shut, 160))
        self.assertFalse(e.shut(there, 160) or cb.Early().shut(shut, 160))
        self.assertIn("作者关掉了", e.gave_up(shut, 160))
        self.assertIn("12 分钟", e.gave_up(there, 725))
        self.assertIn("没有开放 Jupyter", e.gave_up(there, 725))

    def test_waiting_survives_network_blips(self):
        e, links = cb.Early(), mock.Mock()
        links.info.side_effect = [CloudError("抖"), CloudError("抖"), dict(INFO, n=1)] + [CloudError("断")]*5
        old = dict(INFO)
        self.assertIs(e.refresh(links, "x", old), old)
        self.assertIs(e.refresh(links, "x", old), old)
        self.assertEqual(e.refresh(links, "x", old)["n"], 1)
        for _ in range(4):
            e.refresh(links, "x", old)
        with self.assertRaisesRegex(CloudError, "断"):
            e.refresh(links, "x", old)
        links.info.side_effect = [dict(INFO, status="shutdown")]
        with self.assertRaisesRegex(CloudError, "未运行"):
            cb.Early().refresh(links, "x", old)


if __name__ == "__main__":
    unittest.main()
