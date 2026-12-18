"""Deterministic concurrency tests. No real cloud, browser, or SSH connections."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_detectors, cloud_mirror, cloud_relay
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
from launcher_api import cloud
import cloud_transport as ct
import cloud_files as cf

A, B = "machine-1first", "machine-2test"


class Concurrency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.owner = mock.Mock(cfg={})
        self.s = cloud.Session(self.owner, tmp.name)
        self.addCleanup(self.s.sync.stop)
        self.api = self.s.api = mock.Mock(token="offline")
        self.rows = {i:dict(id=i, name="ComfyUI", status="running", image_id="test-image") for i in (A,B)}
        self.api.instance.side_effect = self.rows.__getitem__
        self.api.call.side_effect = lambda op, body=None: {"list":list(self.rows.values()) if op=="instances" else []}
        self.s.inventory()
        self.clients = {i:mock.MagicMock(iid=i) for i in (A, B)}
        self.entered = {i:threading.Event() for i in (A, B)}
        self.resume = {i:threading.Event() for i in (A, B)}
        self.patch(ct,"connect",side_effect=lambda info,*_:self.clients[info["id"]])
        self.patch(ct,"Forward",side_effect=lambda client,port:mock.Mock(client=client, url="local-"+client.iid,port=port))
        self.patch(ct,"remote",return_value={"ready":True})
        self.patch(self.s,"inspect",side_effect=self.inspect)
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.addCleanup(self.pool.shutdown)
        for event in self.resume.values():
            self.addCleanup(event.set)

    def patch(self, obj, name, **kwargs):
        p = mock.patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def inspect(self, client, profile, stats=False):
        iid = client.iid
        self.s.report("SSH connected")
        self.entered[iid].set()
        if not self.resume[iid].wait(8):
            raise AssertionError("blocked")
        self.s.check()
        return dict(port=8188,root="/opt/ComfyUI",active=True,paths={})

    def call(self, op, iid="", **kw):
        if iid:
            kw["iid"]=iid
        return self.s.request(op, kw)

    def start(self, iid, op="open"):
        job = self.pool.submit(self.call, op, iid, kind="comfy")
        self.assertTrue(self.entered[iid].wait(2), op)
        return job

    def test_two_real_open_flows_and_foreground(self):
        first = self.start(A)
        second = self.start(B)
        r = self.call("status")
        self.assertEqual(r["current"], A)
        self.assertTrue(r["busy"])
        self.assertEqual(set(r["tasks"]),{A,B})
        for iid, task in r["tasks"].items():
            self.assertEqual(set(task), {"op","status","live_state","started"})
            self.assertEqual(task["op"], "open")
            self.assertLess(abs(task["started"]-time.time()), 6)
            self.assertEqual(task["status"], f"[{iid[-5:]}] SSH connected")
        self.assertEqual(r["status"], r["tasks"][B]["status"])
        self.assertEqual(r["live_state"], "running")
        self.resume[B].set()
        self.assertTrue(second.result(2)["ok"])
        self.owner.open_url.assert_not_called()
        self.assertEqual(set(self.call("status")["tasks"]), {A})
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])
        self.assertEqual(set(self.s.tunnels), {A,B})
        self.assertEqual(self.s.current,A)
        self.owner.open_url.assert_called_once_with("local-"+A)
        self.assertEqual(self.call("status"),dict(ok=True,current=A,busy=False,status="",live_state="",tasks={}))
        self.assertTrue(self.call("release", B)["ok"])
        self.assertEqual(set(self.s.tunnels),{A})
        self.clients[A].close.assert_not_called()

    def test_selected_instance_is_remembered_and_opens_by_itself(self):
        self.s.remember = True
        self.s.current = A
        self.assertEqual(self.call("select_instance", B), dict(ok=True, current=B))
        self.assertFalse(self.call("select_instance", "gone")["ok"])
        self.assertEqual(self.s.current, B)
        job = self.start(B)
        self.resume[B].set()
        result = job.result(2)
        self.assertTrue(result["ok"], result)
        self.assertNotIn("后台实例", result["message"])
        self.owner.open_url.assert_called_once_with("local-"+B)
        # The next start of the launcher comes back to the same instance.
        again = cloud.Session(self.owner, self.s.home)
        self.addCleanup(again.sync.stop)
        with mock.patch.object(ct, "XGC", return_value=self.api):
            self.assertEqual(again.login(dict(restore=True))["current"], B)

    def test_same_instance_busy_but_reads_and_other_instance_are_free(self):
        first = self.start(A)
        for op in ("open","release","send","snapshot","detect_kind",
                   "save_options","config_update","background_sync"):
            self.assertEqual(self.call(op,A),dict(ok=False,error="这台实例正在处理上一个操作",busy_iid=A))
        for op in ("status","refresh","images","config_get","tuning","log","perf"):
            result = self.pool.submit(self.call, op, A).result(2)
            self.assertTrue(result["ok"],(op,result))
        for op in ("login","logout"):
            self.assertIn("任务",self.call(op)["error"])
        self.assertIs(self.s.api,self.api)
        self.assertTrue(self.call("save_options",B,kind="comfy")["ok"])
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])
        self.assertEqual(self.s.current,B)
        self.owner.open_url.assert_not_called()
        self.assertTrue(self.call("logout")["ok"])

    def test_sends_are_fifo_even_on_error_and_do_not_block_other_instances(self):
        order = []
        def execute(op, req):
            number = req["number"]
            order.append(number)
            if number == 1:
                self.entered[A].set()
                self.resume[A].wait(5)
                raise cloud.CloudError("first failed")
            return dict(sent=number)
        self.patch(self.s, "execute", side_effect=execute)
        first = self.pool.submit(self.call, "send", A, number=1)
        self.assertTrue(self.entered[A].wait(2))
        waiting = threading.Event()
        wait_for = self.s._sends.cv.wait_for
        def wait(*args):
            waiting.set()
            return wait_for(*args)
        self.patch(self.s._sends.cv, "wait_for", side_effect=wait)
        jobs = []
        for n in (2, 3):
            waiting.clear()
            jobs.append(self.pool.submit(self.call, "send", A, number=n))
            self.assertTrue(waiting.wait(2))
        self.assertEqual(self.call("open", A)["busy_iid"], A)
        self.assertEqual(self.pool.submit(self.call, "send", B, number=4).result(2)["sent"], 4)
        self.assertEqual(order, [1, 4])
        self.resume[A].set()
        self.assertEqual(first.result(2)["error"], "first failed")
        self.assertEqual([j.result(2)["sent"] for j in jobs], [2, 3])
        self.assertEqual(order, [1, 4, 2, 3])
        self.assertFalse(self.s._sends.pending)

    def test_send_wait_timeout_does_not_send_later(self):
        self.assertEqual(self.s._sends.TIMEOUT, 20)
        self.patch(self.s._sends, "TIMEOUT", new=.05)
        def execute(*args):
            self.entered[A].set()
            self.resume[A].wait(5)
            return {}
        calls = self.patch(self.s, "execute", side_effect=execute)
        first = self.pool.submit(self.call, "send", A)
        self.assertTrue(self.entered[A].wait(2))
        result = self.pool.submit(self.call, "send", A).result(2)
        self.assertIn("超时", result["error"])
        self.assertFalse(self.s._sends.pending)
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])
        calls.assert_called_once()
        self.assertTrue(self.call("send", A)["ok"])

    def test_log_timeout_keeps_startup_connection(self):
        first = self.start(A)
        with mock.patch.object(ct, "remote", side_effect=TimeoutError()):
            self.assertFalse(self.call("log", A)["ok"])
            self.assertFalse(self.call("perf", A)["ok"])
        self.clients[A].close.assert_not_called()
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])

    def test_cancel_one_and_default_current(self):
        first = self.start(A)
        second = self.start(B)
        self.clients[B].get_transport.return_value.is_active.return_value = False
        self.call("cancel", B)
        self.assertTrue(self.clients[B].close.called)
        self.clients[A].close.assert_not_called()
        self.resume[B].set()
        self.assertIn("停止等待",second.result(2)["error"])
        self.assertEqual(set(self.call("status")["tasks"]),{A})
        self.call("cancel")
        self.clients[A].close.assert_not_called()
        self.resume[A].set()
        self.assertIn("停止等待",first.result(2)["error"])
        self.assertFalse(self.s.tunnels)
        self.assertTrue(self.call("open",B)["ok"])

    def test_concurrent_deploy_reserves_result_id(self):
        self.patch(self.s,"submit_deploy",return_value=B)
        first = self.start(A)
        req=dict(kind="comfy",image="test-image",gpu="NVIDIA GeForce RTX 4090")
        deploy = self.pool.submit(self.s.request,"deploy",req)
        self.assertTrue(self.entered[B].wait(2))
        self.assertEqual(set(self.call("status")["tasks"]),{A,B})
        self.assertEqual(self.s.request("deploy",req)["busy_iid"],"deploy")
        self.assertEqual(self.call("release",B)["busy_iid"],B)
        self.assertTrue(self.call("perf", B)["ok"])
        self.assertTrue(self.call("log", B)["ok"])
        self.s.submit_deploy.assert_called_once()
        self.call("cancel",B)
        self.resume[B].set()
        self.assertFalse(deploy.result(2)["ok"])
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])

    def test_second_deploy_while_first_installing(self):
        submit = self.patch(self.s, "submit_deploy", side_effect=[A, B])
        req = dict(kind="comfy", image="test-image", gpu="NVIDIA GeForce RTX 4090")
        first = self.pool.submit(self.s.request, "deploy", req)
        self.assertTrue(self.entered[A].wait(2))
        second = self.pool.submit(self.s.request, "deploy", dict(req, request_id="intent-two"))
        self.assertTrue(self.entered[B].wait(2))
        self.assertEqual(set(self.call("status")["tasks"]), {A, B})
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])
        self.assertEqual(set(self.call("status")["tasks"]), {B})
        self.resume[B].set()
        self.assertTrue(second.result(2)["ok"])
        self.assertEqual(submit.call_count, 2)

    def test_background_sync_is_per_iid(self):
        sync = self.patch(cf.Files,"sync_outputs",return_value=dict(copied=1))
        first = self.start(A,"background_sync")
        second = self.start(B,"background_sync")
        self.call("sync_stop",A)
        self.resume[A].set()
        self.resume[B].set()
        self.assertFalse(first.result(2)["ok"])
        self.assertEqual(second.result(2)["copied"],1)
        self.assertEqual(sync.call_args.args[0].name,B)
        self.owner.outputs_scan.assert_called_once()

    def test_per_instance_monitors(self):
        ct.remote.side_effect=lambda client,report,op,**kw: dict(id=client.iid) if op=="perf" else {}
        for iid in (A,B,A):
            self.assertEqual(self.call("perf",iid)["sample"]["id"],iid)
        self.assertEqual(ct.connect.call_count,2)
        self.call("perf_stop",A)
        self.assertEqual(set(self.s._monitors), {B})
        self.clients[A].close.assert_not_called()
        self.clients[B].close.assert_not_called()
        self.assertTrue(self.call("perf",B)["ok"])
        self.assertEqual(ct.connect.call_count,2)

    def test_readiness_network_does_not_hold_session_lock(self):
        self.s.tunnels[B]=mock.MagicMock()
        def probe(*args):
            self.entered[B].set()
            return self.resume[B].wait(8)
        self.patch(self.s,"ready",side_effect=probe)
        refresh = self.pool.submit(self.call,"refresh")
        self.assertTrue(self.entered[B].wait(2))
        first = self.start(A)
        self.assertTrue(self.pool.submit(self.call,"status").result(2)["busy"])
        self.resume[B].set()
        self.assertTrue(refresh.result(2)["ok"])
        self.resume[A].set()
        self.assertTrue(first.result(2)["ok"])

    def test_parallel_pins_and_atomic_save(self):
        self.s.remember = True
        rendezvous = threading.Barrier(2,timeout=3)
        def connect(info,pins,save):
            pins[info["id"]] = "key-"+info["id"]
            rendezvous.wait()
            return self.clients[info["id"]]
        ct.connect.side_effect = connect
        for event in self.resume.values():
            event.set()
        jobs=[self.pool.submit(self.call,"open",iid,kind="comfy") for iid in (A,B)]
        for job in jobs:
            self.assertTrue(job.result(5)["ok"])
        saved=json.loads(ct.protect(self.s.file.read_bytes(), True))
        self.assertEqual(set(saved["bindings"]),{A,B})
        self.assertEqual(saved["pins"],{i:"key-"+i for i in (A,B)})
        self.assertFalse(self.s.file.with_suffix(".tmp").exists())

    def test_status_tracks_current_during_boot_and_prefers_latest_message(self):
        self.rows[A]["status"] = "booting"
        def wait(_):
            self.entered[A].set()
            self.s.cancel.wait(6)
            self.s.check()
        self.patch(self.s,"wait",side_effect=wait)
        first = self.start(A)
        second = self.start(B)
        r = self.call("status")
        self.assertEqual(r["live_state"],"booting")
        self.assertEqual(r["tasks"][B]["live_state"],"running")
        self.assertEqual(r["status"],r["tasks"][B]["status"])
        self.assertIn("开机中",r["tasks"][A]["status"])
        self.call("cancel")
        self.assertFalse(first.result(2)["ok"])
        self.assertEqual(self.call("status")["live_state"],"")
        self.resume[B].set()
        self.assertTrue(second.result(2)["ok"])

    def test_cancel_reaches_transfer_pool_without_interrupting_other_iid(self):
        path = self.s.home / "sample.zip"
        path.write_bytes(b"x" * (512 << 10))
        data_client = mock.MagicMock()
        writer = data_client.open_sftp.return_value.__enter__.return_value.open.return_value.__enter__.return_value
        def write(piece):
            self.s.report("from transfer worker")
            self.entered[A].set()
            self.resume[A].wait(6)
            self.s.check()
        writer.write.side_effect = write
        data_client.close.side_effect = self.resume[A].set
        original = self.s.execute
        def execute(op, req):
            if op != "upload":
                return original(op,req)
            files = cf.Files(self.s, self.clients[A], "/root", "comfy", connect=lambda:data_client)
            files.call = lambda op, **kw: {"skip":False,"missing":[0]}
            files.upload(path, "input")
            return {}
        self.patch(self.s,"execute",side_effect=execute)
        first = self.pool.submit(self.call, "upload", A, paths=[str(path)], role="input")
        self.assertTrue(self.entered[A].wait(2))
        second = self.start(B)
        row = self.call("queue_list")["items"][0]
        self.assertEqual(row["message"], "from transfer worker")
        self.assertNotIn(A, self.call("status")["tasks"])
        self.call("queue_cancel", id=row["id"])
        self.assertFalse(first.result(2)["ok"])
        self.assertTrue(data_client.close.called)
        self.clients[B].close.assert_not_called()
        self.resume[B].set()
        self.assertTrue(second.result(2)["ok"])

