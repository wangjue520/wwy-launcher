"""Offline tests. No cloud account or external network required."""
import hashlib
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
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
import config_manager as cm
import cloud_config as cc
import cloud_files as cf
import cloud_worker as worker
import cloud_transport as ct
from launcher_api import cloud


class Settings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.owner = mock.Mock(cfg={"diag_llm_api_key":"local-only", "vram_mode":"cpu"})
        self.s = cloud.Session(self.owner, self.home)
        self.addCleanup(self.s.sync.stop)
        self.s.api = mock.Mock(token="local-test")
        self.rows = [
            dict(id="one", name="ComfyUI", status="shutdown", image_id="a"),
            dict(id="two", name="WWY-webui", status="running", image_id=cloud.BASE),
            dict(id="three", name="Trainer", status="shutdown", image_id=cloud.TRAINER),
        ]
        self.s.api.instance.side_effect = lambda iid: next(row for row in self.rows if row["id"]==iid)
        self.inventory()

    def inventory(self):
        return self.s.inventory(dict(list=self.rows), (dict(list=[]), ""))["items"]

    def call(self, op="config_get", iid="one", **kwargs):
        result = self.s.request(op,dict(iid=iid, **kwargs))
        self.assertTrue(result["ok"],result)
        return result

    def test_default_and_schema_no_account_read(self):
        r = self.call()
        cfg = r["config"]
        self.assertEqual(cfg["webui_branch"],"comfyui")
        for k in cm.INSTANCE_KEYS:
            if k!="webui_branch":
                self.assertEqual(cfg[k],cm.DEFAULT_CONFIG[k],k)
        self.assertNotIn("local-only",str(r))
        self.assertIn("--port 8188",r["cmd_args"])
        self.assertTrue(self.call("tuning")["presets"])
        self.assertEqual(self.call(iid="three"),dict(ok=True,config={"webui_branch":"trainer"},cmd_args=""))
        self.assertFalse(self.s.request("tuning",dict(iid="three"))["ok"])
        self.assertFalse(self.s.api.mock_calls)

    def test_patch_offline_reload_and_isolation(self):
        r = self.call("config_update",values=dict(vram_mode="low", comfy_sage=True, reserve_vram_gb=1.5))
        self.assertFalse(r["restart_needed"])
        r = self.call("config_update",values=dict(unet_precision="fp16",comfy_triton_backend="on"))
        for arg in ["--lowvram","--reserve-vram 1.5","--fp16-unet","--use-sage-attention","--enable-triton-backend"]:
            self.assertIn(arg,r["cmd_args"])
        self.assertEqual(self.call(iid="two")["config"]["vram_mode"],"auto")
        self.assertEqual(self.owner.cfg["vram_mode"],"cpu")
        self.assertFalse(self.s.api.mock_calls)
        self.assertFalse(self.s.file.exists())
        self.s = cloud.Session(self.owner,self.home)
        self.addCleanup(self.s.sync.stop)
        self.s.api = mock.Mock()
        self.assertEqual(self.inventory()[0]["cmd_args"],r["cmd_args"])
        self.assertEqual(self.call()["cmd_args"],r["cmd_args"])
        self.rows[0]["image_id"]="another-image"
        self.inventory()
        self.assertNotIn("--lowvram",self.call()["cmd_args"])

    def test_forge_without_remember_reloads_into_open(self):
        saved = self.call("config_update", "two", values=dict(vram_mode="low", enable_api=True))
        self.assertFalse(self.s.file.exists())
        path = self.home / "profiles/two.dpapi"
        self.assertNotIn("local-test", ct.protect(path.read_bytes(), True).decode())
        api = self.s.api
        self.s = cloud.Session(self.owner, self.home)
        self.addCleanup(self.s.sync.stop)
        self.s.api = api
        row = self.inventory()[1]
        self.assertEqual(row["cmd_args"], saved["cmd_args"])
        self.assertTrue(row["profile"]["bootstrap"])
        meta = dict(root="/root/wwy-forge", port=0, active=False, webui_branch="neo2")
        with mock.patch.object(ct, "connect"), mock.patch.object(ct, "Forward"), \
             mock.patch.object(ct, "remote") as remote, mock.patch.object(cf, "bridge"), \
             mock.patch.object(self.s, "wait"), mock.patch.object(self.s, "inspect",
                  side_effect=[meta, dict(meta, active=True, port=7860)]):
            r = self.call("open", "two")
        launched = next(c for c in remote.call_args_list if c.args[2] == "launch")
        self.assertEqual(launched.kwargs["argv"], shlex.split(saved["cmd_args"]))
        self.assertIn("--lowvram", launched.kwargs["argv"])
        self.assertEqual(r["cmd_args"], saved["cmd_args"])
        self.assertFalse(self.s.file.exists())

    def test_branch_detection_wins_and_existing_process_not_restarted(self):
        self.call("config_update", "two", values=dict(vram_mode="low", webui_branch="neo2"))
        meta = dict(root="/root/wwy-forge", port=7860, active=True, webui_branch="neo",
                    args_match=False)
        with mock.patch.object(ct, "connect"), mock.patch.object(ct, "Forward"), \
             mock.patch.object(ct, "remote") as remote, mock.patch.object(self.s, "inspect", return_value=meta):
            r = self.call("open", "two")
        self.assertFalse(r["launched"])
        self.assertTrue(r["restart_needed"])
        self.assertFalse(any(c.args[2] == "launch" for c in remote.call_args_list))
        self.s = cloud.Session(self.owner, self.home)
        self.addCleanup(self.s.sync.stop)
        self.assertIn("--always-low-vram", self.inventory()[1]["cmd_args"])
        self.assertEqual(self.call(iid="two")["config"]["webui_branch"], "neo")

    def test_offline_options_never_probe_local_triton(self):
        self.s.api = None
        with mock.patch.object(cc.launch_tuning, "comfy_env") as env:
            for mode in ("on", "off", "auto"):
                r = self.call("config_update", values=dict(comfy_triton_backend=mode))
                self.assertEqual("--enable-triton-backend" in r["cmd_args"], mode == "on")
            env.assert_not_called()

    def test_legacy_saved_profile_migration(self):
        old = dict(kind="comfy",image="a",port=8200,root="/srv/ComfyUI",
                   flags=["--lowvram","--lowvram","--preview-method=auto"],config=dict(extra_args="--lowvram"))
        self.s.bindings["one"]=old
        self.s.remember=True
        self.s.save()
        api=self.s.api
        api.call.side_effect=lambda op:dict(list=self.rows if op=="instances" else [])
        with mock.patch.object(ct,"XGC",return_value=api):
            self.s.login(dict(restore=True))
        self.assertNotIn("flags",self.s.bindings["one"])
        self.assertEqual(self.call()["config"]["extra_args"].count("--lowvram"),1)
        r=self.call("config_update",values={"vram_mode":"high"})
        self.assertIn("--highvram",r["cmd_args"])
        self.assertNotIn("--lowvram",r["cmd_args"])
        self.assertIn("--port 8200",r["cmd_args"])
        self.call("save_options",flags=["--bogus"],port=8234)
        self.assertEqual(self.call()["config"]["vram_mode"],"high")
        self.assertIn("--port 8234",self.call()["cmd_args"])
        self.assertNotIn("flags",json.loads(ct.protect(self.s.file.read_bytes(),True))["bindings"]["one"])

    def test_forge_branch_and_restart(self):
        with mock.patch.object(cm,"build_commandline_args",wraps=cm.build_commandline_args) as builder:
            r=self.call("config_update","two",values=dict(vram_mode="low",enable_api=True,webui_branch="neo"))
        builder.assert_called()
        self.assertIn("--always-low-vram",r["cmd_args"])
        self.assertTrue(r["restart_needed"])
        self.assertFalse(self.call("config_update","two",values=dict(vram_mode="low"))["restart_needed"])
        self.assertIn("--lowvram",self.call("config_update","two",values=dict(webui_branch="neo2"))["cmd_args"])
        self.assertIn("--api",self.call(iid="two")["cmd_args"])
        self.assertIn("--port 7860",self.call(iid="two")["cmd_args"])
        self.assertFalse(self.s.api.mock_calls)

    def test_managed_args_and_invalid_values(self):
        r=self.call("config_update",values=dict(webui_branch="neo",enable_listen=True,enable_share=True,
                    port="9999",autolaunch=True,custom_python_path="F:/myenv/python.exe",
                    extra_args='--listen=0.0.0.0 --port 2222 --share --auto-launch --cache-none --cache-none --output-directory "/data/my images"'))
        args=shlex.split(r["cmd_args"])
        self.assertEqual(args.count("--listen"),1)
        self.assertEqual(args[args.index("--listen")+1],"127.0.0.1")
        self.assertEqual(args.count("--port"),1)
        self.assertEqual(args[args.index("--port")+1],"8188")
        self.assertEqual(args.count("--cache-none"),1)
        self.assertIn("/data/my images",args)
        for key in ("--share","--auto-launch","F:","0.0.0.0","9999","2222"):
            self.assertNotIn(key,r["cmd_args"])
        for values in ({"gpu_device_id":"0 --listen"},{"reserve_vram_gb":"-2"},{"comfy_sage":"0"},
                       {"extra_args":r"--config F:\x\foo.bat"},{"extra_args":"--foo /venv/bin/python"},
                       {"extra_args":'--x "'},{"vram_mode":"invalid"}):
            self.assertFalse(self.s.request("config_update",dict(iid="one",values=values))["ok"],values)
        self.assertEqual(self.call()["cmd_args"],r["cmd_args"])

    def test_save_failure_rolls_back(self):
        with mock.patch.object(cloud.os,"replace",side_effect=OSError("no space")):
            r=self.s.request("config_update",dict(iid="one",values={"comfy_fast":True}))
        self.assertFalse(r["ok"])
        self.assertFalse(self.call()["config"]["comfy_fast"])

    def test_launch_args_match_preview(self):
        for iid,kind,flag in [("one","comfy","--fast"),("two","webui","--fast-fp16")]:
            self.rows[0]["status"]="running"
            self.call("save_options",iid,kind=kind,port=8976)
            self.call("config_update",iid,values=dict(comfy_fast=True,fast_fp16=True,
                                                    port="3333",extra_args="--log-level DEBUG --port=2222"))
            preview=self.call(iid=iid)["cmd_args"]
            self.assertIn("--port 8976",preview)
            root="/root/wwy-forge" if kind=="webui" else "/opt/comfy"
            meta=dict(active=False,port=0,root=root)
            with mock.patch.object(ct,"connect"),mock.patch.object(ct,"Forward"),mock.patch.object(ct,"remote") as remote, \
                 mock.patch.object(self.s,"wait"),mock.patch.object(cf,"bridge"), \
                 mock.patch.object(self.s,"inspect",side_effect=[meta,meta,dict(meta,active=True,port=8976)]):
                r=self.call("open",iid,kind=kind,flags=["--bogus"])
            self.assertTrue(r["launched"])
            self.assertTrue(r["app_ready"])
            call=next(c for c in remote.call_args_list if c.args[2]=="launch")
            self.assertEqual(call.kwargs["argv"],shlex.split(preview))
            self.assertEqual(call.kwargs["port"],8976)
            self.assertIn(flag,call.kwargs["argv"])
            self.assertNotIn("flags",call.kwargs)
            self.assertNotIn("--bogus",preview)

    def test_stale_transport_and_ready(self):
        t=self.s.tunnels["two"]=mock.Mock(kind="webui",port=7860)
        t.client.get_transport.return_value=None
        row=self.inventory()[1]
        self.assertFalse(row["connected"])
        self.assertIsNone(row["app_ready"])
        t.client.get_transport.return_value=mock.Mock()
        with mock.patch.object(ct,"remote",return_value=dict(ready=False)):
            row=self.inventory()[1]
            self.assertTrue(row["connected"])
            self.assertFalse(row["app_ready"])
            self.assertFalse(self.s.request("browser",dict(iid="two"))["ok"])
            self.owner.open_url.assert_not_called()
        with mock.patch.object(ct,"remote",return_value=dict(ready=True)):
            self.assertTrue(self.inventory()[1]["app_ready"])
        self.assertFalse(self.inventory()[0]["app_ready"])

    def test_snapshot_requires_shutdown(self):
        self.assertFalse(self.s.request("snapshot",dict(iid="two"))["ok"])
        self.rows[1]["status"]="shutdown_backing_up"
        self.assertFalse(self.s.request("snapshot",dict(iid="two"))["ok"])
        self.s.api.call.assert_not_called()
        self.rows[1]["status"]="shutdown"
        self.call("snapshot","two",image_name="Custom Neo")
        self.s.api.call.assert_called_once_with("instance/saveimage",dict(id="two",image_name="Custom Neo"))

    def test_unknown_op_no_request(self):
        self.s.api=None
        self.assertEqual(self.s.request("oops",{}),dict(ok=False,error="未知操作: oops"))


