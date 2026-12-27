"""Local HTTP end-to-end tests. No credentials, external download or SSH server."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_detectors as detectors
import cloud_files as cf
import cloud_mailbox as mailbox
import cloud_mirror as m
import cloud_transport as ct
import cloud_worker as worker


class Mirror(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(mock.patch.object(*a, **kw))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = tmp/"app"
        (self.root/"comfy").mkdir(parents=True)
        self.pages = pages = {"/": b'<head><script src="/file=x.js?123"></script></head>fn_index=1',
                              "/file=x.js?123": b"one", "/file=x.js?456": b"two",
                              "/extensions": b"[]", "/models": b'["loras"]', "/models/loras": b'["a.pt"]'}
        self.set_options("input.png")
        self.ops, self.results, self.fail = [], [], set()

        class App(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.respond(pages.get(self.path))

            def do_POST(self):
                self.respond(self.rfile.read(int(self.headers["Content-Length"])))

            def respond(self, data):
                self.send_response(404 if data is None else 200)
                self.send_header("X-Native", "yes")
                self.send_header("Content-Type", "text/html" if self.path == "/" else
                                 "application/javascript" if self.path.startswith("/file=") else "application/json")
                self.send_header("Content-Length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), App))
        threading.Thread(target=server.serve_forever, args=(.02,), daemon=True).start()
        stack.callback(server.shutdown)
        self.meta = dict(root=self.root.as_posix(), port=server.server_port)
        self.client = mock.MagicMock()
        self.conn = self.client.get_transport.return_value.open_channel
        self.conn.side_effect = lambda typ, addr, *a, **kw: socket.create_connection(addr, timeout=3)
        import cloud_download
        pool = cloud_download.Pool(lambda: self.client)
        stack.callback(pool.close)
        self.sftp = self.client.open_sftp.return_value.__enter__.return_value
        def opened(path, mode):
            source = worker.PACKS/Path(path).name
            handle = mock.MagicMock()
            def read(chunks, **kwargs):
                data = source.read_bytes()
                return [data[i:i+n] for i, n in chunks]
            handle.__enter__.return_value.readv.side_effect = read
            return handle
        self.sftp.open.side_effect = opened
        self.sftp.stat.side_effect = lambda path: (worker.PACKS/Path(path).name).stat()
        self.proc = self.patch(worker, "_processes")
        self.patch(worker, "app_python", return_value=str(tmp/"missing"))
        self.patch(worker, "emit")
        self.patch(worker, "MIRROR", tmp/"scan")
        self.patch(worker, "PACKS", tmp/"packs")
        self.patch(worker, "PROC", tmp/"proc")
        self.patch(m, "_local_roots", return_value=[])
        self.patch(ct, "remote", side_effect=self.remote)
        self.session = SimpleNamespace(home=tmp/"pc", owner=mock.Mock(cfg={}), report=mock.Mock(),
                                       transfer_settings=lambda: dict(relay_method="auto"),
                                       check=lambda: None, background_task=mock.Mock(), _context=mock.Mock())
        self.session.links = SimpleNamespace(pool=lambda *_: pool)
        self.session._context.get.return_value.iid = "abc"
        self.refreshed = threading.Event()

        def refresh(*args):
            m.refresh(self.session, "abc", self.client, self.t.kind, self.meta, quiet=True)
            self.refreshed.set()
        self.session.run_background = refresh
        self.t = m.forward(self.session, "abc", self.client, server.server_port)
        stack.callback(self.t.retire)
        self.front = self.t.front
        self.box = self.front.mail
        self.kind("webui")

    def kind(self, kind, birth="a"):
        self.t.kind = kind
        m.switch(self.session.home, kind, True)
        script = worker.ENTRY[kind]
        (self.root/script).parent.mkdir(exist_ok=True)
        (self.root/script).touch()
        self.proc.return_value = {123: (1, birth, ["python", script], self.root)}

    def set_options(self, name):
        self.pages["/object_info"] = json.dumps(dict(Node=dict(input=dict(required=dict(
            lora_name=[["a.pt"]], source=[[name]]))))).encode()

    def remote(self, client, report, op, **kw):
        self.ops.append(op)
        if op in self.fail:
            raise EOFError()
        got = worker.run(dict(op=op, **kw))
        self.results.append((op, got))
        return got

    def prepare(self):
        return m.prepare(self.session, "abc", self.client, self.t.kind, self.meta, force=False)

    def req(self, path="/", body=None, headers=None, port=None):
        c = HTTPConnection("127.0.0.1", port or self.t.local, timeout=4)
        try:
            c.request("POST" if body is not None else "GET", path, body, headers or {})
            r = c.getresponse()
            return SimpleNamespace(status=r.status, native=bool(r.getheader("X-Native")),
                                   body=r.read(), location=r.getheader("Location"))
        finally:
            c.close()

    def test_webui_canvas_components_and_missing_extension(self):
        web = self.root/"modules/web/nested"
        web.mkdir(parents=True)
        (web/"tool.js").write_bytes(b"tool")
        (web/"style.css").write_bytes(b"style")
        self.pages["/"] = (
            r'<head><script src="file=gone.js"></script><link href="/dead.css"></head>'
            r'<script>window.gradio_config = {"components": ['
            r'{"component_class_id":"canvas-v1"}, {"component_class_id" : "css_only"},'
            r'{"html":"<script src=\"file=modules/Canvas UI/canvas.js?mtime=7\u0026v=2\"></script>"}]};</script>'
        ).encode()
        canvas = "/file=modules/Canvas%20UI/canvas.js?mtime=7&v=2"
        component = "/custom_component/canvas-v1/component/"
        style = "/custom_component/css_only/component/style.css"
        self.pages.update({canvas: b"window.ForgeCanvas = {}", component+"index.js": b"component",
                           component+"style.css": b"canvas-css", style: b"only-css",
                           "/dead.css": b"<html>missing</html>"})
        self.assertTrue(self.prepare(), self.ops)
        self.assertFalse(self.req().native)
        self.ops.clear()
        for url, body in [(canvas, self.pages[canvas]), (component+"index.js", b"component"),
                          (component+"style.css", b"canvas-css"), (style, b"only-css"),
                          ("/webui-assets/nested/tool.js", b"tool"), ("/webui-assets/nested/style.css", b"style")]:
            with self.subTest(url=url):
                result = self.req(url)
                self.assertFalse(result.native)
                self.assertEqual(result.body, body)
        self.assertFalse(self.ops)
        self.assertTrue(self.req("/file=gone.js").native)
        self.assertTrue(self.req("/dead.css").native)
        self.assertTrue(self.req(canvas.replace("mtime=7", "mtime=8")).native)

    def test_webui_old_manifest_is_rescanned_once(self):
        self.prepare()
        self.front.state.pop("webui_scan")
        web = self.root/"modules/web"
        web.mkdir(parents=True)
        (web/"canvas.js").write_bytes(b"canvas")
        self.ops.clear()
        self.assertTrue(self.req().native)
        self.assertTrue(self.refreshed.wait(3))
        self.assertFalse(self.req().native)
        self.assertEqual(self.req("/webui-assets/canvas.js").body, b"canvas")
        self.prepare()
        self.assertEqual(self.ops.count("mirror_scan"), 1)

    def test_pack_once_and_versioned_script(self):
        self.assertTrue(self.prepare(), self.ops)
        self.assertFalse(self.req().native)
        self.assertIsNone(self.prepare())
        self.assertEqual(self.ops.count("mirror_pack"), 1)
        self.assertEqual(self.sftp.open.call_count, 1)
        self.assertFalse(list(worker.PACKS.iterdir()))
        self.ops.clear()
        for _ in range(4):
            self.assertFalse(self.req("/file=x.js?123").native)
        self.assertFalse(self.ops)
        self.assertEqual(self.req("/file=x.js?456").body, b"two")
        self.assertTrue(self.req("/file=x.js?456").native)
        for route in ("/prompt", "/api/prompt", "/run/predict", "/queue/join"):
            data = b'{"script_args":["X/Y/Z", "images/*", "x\\ny"], "data": [1,2]}'
            self.assertEqual(self.req(route, data).body, data)
        m.switch(self.session.home, "webui", False)
        self.assertTrue(self.req().native)
        self.assertTrue(self.req("/file=x.js?123").native)

    def test_restart_and_same_pid_rebuild(self):
        self.prepare()
        self.assertFalse(self.req().native)
        for n in (2, 3):
            if n == 2:
                self.kind("webui", "b")
            self.pages["/"] = self.pages["/"][:-1]+str(n).encode()
            self.refreshed.clear()
            self.assertTrue(self.req().native)
            self.assertTrue(self.refreshed.wait(3))
            self.assertTrue(self.req("/file=x.js?123").native)
            page = self.req()
            self.assertFalse(page.native)
            self.assertIn(("fn_index=%d" % n).encode(), page.body)

    def test_corrupt_then_missing(self):
        self.prepare()
        for broken in (True, False):
            self.assertFalse(self.req().native)
            path = self.front.blobs/self.front.state["files"]["/file=x.js?123"][2][0]
            if broken:
                path.write_bytes(b"corrupt")
            else:
                path.unlink()
            self.refreshed.clear()
            self.assertTrue(self.req().native)
            self.assertTrue(self.refreshed.wait(3))
            self.assertEqual(path.read_bytes(), b"one")

    def test_failed_pack_and_disconnect(self):
        self.fail.add("mirror_pack")
        self.assertIsNone(self.prepare())
        self.assertTrue(self.req().native)
        self.fail.clear()
        self.prepare()
        self.fail.add("mirror_id")
        self.assertTrue(self.req().native)
        self.conn.side_effect = EOFError()
        for w in range(4):                                   # 预开的通道在真断线时也是断的
            self.t._spares[w] = None
        with mock.patch.object(ct.Forward, "HOLD", 0), mock.patch.object(ct.Forward, "SPARE", 0):   # 不等重连，直接看断线时回什么
            self.assertEqual(self.req().status, 503)

    def test_comfy_delta_and_placement(self):
        self.kind("comfy")
        self.assertTrue(self.prepare(), self.ops)
        self.assertFalse(self.req().native)
        self.assertFalse(self.req("/api/object_info").native)
        self.assertEqual(self.results[-1][1]["pieces"], {})
        self.set_options("batch.txt")
        self.assertIn(b"batch.txt", self.req("/object_info/Node").body)
        self.assertTrue(self.results[-1][1]["pieces"])
        self.set_options("fresh.txt")
        self.fail.add("mirror_delta")
        result = self.req("/object_info")
        self.assertTrue(result.native)
        self.assertIn(b"fresh.txt", result.body)
        models = self.meta["root"]+"/models"
        f = cf.Files(self.session, self.client, self.meta["root"], "comfy", {"models": models})
        with mock.patch.object(cf, "remote", side_effect=self.remote):
            for name in ("b.pt", "c.pt"):
                part = self.root/"upload.part"
                part.write_bytes(b"ok")
                f.call("receive", dest=models+"/loras/"+name, part=str(part), size=2)
                self.session._context.get.return_value.iid = ""
        self.assertNotIn("", self.session.fronts)
        self.assertIn(b"b.pt", self.front.body("/object_info"))
        self.assertNotIn(b"c.pt", self.front.body("/object_info"))
        self.assertTrue(self.req("/object_info").native)
        self.fail.clear()
        self.pages["/object_info"] = self.pages["/object_info"].replace(b'"a.pt"', b'"a.pt", "b.pt"')
        updated = self.req("/api/object_info/Node")
        self.assertFalse(updated.native)
        self.assertIn(b"b.pt", updated.body)
        self.assertIn(b"fresh.txt", updated.body)

    def test_comfy_rescans_old_manifest_with_frontend_package(self):
        self.kind("comfy")
        self.prepare()
        self.front.state.pop("comfy_scan")
        package = self.root/"comfyui_frontend_package"
        static = package/"static"
        static.mkdir(parents=True)
        (static/"index.html").write_bytes(self.pages["/"])
        (static/"main.js").write_bytes(b"frontend")
        self.ops.clear()
        with mock.patch.object(worker.subprocess, "run", return_value=SimpleNamespace(stdout=str(package))) as run:
            self.prepare()
            self.assertEqual(run.call_args.args[0][0], worker.app_python.return_value)
        self.assertFalse(self.req().native)
        self.assertEqual(self.req("/main.js").body, b"frontend")
        self.prepare()
        self.assertEqual(self.ops.count("mirror_scan"), 1)

    def test_object_info_without_home_still_requires_matching_process(self):
        self.kind("comfy")
        self.prepare()
        self.front.state = self.front.serving = None
        self.set_options("after.txt")
        self.kind("comfy", "changed")
        self.ops.clear()
        self.assertTrue(self.req("/object_info").native)
        self.assertEqual(self.ops, ["mirror_delta"])
        self.front.state["id"] = ""
        self.assertTrue(self.req("/object_info").native)
        self.assertEqual(self.ops, ["mirror_delta"])
        with self.assertRaises(ValueError):
            worker.mirror_delta(dict(port=self.t.port, url="/object_info", have=[], identity=""))

    def test_parallel_lists_share_cold_manifest_and_one_delta(self):
        self.kind("comfy")
        self.prepare()
        self.front.state = self.front.serving = None
        self.set_options("shared.txt")
        old_read = m._read
        reads = []
        def read(path):
            if path == self.front.file:
                reads.append(path)
                time.sleep(.05)
            return old_read(path)
        self.patch(m, "_read", side_effect=read)
        waiting = threading.Event()
        class Listing(m.Future):
            def result(self, *args, **kwargs):
                waiting.set()
                return super().result(*args, **kwargs)
        self.patch(m, "Future", Listing)
        delta = self.front._delta
        def slow():
            return delta() if waiting.wait(2) else None
        self.patch(self.front, "_delta", side_effect=slow)
        self.ops.clear()
        barrier = threading.Barrier(2)
        def query(path):
            barrier.wait(2)
            return self.req(path)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(query, ["/object_info", "/api/object_info/Node"]))
        self.assertEqual(len(reads), 1)
        self.assertEqual(self.ops, ["mirror_delta"])
        for result in results:
            self.assertFalse(result.native)
            self.assertIn(b"shared.txt", result.body)

    def test_comfy_refresh_after_launcher_restart(self):
        self.kind("comfy")
        self.assertTrue(self.prepare(), self.ops)
        self.front.state = self.front.serving = None       # The page is still open; its home came from the previous launcher.
        self.set_options("late.txt")
        result = self.req("/api/object_info")
        self.assertFalse(result.native)
        self.assertIn(b"late.txt", result.body)
        self.assertTrue(self.req("/extensions").native)

    def poll(self, focus=0):
        return json.loads(self.req("/wwy_bridge/poll?t=%d" % focus).body)["item"]

    def ack(self, item):
        data = json.dumps(dict(id=item["id"], ok=True)).encode()
        self.assertTrue(json.loads(self.req("/wwy_bridge/ack", data).body)["known"])

    def waiters(self, count):
        with self.box.cv:
            self.assertTrue(self.box.cv.wait_for(lambda: len(self.box.waiting) == count, 2))

    def test_send_twice_after_old_poll_opens_once(self):
        from launcher_api import send
        self.patch(send, "_send_meta", return_value=SimpleNamespace())
        self.patch(send.sb, "to_infotext", side_effect=lambda _: {"text": "cat"})
        self.patch(send.sb, "webui_modules", return_value=[])
        wait = self.patch(self.box, "wait_open", return_value=False)
        clock = self.patch(mailbox, "time")
        clock.monotonic.return_value = 100
        self.box.polled = 97
        for now in (100, 119.99):
            clock.monotonic.return_value = now
            self.assertTrue(m.send(self.session, "abc", self.t, {})["queued"])
        self.session.owner.open_url.assert_called_once_with(self.t.url)
        wait.assert_called_once()
        self.assertEqual(len(self.box.items), 2)
        clock.monotonic.return_value = 120
        self.assertTrue(m.send(self.session, "abc", self.t, {})["queued"])
        self.assertEqual(self.session.owner.open_url.call_count, 2)
        self.req()
        clock.monotonic.return_value = 145
        self.assertTrue(self.box.busy_loading())
        item = self.poll()
        self.ack(item)
        self.assertFalse(self.box.busy_loading())

    def test_concurrent_sends_reserve_one_open(self):
        barrier = threading.Barrier(8)
        def post(i):
            barrier.wait(3)
            return self.box.post_load({"id": str(i)})
        with ThreadPoolExecutor(8) as pool:
            states = list(pool.map(post, range(8)))
        self.assertEqual(states.count((False, False)), 1)
        self.assertEqual(states.count((False, True)), 7)
        self.assertEqual(len(self.box.items), 8)

    def test_local_send_closed_loading_and_open(self):
        from launcher_api import send
        self.patch(send, "_send_meta", return_value=SimpleNamespace())
        self.patch(send.sb, "to_infotext", side_effect=lambda _: {"text": "cat"})
        self.patch(send.sb, "webui_modules", return_value=[])
        self.patch(self.box, "wait_open", return_value=False)
        self.assertTrue(json.loads(self.req("/wwy_bridge/pending").body)["poll"])
        self.assertTrue(m.send(self.session, "abc", self.t, {})["queued"])
        self.session.owner.open_url.assert_called_once_with(self.t.url)
        self.req()
        self.assertTrue(m.send(self.session, "abc", self.t, {})["queued"])
        self.session.owner.open_url.assert_called_once()
        first, second = self.poll(), self.poll()
        self.assertNotEqual(first["id"], second["id"])
        self.ack(first)
        self.ack(second)
        with ThreadPoolExecutor(2) as pool:
            tab = pool.submit(self.poll)
            self.waiters(1)
            sent = pool.submit(m.send, self.session, "abc", self.t, {})
            item = tab.result(3)
            self.assertEqual(item["infotext"], "cat")
            self.ack(item)
            self.assertTrue(sent.result(3)["ok"])
        self.assertFalse(self.box.items)
        self.session.owner.open_url.assert_called_once()

    def test_gone_resend_and_focused_tab(self):
        with socket.create_connection(("127.0.0.1", self.t.local)) as c:
            c.sendall(b"GET /wwy_bridge/poll HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.waiters(1)
        self.waiters(0)
        self.assertFalse(self.box.open())
        with ThreadPoolExecutor(2) as pool:
            old = pool.submit(self.poll, 1)
            self.waiters(1)
            active = pool.submit(self.poll, 99)
            self.waiters(2)
            self.box.put("load", {"id": "one"})
            self.assertEqual(active.result(2)["id"], "one")
            self.assertFalse(old.done())
            with mock.patch.object(mailbox, "RESEND", .03):
                redelivery = old.result(2)
            self.assertEqual(redelivery["id"], "one")
            self.ack(redelivery)
            self.assertTrue(self.box.wait_ack("one", .01)["ok"])
        self.assertFalse(self.box.items)
        self.conn.assert_not_called()

    def test_parallel_image_lane(self):
        self.kind("comfy")
        self.prepare()
        self.assertFalse(self.req().native)
        batches = []
        entered, release = threading.Event(), threading.Event()

        def preview(req):
            batches.append(req["paths"])
            entered.set()
            release.wait(2)
            return dict(images={k: base64.b64encode(k.encode()).decode() for k in req["paths"]})

        self.patch(worker, "preview", side_effect=preview)

        def image(n):
            path = "/api/view?filename=%d.png" % n
            r = self.req(path, headers={"Sec-Fetch-Dest": "image", "Sec-Fetch-Mode": "no-cors"})
            self.assertEqual(r.status, 307)
            port = urlsplit(r.location).port
            self.assertNotEqual(port, self.t.local)
            self.assertTrue(self.req(path, port=port).body.endswith(("/%d.png" % n).encode()))

        with ThreadPoolExecutor(16) as pool:
            tasks = [pool.submit(image, i % 8) for i in range(16)]
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(self.req().native)
                self.assertEqual(self.req("/prompt", b"xyz").body, b"xyz")
            finally:
                release.set()
            for task in tasks:
                task.result(4)
        self.assertTrue(any(len(row) > 1 for row in batches))
        self.assertEqual(sum(map(len, batches)), 8)
        self.assertFalse(self.front.previews.pending)
        self.assertEqual(self.req("/prompt", b"xyz", port=self.t._lane.local).status, 404)

    def test_preview_confined_to_images(self):
        out = self.root.parent/"output"
        out.mkdir()
        for file in (out/"ok.jpg", self.root/"ok.png", self.root.parent/"escape.png", self.root/"bad.txt"):
            file.write_bytes(bytes(210 << 10))
        def fake(args, **kw):
            return SimpleNamespace(stdout=json.dumps({k: "x" for k in args[3:]}))
        with mock.patch.object(worker.subprocess, "run", side_effect=fake):
            got = worker.run(dict(op="preview", root=str(self.root), kind="webui", extra=[str(out)],
                                  paths=["ok.png", str(out/"ok.jpg"), "bad.txt", "../escape.png",
                                         str(self.root.parent/"escape.png")]))
        self.assertEqual(set(got["images"]), {"ok.png", str(out/"ok.jpg")})

    def test_detector_repair_and_checksum(self):
        (self.root/"extensions/adetailer").mkdir(parents=True)
        self.pages["/detector"] = data = b"detector"
        url = "http://127.0.0.1:%d/detector" % self.t.port
        self.patch(detectors, "FILES", [("face.pt", len(data), hashlib.sha256(data).hexdigest(), url)])
        self.patch(urllib.request, "urlopen", urllib.request.build_opener(urllib.request.ProxyHandler({})).open)
        def fill():
            return detectors.ensure(self.session, self.client, str(self.root), "webui")
        self.assertIn("已补齐", fill())
        path = self.root/"models/adetailer/face.pt"
        self.assertEqual(path.read_bytes(), data)
        self.assertFalse(fill())
        path.write_bytes(b"my own model")            # 用户换成自己训练的：同名也不能盖掉
        self.assertFalse(fill())
        self.assertEqual(path.read_bytes(), b"my own model")
        path.unlink()
        self.pages["/detector"] = b"bad"
        self.assertIn("还缺", fill())
        self.pages["/detector"] = data
        self.assertIn("已补齐", fill())
        self.assertEqual(path.read_bytes(), data)

    def test_fixed_port(self):
        one = m.forward(self.session, "other", self.client, self.t.port)
        one.retire()
        two = m.forward(self.session, "other", self.client, self.t.port)
        try:
            self.assertEqual(one.local, two.local)
        finally:
            two.retire()

    def test_history_while_new_outputs_keep_arriving(self):
        f = cf.Files(self.session, self.client, self.meta["root"], "comfy")
        head = dict(more=True, copied=1, pending=True)
        f.sync_outputs = mock.Mock(side_effect=[head]*3+[dict(more=True, copied=10, offset=174)])
        for _ in range(3):
            got = f.watch_outputs(self.root, 110)
        self.assertEqual(got["copied"], 11)
        self.assertEqual(got["offset"], 174)
        self.assertTrue(got["pending"])
        self.assertEqual(f.sync_outputs.call_args.kwargs["offset"], 110)

    def test_busy_check_does_not_hold_manifest_lock(self):
        self.prepare()
        entered, release = threading.Event(), threading.Event()
        call = self.front._identity
        def paused(*args):
            entered.set()
            release.wait(2)
            return call(*args)
        self.patch(self.front, "_identity", side_effect=paused)
        with ThreadPoolExecutor(2) as pool:
            page = pool.submit(self.req)
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(self.front.gate.acquire(timeout=.2))
                self.front.gate.release()
                self.assertTrue(pool.submit(self.req).result(1).native)
            finally:
                release.set()
            self.assertTrue(page.result(2).native)
        self.assertFalse(self.req().native)


    def test_trainer_static_and_dynamic(self):
        self.kind("trainer")
        (self.root/"web").mkdir()
        (self.root/"web/ui.js").write_bytes(b"trainer")
        self.assertTrue(self.prepare())
        self.assertFalse(self.req().native)
        self.assertEqual(self.req("/ui.js").body, b"trainer")
        self.assertEqual(self.req("/api/train", b'{"epochs":3}').body, b'{"epochs":3}')

    def test_delta_changes_only_one_piece(self):
        self.kind("comfy")
        rows = {"n%d" % n: dict(name=str(n), desc="x"*80) for n in range(5000)}
        self.pages["/object_info"] = json.dumps(rows).encode()
        self.assertTrue(self.prepare())
        self.assertFalse(self.req().native)
        rows["n4999"]["desc"] = "new"
        self.pages["/object_info"] = json.dumps(rows).encode()
        self.assertEqual(self.req("/object_info").body, self.pages["/object_info"])
        delta = self.results[-1][1]
        self.assertEqual(len(delta["pieces"]), 1)
        self.assertGreater(len(delta["row"][2]), 1)

