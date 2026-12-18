"""Offline SSH request counters, including the bytes sent by the pre-cache launcher."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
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
import cloud_transport as ct

OPS = ("plugins", "model_index", "list", "log", "config_get", "perf")


class Channel:
    def __init__(self, server):
        self.server = server
        self.data = {}

    def __enter__(self):
        return self

    def __exit__(self,*args):
        self.close()

    def close(self):
        pass

    def exec_command(self, command):
        self.command = command
        if "def performance():" in command:
            self.server.uploads += 1

    def settimeout(self,t):
        pass

    def sendall(self,data):
        self.data = json.loads(data)

    def shutdown_write(self):
        pass

    def makefile(self,*args):
        return self

    def readline(self,limit):
        op = self.data.get("op", "perf")
        if not self.data:
            return b'{"gpu":true}'
        if "def performance():" not in self.command and not self.server.valid:
            return b'{"worker_missing":true}'
        self.server.calls.append(op)
        if self.server.eof:
            self.server.eof -= 1
            return b""
        result = dict(root="/opt/app",port=8188,paths={},active=True,plugins=[],files=[],gpu=True,log="test")
        return json.dumps(dict(result=result)).encode()


class Server:
    def __init__(self):
        self.valid = False
        self.uploads = self.eof = 0
        self.clients = []
        self.calls = []
        self.readonly = False

    def connect(self,*args):
        client = mock.MagicMock()
        self.clients.append(client)
        tr = client.get_transport.return_value
        tr.open_session.side_effect = lambda **kw:Channel(self)
        tr.is_active.return_value = True
        client.close.side_effect = lambda: setattr(tr.is_active,"return_value",False)
        sftp = client.open_sftp.return_value.__enter__.return_value
        def write(data):
            if self.readonly:
                raise PermissionError()
            self.data = data
            self.uploads += 1
            self.valid = True
        sftp.open.return_value.__enter__.return_value.write.side_effect=write
        return client


class Speed(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.server=Server()
        self.stack.enter_context(mock.patch.object(ct,"connect",side_effect=self.server.connect))
        self.s=cloud.Session(mock.Mock(cfg={}),self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.addCleanup(self.s.reset)
        self.s.sync.initial_delay=120
        self.s.api=mock.Mock()
        self.info=dict(id="abc",status="running",name="ComfyUI",image_id="img",password="secret")
        self.s.api.instance.side_effect=lambda iid: dict(self.info)
        self.s.api.call.side_effect=lambda op,*a:{"list":[self.info] if op=="instances" else []}
        self.s.bindings["abc"]=dict(kind="comfy",root="/opt/app",port=8188)
        self.s.inventory()
        self.logs=[]

    def call(self,op,**kw):
        r=self.s.request(op,dict(iid="abc",group="output",**kw),observer=self.logs.append)
        self.assertTrue(r["ok"], (op,r))
        return r

    def counts(self):
        return len(self.server.clients), self.s.api.instance.call_count, self.server.uploads

    def measure(self):
        result={}
        for op in OPS:
            before=self.counts()
            self.call(op)
            result[op]=tuple(x-y for x,y in zip(self.counts(),before))
        return result

    def test_hot_path(self):
        self.measure()
        self.assertEqual(self.counts(),(1,1,1))
        self.logs.clear()
        self.server.calls.clear()
        self.assertEqual(self.measure(),dict.fromkeys(OPS,(0,0,0)))
        self.assertNotIn("discover",self.server.calls)
        self.assertFalse(any("正在连接仙宫云" in msg for msg in self.logs))


    def test_tunnel_refresh_perf_and_real_time_release(self):
        client=self.server.connect()
        self.s.tunnels["abc"]=mock.Mock(client=client,port=8188)
        self.call("refresh")
        self.measure()
        self.assertEqual(self.counts(),(1,0,1))
        self.call("perf_stop")
        client.close.assert_not_called()
        tunnel=self.s.tunnels["abc"]
        self.call("release")
        self.assertEqual(self.s.api.instance.call_count,1)
        tunnel.close.assert_called_once()
        self.assertIsNone(self.s.links.client("abc"))

    def test_worker_name_integrity_and_missing_file(self):
        self.call("log")
        digest=hashlib.sha256(self.server.data).hexdigest()
        sftp=self.server.clients[0].open_sftp.return_value.__enter__.return_value
        self.assertEqual(sftp.posix_rename.call_args.args[1],"/root/.wwy/worker-"+digest[:12]+".py")
        self.server.valid=False
        self.call("log")
        self.call("log")
        self.assertEqual(self.counts(),(1,1,2))
        sftp.stat.assert_not_called()
        self.assertEqual(self.server.calls,["log"]*3)

    def test_unwritable_image_falls_back_to_inline(self):
        self.server.readonly=True
        self.call("log")
        self.call("log")
        self.assertEqual(self.counts(),(1,1,2))
        self.server.clients[0].open_sftp.assert_called_once()

    def test_eof_reconnect_once_then_reuse(self):
        self.call("plugins")
        self.server.eof=1
        self.call("plugins")
        self.call("log")
        self.assertEqual(self.counts(),(2,2,1))
        self.assertEqual(self.server.calls.count("discover"),2)
        self.server.clients[0].close.assert_called_once()
        self.server.clients[1].close.assert_not_called()

    def test_open_session_failure_only_one_retry(self):
        self.call("log")
        tr=self.server.clients[0].get_transport.return_value
        tr.open_session.side_effect=RuntimeError("broken")
        self.call("log")
        self.assertEqual(self.counts(),(2,2,1))
        self.server.eof=2
        r=self.s.request("log",dict(iid="abc"))
        self.assertIn("重连失败",r["error"])
        self.assertEqual(self.counts(),(3,3,1))

    def test_eof_after_write_not_replayed(self):
        self.call("plugins")
        self.server.eof=1
        r=self.s.request("plugin_move",dict(iid="abc",name="demo",action="remove"))
        self.assertFalse(r["ok"])
        self.assertIn("未重复提交",r["error"])
        self.assertEqual(self.server.calls.count("plugin_move"),1)

    def test_eof_after_shutdown(self):
        self.call("log")
        self.info["status"]="shutdown"
        self.server.eof=1
        self.assertIn("实例未运行",self.s.request("log",dict(iid="abc"))["error"])
        self.assertEqual(self.counts(),(1,2,1))
        self.assertFalse(self.s.links.clients)

    def test_ttl_and_shutdown_cleanup(self):
        self.call("log")
        stamp,info=self.s.links.running["abc"]
        self.s.links.running["abc"]=stamp-61,info
        self.call("log")
        self.assertEqual(self.counts(),(1,2,1))
        self.info["status"]="shutdown"
        self.call("refresh")
        self.server.clients[0].close.assert_called_once()
        self.assertNotIn("abc",self.s.links.running)

    def test_cache_invalidation(self):
        self.call("plugins")
        self.call("list")
        self.assertEqual(self.server.calls.count("discover"),1)
        self.call("save_options",kind="comfy",root="/opt/app")
        self.call("plugins")
        self.call("plugin_move",name="demo",action="remove")
        self.call("plugins")
        self.assertEqual(self.server.calls.count("discover"),3)
        self.s.bindings["abc"]["root"]="/opt/new"
        self.call("plugins")
        self.assertEqual(self.server.calls.count("discover"),4)

    def test_open_always_checks_state(self):
        self.call("log")
        self.info["status"]="shutdown"
        r=self.s.request("open",dict(iid="abc"))
        self.assertFalse(r["ok"])
        self.assertEqual(self.s.api.instance.call_count,2)
        self.server.clients[0].close.assert_called_once()

    def test_logout_drops_cache(self):
        self.call("plugins")
        self.call("logout")
        self.server.clients[0].close.assert_called_once()
        for cache in ("running","clients","workers","discovery"):
            self.assertFalse(getattr(self.s.links,cache))

    def test_shared_channel_cancel_does_not_stop_perf(self):
        self.call("plugins")
        tr=self.server.clients[0].get_transport.return_value
        entered=threading.Event()
        canceled=threading.Event()
        class WaitChannel(Channel):
            def readline(inner,limit):
                if inner.data["op"]=="log":
                    entered.set()
                    canceled.wait(4)
                    return b""
                return super().readline(limit)
            def close(inner):
                if inner.data.get("op")=="log":
                    canceled.set()
        tr.open_session.side_effect=lambda **kw:WaitChannel(self.server)
        with ThreadPoolExecutor(1) as pool:
            job=pool.submit(self.s.request,"log",dict(iid="abc"))
            self.assertTrue(entered.wait(2))
            self.call("perf")
            self.call("cancel")
            self.assertTrue(canceled.is_set())
            self.assertFalse(job.result(2)["ok"])
        self.call("plugins")
        self.server.clients[0].close.assert_not_called()
        self.assertEqual(self.counts(),(1,1,1))


    def test_parallel_cold_open_uses_one_connection_and_separate_channels(self):
        barrier = threading.Barrier(2)
        original = Channel.readline
        def simultaneous(ch, limit):
            barrier.wait(3)
            return original(ch,limit)
        with mock.patch.object(Channel,"readline",simultaneous), ThreadPoolExecutor(2) as pool:
            jobs=[pool.submit(self.call,op) for op in ("log","perf")]
            for job in jobs:
                job.result(5)
        self.assertEqual(len(self.server.clients),1)
        self.assertEqual(self.server.uploads,1)
        self.assertCountEqual(self.server.calls,["log","perf"])

    def test_new_script_and_plugin_invalidate_cached_directories(self):
        self.call("plugins")
        with mock.patch.object(cloud.cf.Files,"addon",return_value=dict(message="ok")):
            for addon in ("script","plugin"):
                task=self.s.background_task("queue","abc")
                self.s.run_background(task,"install_addon",dict(iid="abc",addon=addon,path="fake"))
                self.call("plugins")
        self.assertEqual(self.server.calls.count("discover"),3)

    def test_disconnected_cached_client_rechecks_state_and_keeps_worker(self):
        self.call("plugins")
        self.server.clients[0].get_transport.return_value.is_active.return_value=False
        self.call("log")
        self.assertEqual(self.counts(),(2,2,1))
        self.server.clients[0].close.assert_called_once()

    def test_repair_race_and_source_change(self):
        worker=ct.Worker()
        client=self.server.connect()
        rev=worker.install(client,b"first","a","/tmp/unused")
        with ThreadPoolExecutor(2) as pool:
            jobs=[pool.submit(worker.install,client,b"first","a","/tmp/unused",rev) for _ in range(2)]
            for job in jobs:
                job.result(2)
        self.assertEqual(self.server.uploads,2)
        worker.install(client,b"new","b","/tmp/unused")
        self.assertEqual(self.server.uploads,3)


    def test_unsent_mutation_reconnects_without_replaying_worker(self):
        self.call("plugins")
        self.server.clients[0].get_transport.return_value.open_session.side_effect=EOFError()
        self.call("plugin_move",name="demo",action="remove")
        self.assertEqual(self.server.calls.count("plugin_move"),1)
        self.assertEqual(self.counts(),(2,2,1))

    def test_open_repairs_stale_discovery_without_power_actions(self):
        self.call("log")
        self.server.eof=1
        with mock.patch.object(ct,"Forward",side_effect=lambda c,p: mock.Mock(client=c,port=p)):
            self.call("open")
        self.assertEqual(self.server.calls.count("discover"),2)
        self.assertEqual(len(self.server.clients),2)
        self.assertEqual(self.server.uploads,1)
        self.assertFalse(any("boot" in c.args[0] or "deploy" in c.args[0] for c in self.s.api.call.call_args_list))
