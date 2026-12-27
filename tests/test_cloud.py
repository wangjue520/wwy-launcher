"""Offline cloud tests. No user credentials, GPU rental or external uploads."""
from pathlib import Path
from unittest import mock
import hashlib
import json
import os
import sys
import tempfile
import unittest
import threading
import socket
import http.server
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_detectors, cloud_mirror, cloud_relay
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
from launcher_api import cloud, link
import cloud_worker as worker
import cloud_files as files
import cloud_transport as ct


class CloudTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.owner = mock.Mock(cfg={})
        self.s = cloud.Session(self.owner, self.tmp)
        self.addCleanup(self.s.sync.stop)   # 不留后台同步线程，免得干扰后面的测试
        self.info = dict(name="a", id="iid", status="running", image_id="my-image", password="fake-password")
        self.api = mock.Mock(token="dummy-token")
        self.api.instance.return_value = self.info
        self.api.call.side_effect = lambda p, body=None: ({"id": "iid"} if p == "instance/deploy" else
                {"list": [self.info] if p == "instances" else []})
        self.s.api = self.api
        self.args = dict(iid="iid", kind="comfy", gpu="NVIDIA GeForce RTX 4090 D", image="my-image")

    def test_no_lan_cloud(self):
        with self.assertRaises(PermissionError):
            link._link_dispatch(self.owner, "cloud_request", ["status"])

    def test_monitor_reads_remote_only(self):
        conn=mock.MagicMock()
        stream=conn.get_transport.return_value.open_session.return_value
        stream.makefile.return_value.readline.return_value=b'{"result":{"gpu":true,"gpu_util":71}}'
        with mock.patch.object(ct,"connect",return_value=conn) as connect:
            self.assertEqual(self.s.request("perf",self.args)["sample"]["gpu_util"],71)
            self.assertTrue(self.s.request("perf",self.args)["ok"])
            connect.assert_called_once()
            self.s.request("perf_stop",{})
            conn.close.assert_not_called()
            self.assertFalse(self.s._monitors)
            self.api.instance.return_value=dict(self.info,status="shutdown")
            self.s.inventory({"list":[self.api.instance.return_value]})
            conn.close.assert_called_once()
            self.assertEqual(self.s.request("perf",self.args),{"ok":False,"state":"shutdown"})

    def test_worker_sample(self):
        with mock.patch.object(worker.subprocess,"check_output",return_value="66, 75, 1234, 24576\n"):
            r=worker.performance()
            self.assertEqual((r["gpu_temp"],r["gpu_util"],r["vram_used"],r["vram_total"]),(66,75,1234,24576))
            self.assertNotIn("mem_temp",r)

    def test_cloud_settings_do_not_change_local(self):
        self.api.instance.return_value=dict(self.info,status="shutdown")
        r=self.s.request("save_options",dict(self.args,port="8300",flags=["--lowvram"],output="/data/pics"))
        self.assertTrue(r["ok"],r)
        self.assertEqual(self.s.bindings["iid"]["paths"]["output"],"/data/pics")
        self.assertEqual(self.s.bindings["iid"]["port"],8300)
        # A stale multi-checkbox payload cannot replace an already migrated configuration.
        self.assertTrue(self.s.request("save_options",dict(self.args,flags=["--lowvram","--highvram"]))["ok"])
        self.assertEqual(self.s.bindings["iid"]["config"]["extra_args"],"--lowvram")
        self.assertNotIn("flags",self.s.bindings["iid"])
        self.api.call.assert_not_called()
        self.assertEqual(self.owner.cfg,{})

    def test_sync_cache_deletion_and_name_collision(self):
        fs=files.Files(self.s,mock.Mock(),"/opt/ComfyUI","comfy")
        fs.call=mock.Mock(return_value=dict(files=[[100,"a/same.png",7],[100,"b/same.png",7],[90,"../bad.png",7]]))
        def pull(group,rel,folder,max_size=None,**kw):
            self.assertEqual((max_size,group),(7,"output"))
            (folder/"same.png").write_bytes(b"example")
        fs.pull=mock.Mock(side_effect=pull)
        cache=self.tmp/"out"
        with mock.patch.object(files.shutil,"disk_usage",return_value=mock.Mock(free=10<<30)):
            self.assertEqual(fs.sync_outputs(cache)["copied"],2)
            paths=list(cache.glob("*/same.png"))
            self.assertEqual(len(paths),2)
            paths[0].unlink()
            self.assertEqual(fs.sync_outputs(cache)["copied"],0)
            self.assertEqual(fs.pull.call_count,2)

    def test_sync_preference_survives_new_session(self):
        self.assertTrue(self.s.inventory()["sync_enabled"])
        self.assertTrue(self.s.request("sync_preference",{"enabled":False})["ok"])
        second=cloud.Session(self.owner,self.tmp)
        second.api=self.api
        self.assertFalse(second.inventory()["sync_enabled"])
        second.request("sync_preference",{"enabled":True})
        self.assertTrue(self.s.inventory()["sync_enabled"])

    def test_sync_waits_for_writer_and_includes_trainer_lora(self):
        f=self.tmp/"run.safetensors"
        f.write_bytes(b"test")
        fs=files.Files(self.s,mock.Mock(),"/opt/wwy","trainer")
        fs.call=lambda op,**kw:worker.run(dict(kw,op=op,dir=str(self.tmp)))
        fs.pull=mock.Mock()
        cache=self.tmp/"cache"
        with mock.patch.object(files.shutil,"disk_usage",return_value=mock.Mock(free=10<<30)):
            result=fs.sync_outputs(cache)
            self.assertTrue(result["pending"])
            fs.pull.assert_not_called()
            os.utime(f,(123456789,123456789))
            fs.kind="comfy"
            self.assertFalse(fs.sync_outputs(cache)["copied"])
            fs.kind="trainer"
            fs.pull.side_effect=lambda *args,**kw:(cache/kw["filename"]).write_bytes(b"test")
            self.assertEqual(fs.sync_outputs(cache)["copied"],1)
            self.assertEqual((cache/f.name).read_bytes(),b"test")

    def test_remote_rename_is_reversible(self):
        folder=self.tmp/"custom_nodes"
        plugin=folder/"abc"
        plugin.mkdir(parents=True)
        def move(name,action):
            worker.run(dict(op="plugin_move",dir=str(folder),name=name,action=action,kind="comfy"))
        move("abc","toggle")
        self.assertTrue((folder/"abc.disabled").exists())
        move("abc.disabled","toggle")
        move("abc","remove")
        self.assertFalse(plugin.exists())
        move("abc","restore")
        self.assertTrue(plugin.exists())
        with self.assertRaises(ValueError):
            move("../abc","remove")

    def test_worker_model_metadata_and_boundaries(self):
        folder=self.tmp/"models"
        folder.mkdir()
        (folder/"test.safetensors").write_bytes(b"model")
        args=dict(op="model",dir=str(folder),rel="test.safetensors")
        worker.run(dict(args,changes=dict(trainedWordsSource="manual",trainedWords=["word"])))
        self.assertEqual(worker.run(dict(args,changes=dict(trainedWords=["new"])))["trainedWords"],["word"])
        self.assertEqual(worker.run(dict(args,digest=True))["digest"],hashlib.sha256(b"model").hexdigest())
        with self.assertRaises(ValueError):
            worker.run(dict(args,rel="../outside"))

    def test_identify_uses_running_service(self):
        def check(req):
            return dict(port=8188 if req["kind"]=="comfy" else 0,root="/opt")
        with mock.patch.object(worker,"discover",side_effect=check):
            self.assertEqual(worker.run(dict(op="identify"))["kind"],"comfy")
        with mock.patch.object(worker,"discover",return_value={"port":0,"root":"/opt"}):
            self.assertFalse(worker.run(dict(op="identify"))["kind"])

    def test_boot_capacity_retry_bound(self):
        info = dict(self.info, status="shutdown", retain=True, gpu_model="RTX 4090 D", price_per_hour=1.99)
        self.api.instance.return_value = info
        self.api.call.side_effect = ct.CloudError("可用 GPU 不足")
        with mock.patch.object(self.s, "wait") as wait:
            with self.assertRaisesRegex(ct.CloudError, "暂无库存"):
                self.s.boot_existing(info, True)
            self.assertEqual(self.api.call.call_count, 11)
            self.assertEqual(wait.call_args_list, [mock.call(30)] * 10)
            self.assertEqual(self.api.call.call_args_list, [mock.call("instance/boot", {"id":"iid"})] * 11)

    def test_boot_with_other_gpu(self):
        d, d48 = "NVIDIA GeForce RTX 4090 D", "NVIDIA GeForce RTX 4090 D 48G"
        info = dict(self.info, status="shutdown", retain=True, gpu_model=d)
        self.s.boot_existing(info, False, [d48])
        self.api.call.assert_called_once_with("instance/boot", {"id":"iid", "gpu_model":d48})
        self.api.call.reset_mock()
        self.s.boot_existing(info, False, [d])      # 没换：不传型号
        self.api.call.assert_called_once_with("instance/boot", {"id":"iid"})
        self.api.call.reset_mock()
        with self.assertRaisesRegex(ct.CloudError, "请选择显卡"):
            self.s.boot_existing(info, False, ["RTX 9999"])
        with self.assertRaisesRegex(ct.CloudError, "保留了磁盘"):
            self.s.boot_existing(dict(info, retain=False), False, [d48])
        self.api.call.assert_not_called()
        # 等库存时每次都用选的型号重试
        self.api.instance.return_value = info
        self.api.call.side_effect = ct.CloudError("可用 GPU 不足")
        with mock.patch.object(self.s, "wait"), self.assertRaisesRegex(ct.CloudError, "48G 暂无库存"):
            self.s.boot_existing(info, True, [d48])
        self.assertEqual(self.api.call.call_args_list, [mock.call("instance/boot", {"id":"iid","gpu_model":d48})]*11)

    def test_boot_queue_many_gpus(self):
        d, a, d48 = cloud.GPUS[1], cloud.GPUS[0], cloud.GPUS[2]
        info = dict(self.info, status="shutdown", retain=True, gpu_model=d)
        empty = ct.CloudError("可用 GPU 不足")
        own = mock.call("instance/boot", {"id":"iid"})
        other = lambda g: mock.call("instance/boot", {"id":"iid", "gpu_model":g})
        self.api.instance.return_value = info
        # 每轮按选择顺序问一遍，先有的先用
        self.api.call.side_effect = [empty, empty, empty, {}]
        with mock.patch.object(self.s, "wait") as wait:
            self.s.boot_existing(info, True, [d, d48], 60)
        wait.assert_called_once_with(30)
        self.assertEqual(self.api.call.call_args_list, [own, other(d48), own, other(d48)])
        # 不排队：每种只问一次，明确告诉没开机
        self.api.call.reset_mock()
        self.api.call.side_effect = empty
        with mock.patch.object(self.s, "wait") as wait, self.assertRaisesRegex(cloud.NotStarted, "尚未开机"):
            self.s.boot_existing(info, False, [a, d48])
        wait.assert_not_called()
        self.assertEqual(self.api.call.call_args_list, [other(a), other(d48)])
        # 一直等：断网的那一轮不提交，恢复后继续；超过任何固定次数也不停
        self.api.call.reset_mock()
        self.api.call.side_effect = [empty]*400 + [{}]
        offline = ct.CloudError("仙宫云连接或响应异常，请先刷新核对实例，避免重复计费")
        self.api.instance.side_effect = [offline] + [info]*400
        with mock.patch.object(self.s, "wait") as wait:
            self.s.boot_existing(info, True, [d], 0)
        self.assertEqual(wait.call_count, 401)
        # 开机请求本身结果不明：停下，不重发
        self.api.instance.side_effect = None
        self.api.call.reset_mock()
        self.api.call.side_effect = offline
        with mock.patch.object(self.s, "wait"), self.assertRaisesRegex(ct.CloudError, "响应异常"):
            self.s.boot_existing(info, True, [d, d48], 0)
        self.api.call.assert_called_once()

    def test_queue_cancel_and_validation(self):
        self.info.update(status="shutdown", retain=True, gpu_model=cloud.GPUS[1])
        self.api.call.side_effect = ct.CloudError("可用 GPU 不足")
        def stop(seconds):
            self.s.cancel.set()
            self.s.check()
        req = dict(self.args, boot=True, wait_gpu=True, wait_minutes=0, gpus=list(cloud.GPUS))
        with mock.patch.object(self.s, "wait", side_effect=stop):
            r = self.s.request("open", req)
        self.assertEqual(r, dict(ok=False, error="已取消排队，尚未开机", not_started=True))
        self.assertEqual(self.api.call.call_count, 3)
        self.assertFalse(self.s.request("open", dict(req, wait_minutes="x"))["ok"])
        self.assertFalse(self.s.request("open", dict(req, gpus=["RTX 1"]))["ok"])
        self.assertEqual(self.api.call.call_count, 3)

    def test_deploy_queue_many_gpus(self):
        a, d = cloud.GPUS[0], cloud.GPUS[1]
        empty = ct.CloudError("可用GPU不足")
        rows = {"list":[self.info]}
        # 等待期间删掉旧实例不影响排队
        self.api.call.side_effect = [rows, empty, empty, {"list":[]}, empty, {"id":"new"}]
        spec = cloud.deploy_spec(dict(self.args, gpus=[a, d]), [])
        with mock.patch.object(self.s, "wait"):
            self.assertEqual(self.s.submit_deploy(spec, True, [a, d], 0), "new")
        sent = [c.args[1]["gpu_model"] for c in self.api.call.call_args_list if c.args[0] == "instance/deploy"]
        self.assertEqual(sent, [a, d, a, d])
        with self.assertRaisesRegex(ct.CloudError, "请选择显卡"):
            cloud.deploy_spec(dict(self.args, gpus=[a, "RTX 1"]), [])

    def test_boot_refuses_price_change_or_ambiguous_response(self):
        info = dict(self.info, status="shutdown", retain=True, gpu_model="RTX 4090 D", price_per_hour=1.99)
        self.api.instance.return_value = dict(info, price_per_hour=3.29)
        self.api.call.side_effect = ct.CloudError("可用GPU不足")
        with mock.patch.object(self.s, "wait"):
            with self.assertRaisesRegex(ct.CloudError, "报价"):
                self.s.boot_existing(info, True)
            self.api.call.assert_called_once()
            self.api.call.reset_mock()
            self.api.call.side_effect = ct.CloudError("连接超时")
            with self.assertRaisesRegex(ct.CloudError, "连接超时"):
                self.s.boot_existing(info, True)
            self.api.call.assert_called_once()

    def test_boot_progress(self):
        self.api.instance.return_value = dict(self.info,status="booting",progress=0)
        with mock.patch.object(self.s,"wait",side_effect=ct.CloudError("stop")):
            with self.assertRaisesRegex(ct.CloudError,"stop"):
                self.s.open_instance("iid", {"kind":"comfy"})
            p = self.s.request("status", {})
            self.assertEqual(p["live_state"],"booting")
            self.assertIn("开机中",p["status"])
            self.assertNotIn("0%",p["status"])

    def test_wait_for_backup_before_confirming_shutdown(self):
        self.api.instance.side_effect = [self.info, dict(self.info,status="shutdown_backing_up"),
                                         dict(self.info,status="shutdown")]
        with mock.patch.object(self.s,"wait") as delay, mock.patch.object(self.s,"report",wraps=self.s.report) as report:
            result = self.s.request("release",dict(self.args, wait_shutdown=True))
            self.assertTrue(result["ok"])
            self.assertIn("已确认关机",result["message"])
            self.assertIn("正在备份数据",str(report.call_args_list))
            self.assertEqual(delay.call_count,2)
            self.api.call.assert_called_once_with("instance/shutdown_release_gpu",{"id":"iid"})

    def test_refused_shutdown_keeps_transfers_and_sync(self):
        """关机请求没发成：实例还在计费，传输不能被标成「实例已关机」"""
        self.api.call.side_effect = ct.CloudError("网络超时")
        with mock.patch.object(self.s.queue,"cancel") as cancel, mock.patch.object(self.s.sync,"stop") as stop:
            self.assertFalse(self.s.request("release",dict(self.args))["ok"])
            cancel.assert_not_called()
            stop.assert_not_called()
            self.api.call.side_effect = None
            self.assertTrue(self.s.request("release",dict(self.args))["ok"])
            cancel.assert_called_once_with("iid")
            stop.assert_called_once_with("iid")

    def test_shutdown_timeout_does_not_repeat(self):
        with mock.patch.object(self.s,"wait"):
            result = self.s.request("release",dict(self.args, wait_shutdown=True))
            self.assertIn("尚未确认",result["warning"])
            self.api.call.assert_called_once()

    def test_deploy_params(self):
        self.assertEqual(cloud.deploy_spec(self.args, [])["image_type"], "community")
        for kind, expected in (("webui",cloud.BASE),("trainer",cloud.TRAINER)):
            self.assertEqual(cloud.deploy_spec(dict(self.args, kind=kind), [])["image"], expected)
        with self.assertRaises(ct.CloudError):
            cloud.deploy_spec(dict(self.args, kind="webui",source="private"), [{"id":"my-image","original_owner":False}])
        self.assertEqual(cloud.image_id("https://www.xiangongyun.com/image/detail/my-image?r=1"),"my-image")
        with self.assertRaises(ct.CloudError):
            cloud.image_id("https://other.invalid/image/detail/valid-id")

    def test_wait_deploy_capacity_only(self):
        spec = cloud.deploy_spec(self.args, [])
        rows = {"list":[self.info]}
        self.api.call.side_effect = [rows, ct.CloudError("可用 GPU 不足"), rows, {"id":"new"}]
        with mock.patch.object(self.s,"wait") as delay:
            self.assertEqual(self.s.submit_deploy(spec, True),"new")
            delay.assert_called_once_with(30)
        self.assertEqual(self.api.call.call_args_list[1],self.api.call.call_args_list[3])
        self.api.call.reset_mock()
        self.api.call.side_effect = [rows, ct.CloudError("响应超时")]
        with self.assertRaisesRegex(ct.CloudError, "超时"):
            self.s.submit_deploy(spec, True)
        self.assertEqual(self.api.call.call_count,2)

    def test_deploy_changed_inventory(self):
        self.api.call.side_effect = [{"list":[]},ct.CloudError("可用GPU不足"),{"list":[self.info]}]
        with mock.patch.object(self.s,"wait"), self.assertRaisesRegex(ct.CloudError, "列表已变化"):
            self.s.submit_deploy(cloud.deploy_spec(self.args, []),True)
        self.assertEqual(self.api.call.call_count,3)

    def test_deploy_wait_open(self):
        self.api.instance.side_effect = [dict(self.info,status="deploying"), self.info, self.info]
        with mock.patch.object(ct,"connect"), mock.patch.object(ct,"Forward") as fw, \
                mock.patch.object(self.s,"inspect",return_value=dict(port=8799,root="/opt/ComfyUI")), mock.patch.object(self.s,"wait"):
            fw.return_value.url = "http://127.0.0.1:8888"
            r = self.s.request("deploy",self.args)
            self.assertTrue(r["ok"],r)
            self.assertEqual(fw.call_args.args[1],8799)
            self.owner.open_url.assert_called_once_with(fw.return_value.url)
            self.assertEqual(self.api.call.call_count,1)
            self.assertTrue(self.s.request("release",self.args)["ok"])
            self.api.call.assert_called_with("instance/shutdown_release_gpu",{"id":"iid"})
            fw.return_value.close.assert_called_once()

    def test_boot_requires_confirmation(self):
        self.info["status"]="shutdown"
        self.assertFalse(self.s.request("open",self.args)["ok"])
        self.api.call.assert_not_called()
        with mock.patch.object(self.s,"open_instance",return_value={}):
            self.assertTrue(self.s.request("open",dict(self.args,boot=True))["ok"])
            self.api.call.assert_called_once_with("instance/boot",{"id":"iid"})
            self.api.call.reset_mock()
            self.info["retain"]=True
            gpu="NVIDIA GeForce RTX 4090 D 48G"
            self.assertTrue(self.s.request("open",dict(self.args,boot=True,gpus=[gpu]))["ok"])
            self.api.call.assert_called_once_with("instance/boot",{"id":"iid","gpu_model":gpu})

    def test_exclusive_deploy(self):
        def deploy(spec, wait, gpus, minutes):
            self.duplicate = self.s.request("deploy", self.args)
            return "iid"
        with mock.patch.object(self.s, "submit_deploy", side_effect=deploy) as submit, \
             mock.patch.object(self.s, "open_instance", return_value={}):
            self.assertTrue(self.s.request("deploy", self.args)["ok"])
        self.assertEqual(self.duplicate, dict(ok=False, error="这台实例正在处理上一个操作", busy_iid="deploy"))
        submit.assert_called_once()
        self.api.call.assert_not_called()

    def test_refresh_keeps_last_good_images_on_partial_failure(self):
        self.s.images = [dict(id="my-image",name="ComfyUI")]
        self.api.call.side_effect = [{"list":[self.info]},ct.CloudError("timeout")]
        reply=self.s.request("refresh",{})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["items"][0]["hint"],"comfy")
        self.assertIn("上次结果",reply["warning"])
        self.assertEqual(self.api.call.call_args_list,[mock.call("instances"),mock.call("images")])
        self.api.call.side_effect = [{},{"list":[]}]
        self.assertFalse(self.s.request("refresh",{})["ok"])
        self.assertEqual(len(self.s.images),1)

    def test_refresh_rejects_stale_session(self):
        def switched(path):
            if path=="images":
                self.s.reset()
            return {"list":[self.info]}
        self.api.call.side_effect=switched
        self.assertFalse(self.s.request("refresh",{})["ok"])
        self.assertEqual(self.s.images,[])

    def test_inventory_shows_every_instance_and_warns_on_partial_result(self):
        rows=[dict(self.info,id="vm-"+str(i),cpu_core_count=12,jupyter_token="secret-value") for i in range(12)]
        self.api.call.return_value={"list":[]}
        self.api.call.side_effect=None
        inventory=self.s.inventory({"list":rows,"total":15})
        self.assertEqual(len(inventory["items"]),12)
        self.assertEqual(inventory["items"][0]["cpu_core_count"],12)
        self.assertIn("15",inventory["warning"])
        self.assertNotIn("secret-value",json.dumps(inventory))
        self.assertNotIn("fake-password",json.dumps(inventory))

    def test_manager_edit_keeps_current_and_rejects_invalid_bookmarks(self):
        self.s.current="another"
        self.assertTrue(self.s.request("alias",dict(iid="iid",name="视频工作流"))["ok"])
        self.assertTrue(self.s.request("save_options",dict(self.args,keep_current=True,port=8189))["ok"])
        self.assertEqual(self.s.current,"another")
        self.assertEqual(self.s.inventory()["items"][0]["alias"],"视频工作流")
        for key in ("https://example.org/image/detail/fake-id", cloud.BASE, cloud.TRAINER):
            self.assertFalse(self.s.request("favorite",dict(name="test",image=key))["ok"])
        result=self.s.request("favorite",dict(name="作者",image="https://www.xiangongyun.com/image/detail/demo-comfy?r=abcd"))
        self.assertEqual(result["favorites"],{"demo-comfy":"作者"})
        self.assertEqual(self.s.request("favorite",dict(name="",image="demo-comfy"))["favorites"],{})
        self.s.reset()
        self.assertEqual(self.s.labels,{})
        self.assertEqual(self.s.favorites,{})
        self.assertEqual(self.api.call.call_args_list,[mock.call("instances"),mock.call("images")])

    def test_login_secrets(self):
        with mock.patch.object(ct,"XGC",return_value=self.api):
            r=self.s.request("login",dict(token=self.api.token, remember=False))
            self.assertTrue(r["ok"],r)
            self.assertNotIn(self.info["password"],json.dumps(r))
            self.assertNotIn(self.api.token,json.dumps(r))
            self.assertFalse(self.s.file.exists())

    @unittest.skipUnless(os.name=="nt","DPAPI")
    def test_windows_restore(self):
        with mock.patch.object(ct,"XGC",return_value=self.api):
            self.s.login(dict(token=self.api.token, remember=True))
            self.s.request("hf",dict(token="fake-hf"))
            self.s.request("alias",dict(iid="iid",name="视频"))
            self.s.request("favorite",dict(image="abc123",name="模板"))
            self.assertNotIn(b"fake-hf",self.s.file.read_bytes())
            self.s.reset()
            self.s.login(dict(restore=True))
            self.assertEqual(self.s.hf,"fake-hf")
            self.assertEqual(self.s.labels,{"iid":"视频"})
            self.assertEqual(self.s.favorites,{"abc123":"模板"})
            self.s.request("logout",{})
            self.assertFalse(self.s.file.exists())

    def test_path_and_routing(self):
        for name in ("../file","a:b","a/b","aux.pt","x\\..","x "):
            with self.assertRaises(ct.CloudError):
                files.name_of(name)
        self.assertEqual(files.folder("/x","webui","LoRA"),"/x/models/Lora")
        self.assertEqual(files.folder("/x","comfy","LoRA"),"/x/models/loras")
        self.assertEqual(files.folder("/x","trainer","input"),"/x/datasets/WWY")
        self.assertFalse(self.s.request("open",dict(self.args,kind="trainer"))["ok"])
        self.assertFalse(self.s.request("open",dict(self.args,kind="webui"))["ok"])

    def test_transfer_resume(self):
        root = self.tmp/"server"
        src=self.tmp/"example.safetensors"
        block=1<<20
        data=b"".join(c*block for c in (b"a",b"b",b"c",b"d"))+b"tail"
        src.write_bytes(data)
        dest=root/"models"/"loras"/src.name
        dest.parent.mkdir(parents=True)
        part=dest.parent/(".wwy-"+hashlib.sha256(data).hexdigest()+".part")
        part.write_bytes(data[:block]+b"partial")
        writes=[]
        class Stream:
            def __init__(self,path,mode): self.f=open(path,mode)
            def __enter__(self): return self
            def __exit__(self,*args): self.f.close()
            def set_pipelined(self,flag): pass
            def seek(self,n): self.f.seek(n)
            def write(self,b):
                writes.append(self.f.tell())
                self.f.write(b)
        def connect():
            ssh=mock.MagicMock()
            ssh.open_sftp.return_value.__enter__.return_value.open.side_effect=Stream
            return ssh
        # 1 路连接时 1 MiB 以内一块（见 test_cloud_bundle）
        f=files.Files(self.s,mock.Mock(),root.as_posix(),"comfy",connect=connect,connections=1)
        f.call=lambda op,**kwargs:worker.run(dict(op=op,**kwargs))
        f.upload(src,"LoRA")
        self.assertEqual(sorted(writes),list(range(block,block*4+1,256<<10)))
        self.assertEqual(dest.read_bytes(),data)
        self.assertFalse(part.exists())
        written=len(writes)
        f.upload(src,"LoRA")
        self.assertEqual(len(writes),written)
        src.write_bytes(b"different")
        with self.assertRaises(ValueError):
            f.upload(src,"LoRA")
        self.assertEqual(dest.read_bytes(),data)

    def test_invalid_hash(self):
        partial=self.tmp/"partial"
        dest=self.tmp/"dest"
        partial.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            worker.receive(dict(dest=dest,part=partial,size=6,sha="00"))
        self.assertFalse(dest.exists())

    def test_oss_private_and_cleanup(self):
        import alibabacloud_oss_v2 as oss
        cfg=dict(bucket="test-wwy",region="cn-hangzhou",key="dummy",secret="secret")
        with mock.patch.object(oss,"Client") as client:
            client.return_value.presign.return_value.url="https://signed.invalid"
            with self.assertRaises(TimeoutError):
                ct.oss_relay(self.tmp/"file",cfg,mock.Mock(side_effect=TimeoutError),self.s.report)
            upload=client.return_value.uploader.return_value.upload_file
            self.assertEqual(upload.call_args.args[0].acl,"private")
            self.assertEqual(client.return_value.delete_object.call_args.args[0].key,upload.call_args.args[0].key)

    def test_hf_cleanup(self):
        with mock.patch("huggingface_hub.HfApi") as api:
            api.return_value.create_repo.return_value.repo_id="u/temp"
            api.return_value.upload_file.side_effect=TimeoutError
            with self.assertRaises(TimeoutError):
                ct.relay(self.tmp/"file","dummy",mock.Mock(),self.s.report)
            self.assertTrue(api.return_value.create_repo.call_args.kwargs["private"])
            api.return_value.delete_repo.assert_called_once_with(repo_id="u/temp")

    def test_forward_and_probe(self):
        class HTTP(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"system":{}}')
            def log_message(self,*args): pass
        with http.server.ThreadingHTTPServer(("127.0.0.1",0),HTTP) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            client=mock.Mock()
            client.get_transport.return_value.open_channel.side_effect=lambda typ,dest,*a,**kw:socket.create_connection(dest)
            tunnel=ct.Forward(client,server.server_port)
            try:
                self.assertTrue(worker.probe(tunnel.server_address[1],"comfy"))
            finally:
                tunnel.close()
                server.shutdown()

    def test_request_auth_no_redirect(self):
        with mock.patch.object(ct.requests,"Session") as ses:
            req=ses.return_value.__enter__.return_value.request
            req.return_value.status_code=200
            req.return_value.json.return_value={"code":0,"success":True,"data":{"list":[]}}
            self.assertEqual(ct.XGC("token").call("instances"),{"list":[]})
            self.assertFalse(req.call_args.kwargs["allow_redirects"])
            self.assertEqual(req.call_args.kwargs["headers"]["Authorization"],"Bearer token")
            req.return_value.json.return_value={"success":False,"code":1000,"msg":"bad token"}
            with self.assertRaisesRegex(ct.CloudError,"bad \\*"):
                ct.XGC("token").call("instances")

    def test_ai_adapters_versioned(self):
        targets = {
            "webui": ("extensions/foo/scripts/zh_tag_autocomplete.py",'def translate(text, engine, to="en"):'),
            "trainer": ("app/aiconf.py", "def resolve(cfg=None):"),
            "comfy": ("custom_nodes/wwy/wwy/api.py",'def resolve(vision=False, model_override=""):'),
        }
        for kind,(rel,sig) in targets.items():
            path=self.tmp/rel
            path.parent.mkdir(parents=True, exist_ok=True)
            original="\n"+sig+"\n    return 'no-bridge'\n"
            path.write_text(original)
            res=worker.run(dict(op="adapt_ai",root=str(self.tmp),kind=kind))
            self.assertEqual(res["changed"],[path.name])
            self.assertEqual(path.with_suffix(".py.before-wwy-ai").read_text(),original)
            self.assertFalse(worker.adapt_ai(str(self.tmp),kind)["changed"])
            # 插件更新过（注入没了、旧备份还在）：照样能重新接上，备份换成新版的原件
            path.write_text(original+"# v2\n")
            self.assertEqual(worker.adapt_ai(str(self.tmp),kind)["changed"],[path.name])
            self.assertEqual(path.with_suffix(".py.before-wwy-ai").read_text(),original+"# v2\n")
            scope={}
            exec(path.read_text(encoding="utf8"),scope)
            if kind=="webui":
                self.assertEqual(scope["translate"]("text","local"),"no-bridge")
            else:
                self.assertEqual(scope["resolve"](),"no-bridge")

    def test_ai_local_only(self):
        import cloud_ai
        self.owner.cfg={"diag_llm_api_key":"test-local","diag_llm_model":"first","diag_llm_provider":"custom",
                        "diag_llm_base_url":"https://local.invalid/v1"}
        data=dict(messages=[dict(role="user",content="hello")],model="override",url="https://example.invalid",tools=["x"])
        with mock.patch("requests.post") as post:
            post.return_value.status_code=200
            post.return_value.json.return_value={"choices":[{"message":{"content":"ok"}}]}
            for model in ["first","next"]:
                self.owner.cfg["diag_llm_model"]=model
                response=cloud_ai.complete(self.owner,data)
                self.assertNotIn("test-local",str(response))
                self.assertEqual(post.call_args.args[0],"https://local.invalid/v1/chat/completions")
                self.assertFalse(post.call_args.kwargs["allow_redirects"])
                body=post.call_args.kwargs["json"]
                self.assertEqual(body["model"],model)
                self.assertNotIn("tools",body)
            data["messages"][0]["content"]=[dict(type="image_url",image_url=dict(url="https://external.invalid"))]
            with self.assertRaises(ValueError):
                cloud_ai.complete(self.owner,data)
            self.assertEqual(post.call_count,2)

    def test_ai_session_scope(self):
        import cloud_ai
        self.owner.cfg={"diag_llm_api_key":"unit"}
        self.s.ai_instances["iid"]="img"
        self.s.browser_target=dict(iid="iid",running=True)
        fw=mock.MagicMock()
        fw.client.get_transport.return_value.request_port_forward.return_value=5545
        self.s.tunnels["iid"]=fw
        self.s.connect_ai(fw,"iid","img")
        relay=fw.ai
        auth="Bearer "+relay.nonce
        self.assertTrue(relay.allowed(auth))
        self.assertFalse(relay.allowed("Bearer other"))
        self.s.browser_target=None
        self.assertFalse(relay.allowed(auth))
        self.s.browser_target=dict(iid="other",running=True)
        self.assertFalse(relay.allowed(auth))
        self.s.browser_target=dict(iid="iid",running=True)
        for _ in range(29):
            self.assertTrue(relay.allowed(auth))
        self.assertFalse(relay.allowed(auth))
        self.assertTrue(self.s.request("ai_preference",dict(iid="iid",enabled=False))["ok"])
        self.assertTrue(relay.closed)
        self.assertNotIn("iid",self.s.ai_instances)

    def test_snapshot_includes_name(self):
        self.s.bindings["iid"]=dict(kind="webui",image="my-image")
        self.assertFalse(self.s.request("snapshot",dict(iid="iid",kind="webui"))["ok"])
        self.api.call.assert_not_called()
        self.info["status"]="shutdown"
        r=self.s.request("snapshot",dict(iid="iid",kind="webui"))
        self.assertTrue(r["ok"],r)
        self.api.call.assert_called_once_with("instance/saveimage",{"id":"iid","image_name":"WWY WebUI Forge Neo"})

    def test_neo_bootstrap_ready(self):
        (self.tmp/"venv-wwy/bin").mkdir(parents=True)
        (self.tmp/"venv-wwy/bin/python").touch()
        (self.tmp/".wwy-ready").touch()
        with mock.patch.object(worker,"FORGE",self.tmp),mock.patch.object(worker,"LOG",self.tmp/"test.log"), \
             mock.patch.object(worker,"FORGE_LOCK",self.tmp/"lock"),mock.patch.object(worker,"_try_forge_lock",return_value=True), \
             mock.patch.object(worker,"probe",return_value=False),mock.patch.object(worker.subprocess,"Popen") as pop:
            worker.launch(dict(kind="webui",root=str(self.tmp),port=7890,flags=["--api-log"]))
            args=pop.call_args.args[0]
            self.assertIn("--skip-prepare-environment",args)
            self.assertIn("7890",args)
            self.assertIn("--api-log",args)
            self.assertIn(str(self.tmp/"venv-wwy/bin/python"),args)


