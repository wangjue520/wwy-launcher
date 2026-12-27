"""Offline transfer regression tests. No accounts, external traffic or GPU."""
import hashlib
import json
import os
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
from launcher_api import cloud
import cloud_files as cf
import cloud_relay as cr
import cloud_transport as ct
import cloud_worker as worker

SECRET = "ms-LOCAL-TEST-SECRET"
MIB = 1 << 20


class RelayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.s = cloud.Session(mock.Mock(cfg={}), self.tmp)
        self.s.api = mock.Mock(token="fake-xgc")
        self.info = dict(id="xyz", status="running", name="ComfyUI")
        self.s.api.instance.return_value = self.info
        self.s.api.call.side_effect = lambda op: {"list": [self.info] if op == "instances" else []}
        self.logs = []
        self.s.report = self.logs.append
        self.src = self.tmp/"training.zip"
        with self.src.open("wb") as stream:
            stream.truncate(6*MIB)
        self.f = cf.Files(self.s, mock.Mock(), self.tmp.as_posix(), "comfy")
        self.f.call = mock.Mock(return_value={"skip":False})

    def patch(self, obj, name, **kw):
        p = mock.patch.object(obj, name, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def test_settings_restore_and_logout(self):
        self.s.remember = True
        for method in ("bogus", "modelscope"):
            self.assertFalse(self.s.request("relay_method", {"method":method})["ok"])
        for method in cr.METHODS:
            self.assertEqual(self.s.request("relay_method", {"method":method}), dict(ok=True, relay_method=method))
        with mock.patch.object(ct, "XGC", return_value=self.s.api):
            login = self.s.request("login", {"restore":True})
        self.assertEqual(login["relay_method"], method)
        self.assertEqual(self.s.request("refresh", {})["relay_method"], method)
        with mock.patch.object(self.s, "save", side_effect=OSError(SECRET)):
            self.assertFalse(self.s.request("relay_method", {"method":"auto"})["ok"])
        self.assertEqual(self.s.relay_method, method)
        self.s.request("logout", {})
        self.assertEqual(self.s.relay_method, "auto")

    def test_old_modelscope_settings_fall_back_to_auto_and_token_is_dropped(self):
        old = dict(token="fake-xgc", relay_method="modelscope", modelscope=SECRET, modelscope_user="demo")
        self.s.file.write_bytes(ct.protect(json.dumps(old).encode()))
        with mock.patch.object(ct, "XGC", return_value=self.s.api):
            login = self.s.request("login", {"restore":True})
        self.addCleanup(self.s.reset)     # 登录会给运行中的实例起同步线程，不停掉会混进后面的测试
        self.assertTrue(login["ok"])
        self.assertEqual(login["relay_method"], "auto")
        self.assertNotIn("modelscope", login)
        saved = ct.protect(self.s.file.read_bytes(), True)
        self.assertNotIn(SECRET, saved if isinstance(saved, str) else saved.decode())

    def test_skip_before_catalog_or_relay(self):
        self.f.call.return_value = dict(skip=True)
        matched = self.patch(self.f, "matched")
        self.f.upload(self.src, "input")
        matched.assert_not_called()
        self.assertEqual(self.f.call.call_count, 1)

    def test_catalog_prefers_modelscope_then_mirror_then_direct(self):
        src = self.tmp / "x.safetensors"
        self.src.rename(src)
        sha = hashlib.sha256(src.read_bytes()).hexdigest()
        opt = dict(sha256=sha.upper(), src=[dict(hf="demo/weights", path="folder/a b.bin")])
        catalog = dict(models=[dict(versions=[dict(components=[dict(options=[opt])])])])
        routes = []
        def step(op, **kw):
            if op == "exists":
                return dict(skip=False)
            routes.append(kw["route"])
            raise ct.CloudError("unavailable")
        self.f.call.side_effect = step
        with mock.patch("model_catalog.load", return_value=catalog), \
                mock.patch.object(self.f, "_direct", side_effect=lambda *a:routes.append("direct")):
            self.f.upload(src, "LoRA")
        self.assertEqual(routes, ["目录直下 · 魔搭", "目录直下 · hf-mirror.com",
                                  "目录直下 · huggingface.co", "direct"])

    def test_catalog_success_never_uploads(self):
        src = self.tmp / "x.safetensors"
        self.src.rename(src)
        self.patch(self.f, "matched", return_value=[("魔搭", "https://modelscope.cn/model", False)])
        direct = self.patch(self.f, "_direct")
        self.f.upload(src, "LoRA")
        direct.assert_not_called()
        self.assertEqual(self.f.call.call_args.kwargs["route"], "目录直下 · 魔搭")

    def test_forced_and_threshold(self):
        self.s.oss = {"key":"fake"}
        self.s.hf = "dummy"
        self.patch(self.f, "matched", side_effect=AssertionError)
        direct = self.patch(self.f, "_direct")
        relay = self.patch(self.f, "_relay", side_effect=TimeoutError)
        for method in ("direct", "oss", "hf"):
            self.s.relay_method = method
            self.f.upload(self.big(), "LoRA")
        self.assertEqual([c.args[2] for c in relay.call_args_list], ["oss","hf"])
        self.assertEqual(direct.call_count, 3)      # 中转失败的两次也退回直传
        # 说明里写着图片、训练集和小文件不走中转：手动选了中转也一样
        small = self.tmp/"small.safetensors"
        small.write_bytes(bytes(MIB))
        for method in ("oss", "hf"):
            self.s.relay_method = method
            self.f.upload(self.src, "input")
            self.f.upload(small, "LoRA")
            self.f.upload(self.big(), "Checkpoint")
        self.assertEqual(relay.call_count, 2)

    def big(self):
        src = self.tmp/"big.safetensors"
        with src.open("wb") as stream:
            stream.truncate(11*MIB)
        return src

    def test_auto_without_relay_account_goes_direct(self):
        self.patch(self.f, "matched", return_value=[])
        direct = self.patch(self.f, "_direct")
        relay = self.patch(self.f, "_relay")
        src = self.tmp/"big.safetensors"
        with src.open("wb") as stream:
            stream.truncate(11*MIB)
        self.f.upload(src, "LoRA")
        relay.assert_not_called()
        direct.assert_called_once()

    def test_cleanup_failure_not_masked_by_fallback_or_cancel(self):
        direct = self.patch(self.f, "_direct")
        self.s.relay_method = "oss"
        self.patch(self.f, "_relay", side_effect=cr.CleanupError("OSS 清理失败"))
        with self.assertRaises(cr.CleanupError):
            self.f.upload(self.big(), "LoRA")
        direct.assert_not_called()
        self.s.execute = mock.Mock(side_effect=lambda *a: self.cancel_failure())
        self.s.bindings["xyz"] = dict(kind="comfy")
        req = dict(iid="xyz", paths=[str(self.src)], role="input")
        self.assertIn("清理失败", self.s.request("upload", req)["error"])

    def cancel_failure(self):
        self.s.cancel.set()
        raise cr.CleanupError("清理失败")

    def test_worker_sha_rejects_corrupt_payload(self):
        dest = self.tmp/"out"
        part = self.tmp/"out.part"
        response = mock.MagicMock()
        response.status = 200
        response.headers.get.return_value = "3"
        response.read.side_effect = [b"bad", b""]
        with mock.patch.object(worker.urllib.request, "urlopen") as get, mock.patch.object(worker,"emit") as emit:
            get.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                worker.receive(dict(dest=dest, part=part, url="https://example.test/x", route="OSS 中转",
                                    size=3, sha=hashlib.sha256(b"xyz").hexdigest()))
            self.assertIn("MB/s", emit.call_args.kwargs["progress"])
        self.assertFalse(dest.exists() or part.exists())

    def test_upload_dial_failure_does_not_claim_partial_progress(self):
        task = self.s.background_task("queue", "xyz")
        token = self.s._context.set(task)
        self.addCleanup(self.s._context.reset, token)
        self.f.call = mock.Mock(return_value={"missing":[0]})
        self.f.connect = mock.Mock(side_effect=ConnectionRefusedError())
        source = self.tmp/"one.pt"
        source.write_bytes(b"one")
        digest = hashlib.sha256(b"one").hexdigest()
        target = dict(dest="/app/one.pt", size=3, sha=digest)
        with self.assertRaisesRegex(ct.TransferBusy, "没有传输任何内容，可以直接重试") as caught:
            self.f._direct(source, target, [digest], 4096)
        self.assertEqual(self.f.connect.call_count, 3)
        self.assertFalse(task.upload_attempted)
        self.assertNotIn("断点已保留", str(caught.exception))

    def test_independent_connections_reconnect_only_bad_block_and_resume(self):
        path = self.tmp/"source.bin"
        block = 4096
        data = os.urandom(block*16)
        path.write_bytes(data)
        chunks = [hashlib.sha256(data[i:i+block]).hexdigest() for i in range(0,len(data),block)]
        target = dict(dest=(self.tmp/"target").as_posix(),size=len(data),sha=hashlib.sha256(data).hexdigest())
        f = self.f
        f.call = lambda op,**kw:worker.run(dict(op=op, **kw))
        clients, offsets = [], []
        failures = [1]

        class Writer:
            def __init__(self, part, mode):
                self.stream = open(part, mode)
            def __enter__(self): return self
            def __exit__(self,*args): self.stream.close()
            def set_pipelined(self, flag): pass
            def seek(self,pos): self.stream.seek(pos)
            def write(self,piece):
                pos = self.stream.tell()
                offsets.append(pos)
                if pos == block and failures[0]:
                    failures[0] -= 1
                    raise ConnectionAbortedError(10053, "fake disconnect")
                self.stream.write(piece)

        def connect():
            ssh = mock.MagicMock()
            ssh.open_sftp.return_value.__enter__.return_value.open.side_effect = Writer
            clients.append(ssh)
            return ssh
        f.connect = connect
        f._direct(path, target, chunks, block)
        self.assertLessEqual(len(clients), min(cf.LANES, 16) + 1)     # 只有断的那条重连一次
        self.assertTrue(all(c.close.call_count == 1 for c in clients))
        self.assertEqual(sorted(offsets), sorted(list(range(0, len(data), block))+[block]))
        self.assertEqual(Path(target["dest"]).read_bytes(), data)
        self.assertFalse(f.client.open_sftp.called)
        self.assertEqual(cf.Files(self.s, None,"","",connections=1000).connections, cf.LANES)
        Path(target["dest"]).unlink()
        failures[0] = 3
        f.connections = 1
        with mock.patch.object(cf.time, "sleep"), self.assertRaisesRegex(ct.TransferBusy, "未能确认上传结果"):
            f._direct(path, target, chunks, block)
        offsets.clear()
        f._direct(path, target, chunks, block)
        self.assertNotIn(0, offsets)
        self.assertEqual(Path(target["dest"]).read_bytes(), data)

    def test_lanes_that_cannot_connect_hand_their_blocks_to_the_others(self):
        path = self.tmp/"source.bin"
        block = 4096
        data = os.urandom(block*24)
        path.write_bytes(data)
        chunks = [hashlib.sha256(data[i:i+block]).hexdigest() for i in range(0, len(data), block)]
        target = dict(dest=(self.tmp/"target").as_posix(), size=len(data), sha=hashlib.sha256(data).hexdigest())
        f = self.f
        f.call = lambda op, **kw: worker.run(dict(op=op, **kw))
        f.connections = 12
        lock, state = threading.Lock(), dict(now=0, peak=0, dials=0)

        class Writer:
            def __init__(self, part, mode): self.stream = open(part, mode)
            def __enter__(self): return self
            def __exit__(self, *args): self.stream.close()
            def set_pipelined(self, flag): pass
            def seek(self, pos): self.stream.seek(pos)
            def write(self, piece): self.stream.write(piece)

        def connect():
            with lock:
                state["dials"] += 1
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
                first = state["dials"] == 1
            threading.Event().wait(.02)
            with lock:
                state["now"] -= 1
            if not first:
                raise ConnectionRefusedError()
            ssh = mock.MagicMock()
            ssh.open_sftp.return_value.__enter__.return_value.open.side_effect = Writer
            return ssh
        f.connect = connect
        with mock.patch.object(cf.time, "sleep"):
            f._direct(path, target, chunks, block)
        self.assertEqual(Path(target["dest"]).read_bytes(), data)
        self.assertLessEqual(state["peak"], cf.DIALS)

    def test_speed_ops_only_running_and_cleanup(self):
        self.info["status"] = "shutdown"
        connect = self.patch(ct, "connect")
        self.assertFalse(self.s.request("relay_test",dict(iid="xyz"))["ok"])
        connect.assert_not_called()
        self.info["status"] = "running"
        self.s.oss = {"key":"fake"}
        direct = self.patch(cf.Files, "_direct", return_value=dict(method="direct",label="多连接直传",up_mbps=.55))
        relay = self.patch(cf.Files, "_relay", return_value=dict(method="oss", label="OSS 中转",
                                                              up_mbps=3.0, down_mbps=30.0,total_mbps=2.5))
        calls = self.patch(cf.Files, "call")
        r = self.s.request("relay_test",dict(iid="xyz"))
        self.assertEqual(r,dict(ok=True,results=[direct.return_value,relay.return_value],best="oss",failed=[]))
        self.assertEqual(direct.call_args.args[1]["size"],16*MIB)
        self.assertEqual(direct.call_args.args[1]["sha"],relay.call_args.args[1]["sha"])
        self.assertFalse(direct.call_args.args[0].exists())
        self.assertEqual([c.args[0] for c in calls.call_args_list],["speed_start","speed_clean"])
        self.assertEqual(calls.call_args_list[0].kwargs,calls.call_args_list[1].kwargs)
        relay.side_effect = TimeoutError(SECRET)
        r = self.s.request("relay_test",dict(iid="xyz"))
        self.assertEqual(r["failed"], ["oss"])
        self.assertEqual(r["best"],"direct")
        self.assertNotIn(SECRET,repr(r))
        relay.side_effect = cr.CleanupError("清理失败")
        self.assertFalse(self.s.request("relay_test",dict(iid="xyz"))["ok"])
        self.assertEqual(calls.call_args.args[0],"speed_clean")

    def test_worker_removes_only_speed_files(self):
        key = "a"*32
        folder = self.tmp/("wwy-speed-"+key)
        with mock.patch.object(worker, "SPEED_ROOT", self.tmp):
            worker.run(dict(op="speed_start", key=key))
            for name in ("direct","hf","oss",".wwy-"+"d"*64+".part",
                         "oss."+"b"*32+".part"):
                (folder/name).touch()
            worker.run(dict(op="speed_clean", key=key))
            self.assertFalse(folder.exists())
            with self.assertRaises(ValueError):
                worker.run(dict(op="speed_clean", key="../outside"))

    def test_speed_cleanup_reconnects_after_control_channel_loss(self):
        self.patch(self.f, "_direct", side_effect=TimeoutError)
        self.patch(self.f, "_relay", side_effect=TimeoutError)
        self.f.call.side_effect = [{}, ConnectionAbortedError()]
        self.f.connect = mock.Mock()
        with mock.patch.object(cf, "remote") as remote:
            with self.assertRaisesRegex(ct.CloudError, "测速失败"):
                self.f.relay_test()
        self.assertEqual(remote.call_args.args[2], "speed_clean")
        self.f.connect.return_value.close.assert_called_once()
