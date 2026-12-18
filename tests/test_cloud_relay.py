"""Offline transfer regression tests. No accounts, external traffic or GPU."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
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
        cloud_relay._verified.clear()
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
        self.s.modelscope = SECRET
        self.s.modelscope_user = "demo"
        self.src = self.tmp/"training.zip"
        with self.src.open("wb") as stream:
            stream.truncate(6*MIB)
        self.f = cf.Files(self.s, mock.Mock(), self.tmp.as_posix(), "comfy")
        self.f.call = mock.Mock(return_value={"skip":False})
        self.sdk = mock.Mock()
        self.sdk.whoami.return_value.username = "demo"
        self.sdk.get_repo.return_value = mock.Mock(private=True, gated=False)
        self.sdk.repo_exists.return_value = False
        self.client = self.patch(cr, "_client", return_value=self.sdk)
        self.patch(cr.time, "sleep")
        self.get = self.patch(cr.requests, "get")
        self.ticket = "https://cdn-lfs-cn-1.modelscope.cn/sample?signature=short-lived"
        self.redirect = self.get.return_value.__enter__.return_value
        self.redirect.is_redirect = True
        self.redirect.headers = {"Location":self.ticket}

    def patch(self, obj, name, **kw):
        p = mock.patch.object(obj, name, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def test_settings_restore_logout_and_disconnect(self):
        self.s.remember = True
        self.s.modelscope = self.s.modelscope_user = ""
        r = self.s.request("modelscope", {"token":SECRET})
        self.assertEqual(r, dict(ok=True, modelscope=True, modelscope_user="demo"))
        self.assertFalse(self.s.request("relay_method", {"method":"bogus"})["ok"])
        for method in cr.METHODS:
            self.assertEqual(self.s.request("relay_method", {"method":method}), dict(ok=True, relay_method=method))
        self.assertNotIn(SECRET.encode(), self.s.file.read_bytes())
        self.assertEqual(json.loads(ct.protect(self.s.file.read_bytes(), True))["modelscope"], SECRET)
        api = self.s.api
        with mock.patch.object(ct, "XGC", return_value=api):
            login = self.s.request("login", {"restore":True})
        for result in [login, self.s.request("refresh", {})]:
            self.assertTrue(result["modelscope"])
            self.assertEqual(result["modelscope_user"], "demo")
            self.assertEqual(result["relay_method"], method)
            self.assertNotIn(SECRET, repr(result))
        self.assertEqual(self.s.request("modelscope", {"token":""}),
                         dict(ok=True, modelscope=False, modelscope_user=""))
        self.assertFalse(json.loads(ct.protect(self.s.file.read_bytes(), True))["modelscope"])
        self.s.request("logout", {})
        self.assertEqual(self.s.relay_method, "auto")

    def test_bad_token_and_save_failure_do_not_replace_account(self):
        self.sdk.whoami.side_effect = ValueError(SECRET)
        result = self.s.request("modelscope", {"token":"new"})
        self.assertEqual(result, dict(ok=False, error="令牌无效或没有创建私有仓库权限"))
        self.assertNotIn(SECRET, str(self.logs))
        with mock.patch.object(self.s, "save", side_effect=OSError(SECRET)):
            self.assertFalse(self.s.request("modelscope", {"token":""})["ok"])
        self.assertEqual(self.s.modelscope, SECRET)

    def test_skip_before_catalog_or_relay(self):
        self.f.call.return_value = dict(skip=True)
        matched = self.patch(self.f, "matched")
        self.f.upload(self.src, "input")
        matched.assert_not_called()
        self.client.assert_not_called()
        self.assertEqual(self.f.call.call_count, 1)

    def test_catalog_prefers_modelscope_then_mirror_then_relay_then_direct(self):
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
                                  "目录直下 · huggingface.co", "魔搭中转", "direct"])
        self.sdk.delete_files.assert_called_once()   # 云端没收下：中转文件也要删
        self.sdk.delete_repo.assert_not_called()

    def test_catalog_success_never_creates_repository(self):
        src = self.tmp / "x.safetensors"
        self.src.rename(src)
        self.patch(self.f, "matched", return_value=[("魔搭", "https://modelscope.cn/model", False)])
        self.f.upload(src, "LoRA")
        self.client.assert_not_called()
        self.assertEqual(self.f.call.call_args.kwargs["route"], "目录直下 · 魔搭")

    def test_forced_and_threshold(self):
        self.s.oss = {"key":"fake"}
        self.s.hf = "dummy"
        self.patch(self.f, "matched", side_effect=AssertionError)
        direct = self.patch(self.f, "_direct")
        relay = self.patch(self.f, "_relay", side_effect=TimeoutError)
        for method in ("direct", "oss", "hf", "modelscope"):
            self.s.relay_method = method
            self.f.upload(self.src, "input")
        self.assertEqual([c.args[2] for c in relay.call_args_list], ["oss","hf","modelscope"])
        self.assertEqual(direct.call_count, 4)
        with self.src.open("wb") as stream:
            stream.truncate(cf.RELAY_FLOOR)
        self.f.upload(self.src, "input")
        self.assertEqual(relay.call_count, 3)
        self.assertEqual(direct.call_count, 5)

    def test_private_zip_verified_and_ticket_only(self):
        self.f.upload(self.src, "input")
        repo = "demo/wwy-transfer"   # 固定私有中转仓库，不存在才建
        self.sdk.create_repo.assert_called_once_with(repo, "model", visibility="private")
        self.sdk.upload_file.assert_called_once()
        name = self.sdk.upload_file.call_args.args[3]
        self.assertRegex(name, r"^tmp/[a-f0-9]{32}\.bin$")
        self.assertIn("FilePath=" + name, self.get.call_args.args[0])
        # 只删这次的临时文件（写权限就够），不删仓库（要额外的删除权限）
        self.sdk.delete_files.assert_called_once_with(repo, "model", [name], commit_message="wwy: cleanup")
        self.sdk.delete_repo.assert_not_called()
        self.sdk.repo_exists.return_value = True
        self.f.upload(self.src, "input")
        self.sdk.create_repo.assert_called_once()
        args = self.f.call.call_args.kwargs
        self.assertEqual(args["url"], self.ticket)
        self.assertEqual(args["sha"], hashlib.sha256(self.src.read_bytes()).hexdigest())
        self.assertEqual(self.get.call_args.kwargs["headers"]["Authorization"], "Bearer "+SECRET)
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])
        self.assertNotIn(SECRET, str(self.f.call.call_args_list) + str(self.logs))
        self.assertTrue(any("MB/s" in line for line in self.logs))
        ssh = mock.MagicMock()
        ch = ssh.get_transport.return_value.open_session.return_value
        ch.makefile.return_value.readline.return_value = b'{"result":{}}'
        ct.remote(ssh, self.logs.append, "receive", **args)
        self.assertNotIn(SECRET, repr(ch.mock_calls))
        self.assertNotIn(self.ticket, repr(ch.exec_command.call_args))
        self.assertIn(self.ticket, repr(ch.sendall.call_args))

    def test_cleanup_failure_not_masked_by_fallback_or_cancel(self):
        self.sdk.delete_files.side_effect = RuntimeError(SECRET)
        direct = self.patch(self.f, "_direct")
        # 已经传到云端、只是临时文件删不掉：报 CleanupError（队列记为完成带提示），不再走直传重传
        with self.assertRaisesRegex(cr.CleanupError, "已传到云端.*demo/wwy-transfer") as ctx:
            self.f.upload(self.src, "input")
        self.assertNotIn(SECRET, str(ctx.exception)+repr(self.logs))
        self.assertEqual(self.sdk.delete_files.call_count, 3)   # 重试 3 次
        direct.assert_not_called()
        # 上传本身失败：不是清理问题，照常退回直传
        self.sdk.upload_file.side_effect = RuntimeError(SECRET)
        self.f.upload(self.src, "input")
        direct.assert_called_once()
        self.s.cancel.set()
        self.s.execute = mock.Mock(side_effect=lambda *a: self.cancel_failure())
        self.s.bindings["xyz"] = dict(kind="comfy")
        req = dict(iid="xyz", paths=[str(self.src)], role="input")
        self.assertIn("清理失败", self.s.request("upload", req)["error"])

    def cancel_failure(self):
        self.s.cancel.set()
        raise cr.CleanupError("清理失败")

    def test_private_check_upload_error_and_unsafe_ticket(self):
        direct = self.patch(self.f, "_direct")
        self.sdk.get_repo.return_value.private = False
        self.f.upload(self.src, "input")
        self.sdk.upload_file.assert_not_called()
        self.sdk.get_repo.return_value.private = True
        self.sdk.upload_file.side_effect = RuntimeError(SECRET)
        self.f.upload(self.src, "input")
        self.sdk.upload_file.side_effect = None
        for bad in [self.ticket + SECRET, "http://x.modelscope.cn/test", "https://untrusted.test/test"]:
            self.redirect.headers["Location"] = bad
            self.f.upload(self.src, "input")
        self.assertEqual(direct.call_count, 5)
        self.assertEqual(self.sdk.delete_files.call_count, 3)   # 只有传上去了的三次要删中转文件
        self.sdk.delete_repo.assert_not_called()
        self.assertNotIn(SECRET, repr(self.logs) + repr(self.f.call.call_args_list))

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
                worker.receive(dict(dest=dest, part=part, url=self.ticket, route="魔搭中转",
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
        self.assertEqual(len(clients), 13)
        self.assertTrue(all(c.close.call_count == 1 for c in clients))
        self.assertEqual(sorted(offsets), sorted(list(range(0, len(data), block))+[block]))
        self.assertEqual(Path(target["dest"]).read_bytes(), data)
        self.assertFalse(f.client.open_sftp.called)
        self.assertEqual(cf.Files(self.s, None,"","",connections=100).connections,16)
        Path(target["dest"]).unlink()
        failures[0] = 3
        f.connections = 1
        with mock.patch.object(cf.time, "sleep"), self.assertRaisesRegex(ct.TransferBusy, "未能确认上传结果"):
            f._direct(path, target, chunks, block)
        offsets.clear()
        f._direct(path, target, chunks, block)
        self.assertNotIn(0, offsets)
        self.assertEqual(Path(target["dest"]).read_bytes(), data)

    def test_speed_ops_only_running_and_cleanup(self):
        self.info["status"] = "shutdown"
        connect = self.patch(ct, "connect")
        self.assertFalse(self.s.request("relay_test",dict(iid="xyz"))["ok"])
        connect.assert_not_called()
        self.info["status"] = "running"
        direct = self.patch(cf.Files, "_direct", return_value=dict(method="direct",label="多连接直传",up_mbps=.55))
        relay = self.patch(cf.Files, "_relay", return_value=dict(method="modelscope", label="魔搭中转",
                                                              up_mbps=3.0, down_mbps=30.0,total_mbps=2.5))
        calls = self.patch(cf.Files, "call")
        r = self.s.request("relay_test",dict(iid="xyz"))
        self.assertEqual(r,dict(ok=True,results=[direct.return_value,relay.return_value],best="modelscope",failed=[]))
        self.assertEqual(direct.call_args.args[1]["size"],16*MIB)
        self.assertEqual(direct.call_args.args[1]["sha"],relay.call_args.args[1]["sha"])
        self.assertFalse(direct.call_args.args[0].exists())
        self.assertEqual([c.args[0] for c in calls.call_args_list],["speed_start","speed_clean"])
        self.assertEqual(calls.call_args_list[0].kwargs,calls.call_args_list[1].kwargs)
        relay.side_effect = TimeoutError(SECRET)
        r = self.s.request("relay_test",dict(iid="xyz"))
        self.assertEqual(r["failed"], ["modelscope"])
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
            for name in ("direct","modelscope","hf","oss",".wwy-"+"d"*64+".part",
                         "modelscope."+"b"*32+".part"):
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

    def test_upload_meter(self):
        m = cr._Meter(io.BytesIO(b"abcdefgh"), self.logs.append, 8)
        self.assertEqual(len(m), 8)
        self.assertEqual(m.read(4), b"abcd")
        self.assertEqual(m.read(4), b"efgh")
        self.assertIn("100%", self.logs[-1])
        self.assertIn("MB/s", self.logs[-1])