class ForgeLaunchTests(unittest.TestCase):
    """Exercise the session and worker together without SSH, GPU or a live account."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()   # CI 的临时目录是 8.3 短路径（RUNNER~1），worker 会解析成长路径
        self.log = self.root / "wwy-launch.log"
        self.log.write_text("previous log")
        for name in ("launch.py", ".wwy-ready", "venv-wwy/bin/python", "extensions/ADetailer-Neo/preload.py"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.profile = dict(kind="webui", root=str(self.root), port=7860, webui_branch="neo2",
                            config={"device_id": "0"})
        self.req = dict(self.profile, argv=cloud.cc.argv(self.profile))
        self.idle = dict(root=str(self.root), port=0, active=False)
        self.loading = dict(self.idle, active=True)
        self.ready = dict(self.loading, port=7860)
        self.session = cloud.Session(mock.Mock(cfg={}), self.root)
        self.session.api = mock.Mock()
        self.session.api.instance.return_value = dict(status="running")
        self.session.wait = mock.Mock()

        def patch(p):
            self.addCleanup(p.stop)
            return p.start()

        patch(mock.patch.multiple(worker, FORGE=self.root, FORGE_LOCK=self.root/"lock", LOG=self.log))
        self.fcntl = mock.Mock(LOCK_EX=2, LOCK_NB=4)
        patch(mock.patch.dict(sys.modules, fcntl=self.fcntl))
        self.pop = patch(mock.patch.object(worker.subprocess, "Popen"))
        self.pop.return_value.pid = 123
        patch(mock.patch.object(worker, "probe", return_value=False))
        patch(mock.patch.object(ct, "connect"))
        patch(mock.patch.object(ct, "Forward"))
        patch(mock.patch.object(ct, "remote", side_effect=lambda c, report, op, **kw: worker.run(dict(op=op, **kw))))

    def test_free_lock_passes_fd_and_clean_environment(self):
        poison = dict(COMMANDLINE_ARGS="--listen --port 80", GRADIO_SERVER_NAME="0.0.0.0",
                      GRADIO_SERVER_PORT="80", GRADIO_SHARE="1")
        with mock.patch.dict(os.environ, poison):
            self.assertEqual(worker.launch(self.req), dict(pid=123, started=True))
        self.pop.assert_called_once()
        args, kw = self.pop.call_args
        self.assertEqual(args[0], [str(self.root/"venv-wwy/bin/python"), "launch.py", *self.req["argv"],
                                   "--skip-prepare-environment", "--ad-no-huggingface"])
        self.assertFalse(poison.keys() & kw["env"].keys())
        self.assertEqual(len(kw["pass_fds"]), 1)
        self.fcntl.flock.assert_called_once_with(mock.ANY, 6)
        self.assertEqual(self.log.read_text(), "")

    def test_lock_owner_loading_then_ready(self):
        self.fcntl.flock.side_effect = BlockingIOError
        with mock.patch.object(worker, "discover", side_effect=[self.idle, self.loading, self.ready]):
            result = self.session.open_instance("iid", self.profile)
        self.assertFalse(result["launched"])
        self.assertTrue(result["app_ready"])
        self.pop.assert_not_called()
        self.assertEqual(self.log.read_text(), "previous log")

    def test_service_ready_while_acquiring_lock(self):
        self.fcntl.flock.side_effect = BlockingIOError
        with mock.patch.object(worker, "probe", return_value=True) as probe:
            self.assertFalse(worker.launch(self.req)["started"])
        probe.assert_called_once_with(7860, "webui")
        self.pop.assert_not_called()

    def test_real_cmdline_match_reuses_managed_7860_even_with_custom_port(self):
        proc = self.root / "proc" / "42"
        proc.mkdir(parents=True)
        args = ["python", str(self.root / "launch.py"), "--port", "7860"]
        (proc / "cmdline").write_bytes("\0".join(args).encode())
        req = dict(self.req, port=8881)
        with mock.patch.object(Path, "glob", return_value=[proc]), \
             mock.patch.object(worker, "probe", side_effect=lambda port, kind: port == 7860):
            state = worker.discover(req)
            self.assertTrue(state["active"])
            self.assertEqual(state["port"], 7860)
            self.assertFalse(worker.launch(req)["started"])
        self.pop.assert_not_called()

    def test_lock_owner_exits_after_worker_saw_it(self):
        self.fcntl.flock.side_effect = [BlockingIOError(), None]
        with mock.patch.object(worker, "discover", side_effect=[
                self.idle, self.loading, self.idle, self.idle, self.loading, self.ready]):
            result = self.session.open_instance("iid", self.profile)
        self.assertTrue(result["launched"])
        self.pop.assert_called_once()
        self.assertEqual(self.pop.call_args.args[0][2:-2], self.req["argv"])

    def test_autostart_seen_on_initial_inspection_then_exits(self):
        with mock.patch.object(worker, "discover", side_effect=[self.loading, self.idle, self.idle, self.ready]):
            self.assertTrue(self.session.open_instance("iid", self.profile)["launched"])
        self.pop.assert_called_once()

    def test_owner_exits_during_lock_check(self):
        self.fcntl.flock.side_effect = [BlockingIOError(), None]
        with mock.patch.object(worker.time, "sleep") as pause:
            self.assertTrue(worker.launch(self.req)["started"])
        pause.assert_called_once()
        self.pop.assert_called_once()

    def test_unidentified_owner_never_starts_second_copy(self):
        self.fcntl.flock.side_effect = BlockingIOError
        with mock.patch.object(worker.time, "sleep"), self.assertRaisesRegex(ValueError, "启动锁"):
            worker.launch(self.req)
        self.pop.assert_not_called()

    def test_our_child_failure_reports_latest_flags_only_and_never_loops(self):
        def failed(*args, **kw):
            kw["stderr"].write(b"No module named 'stale'\nlaunch.py: error: unrecognized arguments: "
                               b"--opt-sdp-attention --no-download-sd-model --token=SECRET private-value\n")
            return mock.Mock(pid=456)
        self.pop.side_effect = failed
        with self.assertRaisesRegex(ct.CloudError, "unrecognized arguments: --opt-sdp-attention --no-download-sd-model") as err:
            self.session.open_instance("iid", self.profile)
        self.assertNotRegex(str(err.exception), "SECRET|private-value|stale")
        self.pop.assert_called_once()