class LocalRegressions(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()   # CI 的临时目录是 8.3 短路径，worker 会解析成长路径

    def test_neo_outputs_sync(self):
        root=self.root
        (root/"outputs").mkdir()
        (root/"modules").mkdir()
        (root/"modules/paths_internal.py").write_text('default_output_dir = os.path.join(data_path, "output")')
        (root/"backend").mkdir()
        (root/"backend/args.py").write_text('parser.add_argument("--reserve-vram")')
        (root/"launch.py").touch()
        source=root/"output/txt2img-images/sample.png"
        source.parent.mkdir(parents=True)
        source.write_bytes(os.urandom(200))
        os.utime(source,(time.time()-6,)*2)
        with mock.patch.object(worker,"probe",return_value=False):
            meta=worker.discover(dict(kind="webui", root=str(root)))
        self.assertEqual(meta["webui_branch"],"neo2")
        job=mock.Mock()
        files=cf.Files(job,mock.MagicMock(),str(root),"webui",meta["paths"])
        files.call=lambda op,**kw:worker.run(dict(op=op,**kw))
        def pull(group,rel,folder,**kw):
            shutil.copyfile(Path(files.directory(group))/rel,folder/kw["filename"])
        files.pull=pull
        dest=root/"cache"
        self.assertEqual(files.sync_outputs(dest)["copied"],1)
        self.assertEqual(files.sync_outputs(dest)["copied"],0)
        self.assertEqual(source.read_bytes(),(dest/"txt2img-images/sample.png").read_bytes())
        (root/"modules/paths_internal.py").unlink()
        (root/"backend/args.py").write_text('parser.add_argument("--always-low-vram")')
        self.assertEqual(worker.forge_paths(root),("neo",str(root/"outputs")))
        (root/"config.json").write_text(json.dumps(dict(outdir_samples="generated")))
        self.assertEqual(worker.forge_paths(root)[1],str(root/"generated"))

    def test_venv_isolated(self):
        py=self.root/"venv/Scripts/python.exe"
        py.parent.mkdir(parents=True)
        py.touch()
        config=self.root/"venv/pyvenv.cfg"
        config.write_text("home = C:/original")
        self.assertFalse(cm.sync_venv_pyvenv_cfg(str(self.root),str(py)))
        self.assertEqual(config.read_text(),"home = C:/original")
        with mock.patch.dict(os.environ,SKIP_VENV="1",VENV_DIR="some-other-venv",UV_PYTHON="other",
                            PYTHONHOME="other",PYTHON="other",VIRTUAL_ENV="other"), \
             mock.patch.object(cm,"detect_bundled_python",return_value=str(self.root/"python/python.exe")), \
             mock.patch.object(cm,"venv_is_usable",return_value=True), \
             mock.patch.object(cm,"torch_compat_overrides",return_value={}), \
             mock.patch("mirror_manager.resolve_mode",return_value=False):
            env=cm.build_subprocess_env(dict(cm.DEFAULT_CONFIG),str(self.root))
        self.assertEqual(env["VENV_DIR"],"venv")
        self.assertNotIn("SKIP_VENV",env)
        self.assertNotIn("UV_PYTHON",env)
        self.assertNotIn("VIRTUAL_ENV",env)
        self.assertNotIn("PYTHONHOME",env)

    def test_spare_channel_saves_the_open_round_trip(self):
        """请求走完后台预开一条通道，下一个请求直接用；预开的失效时读请求换新通道重发，POST 不重发。"""
        posts=[]
        class HTTP(http.server.BaseHTTPRequestHandler):
            protocol_version="HTTP/1.1"
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length","4")
                self.end_headers()
                self.wfile.write(b"page")
            def do_POST(self):
                posts.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.send_header("Content-Length","2")
                self.end_headers()
                self.wfile.write(b"ok")
            def log_message(self,*args):pass
        with http.server.ThreadingHTTPServer(("127.0.0.1",0),HTTP) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            client=mock.Mock()
            tr=client.get_transport.return_value
            tr.is_active.return_value=True
            opened=[]
            def open_channel(typ,dest,*a,**kw):
                opened.append(socket.create_connection(dest))
                return opened[-1]
            tr.open_channel.side_effect=open_channel
            tunnel=ct.Forward(client,server.server_port)
            def ready():
                end=time.monotonic()+3
                while time.monotonic()<end:
                    with tunnel._web_lock:
                        if any(tunnel._spares) and not any(tunnel._filling):
                            return next(x for x in tunnel._spares if x)[0]
                    time.sleep(.02)
                self.fail("没有预开通道")
            try:
                with ct.requests.Session() as session:
                    session.trust_env=False
                    self.assertEqual(session.get(tunnel.url,timeout=8).content,b"page")
                    first=ready()
                    self.assertEqual(len(opened),2)                      # 请求用的一条 + 预开的一条
                    self.assertEqual(session.post(tunnel.url,data=b"x",timeout=8).content,b"ok")
                    second=ready()
                    self.assertEqual(len(opened),3)                      # 这次没有现开，用的是预开的那条
                    self.assertIsNot(first,second)
                    second.shutdown(socket.SHUT_RDWR)                    # 预开的通道被云端关了
                    self.assertEqual(session.get(tunnel.url,timeout=8).content,b"page")   # 读请求：换新通道重发
                    ready().shutdown(socket.SHUT_RDWR)
                    self.assertEqual(session.post(tunnel.url,data=b"y",timeout=8).status_code,503)   # POST 不重发
                    self.assertEqual(posts,[b"x"])
                    self.assertEqual(session.post(tunnel.url,data=b"z",timeout=8).content,b"ok")     # 之后照常
                spare=ready()
                tunnel.close()
                self.assertEqual(spare.fileno(),-1)                      # 关通道时预开的也收掉
            finally:
                tunnel.close()
                server.shutdown()

    def test_http_transfer_and_upgrade(self):
        received=[]
        class HTTP(http.server.BaseHTTPRequestHandler):
            protocol_version="HTTP/1.1"
            def do_POST(self):
                buf=self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.headers["Connection"],hashlib.sha256(buf).digest()))
                self.send_response(200)
                self.send_header("Content-Length","2")
                self.end_headers()
                self.wfile.write(b"ok")
            def log_message(self,*args):pass
        with http.server.ThreadingHTTPServer(("127.0.0.1",0),HTTP) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            client=mock.Mock()
            tr=client.get_transport.return_value
            tr.open_channel.side_effect=lambda typ,dest,*a,**kw:socket.create_connection(dest)
            spare=mock.patch.object(ct.Forward,"SPARE",0)      # 这里数的是「每个请求一条通道」，不算预开的
            spare.start()
            self.addCleanup(spare.stop)
            tunnel=ct.Forward(client,server.server_port)
            try:
                data=os.urandom(600000)
                with ct.requests.Session() as session:
                    session.trust_env=False
                    for _ in range(3):
                        self.assertEqual(session.post(tunnel.url,data=data,timeout=8).content,b"ok")
                self.assertEqual(received,[("close",hashlib.sha256(data).digest())]*3)
                self.assertEqual(tr.open_channel.call_count,3)
            finally:
                tunnel.close()
                server.shutdown()
        raw=b"GET /ws HTTP/1.1\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
        sock=mock.Mock()
        sock.recv.side_effect=[raw[:10],raw[10:]]
        self.assertEqual(ct._first_request(sock),raw)

    def test_split_http_response_with_continue(self):
        interim = b"HTTP/1.1 100 Continue\r\n\r\n"
        pending, first = ct._response_chunk(bytearray(), interim + b"HTTP/1.1 200 OK\r\nCon")
        self.assertEqual(first, interim)
        pending, rest = ct._response_chunk(pending, b"nection: keep-alive\r\n\r\npayload")
        self.assertIsNone(pending)
        self.assertEqual(rest, b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\npayload")

    def test_worker_correct_venv_and_no_cross_contamination(self):
        for venv in ("venv","venv-wwy"):
            folder=self.root/venv/"bin"
            folder.mkdir(parents=True)
            (folder/"python").touch()
        (self.root/".wwy-ready").touch()
        with mock.patch.object(worker,"FORGE",self.root),mock.patch.object(worker,"LOG",self.root/"log"), \
             mock.patch.object(worker,"FORGE_LOCK",self.root/"lock"),mock.patch.object(worker,"_try_forge_lock",return_value=True), \
             mock.patch.object(worker,"probe",return_value=False), \
             mock.patch.object(worker.subprocess,"Popen") as pop, mock.patch.dict(os.environ,COMMANDLINE_ARGS="--share"):
            for kind in ("webui","comfy"):
                args=cc.argv(dict(kind=kind,port=8881,config=dict(vram_mode="low")))
                worker.launch(dict(kind=kind,root=str(self.root),port=8881,argv=args))
                cmd=pop.call_args.args[0]
                self.assertEqual(cmd.count("--port"),1)
                self.assertIn("--lowvram",cmd)
                self.assertNotIn("COMMANDLINE_ARGS",pop.call_args.kwargs["env"])
                if kind=="webui":
                    self.assertIn(str(self.root/"venv-wwy/bin/python"),cmd)
                    self.assertNotIn(str(self.root/"venv/bin/python"),cmd)
                    self.assertIn("launch.py",cmd)
                else:
                    self.assertIn("main.py",cmd)
