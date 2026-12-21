"""
仙宫云传输的几处改进：小文件多路、训练集打包上传、同步按大小分连接、魔搭中转预检、没起名的镜像记住类型。
离线测试，不连仙宫云 / 魔搭。
"""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_detectors, cloud_mirror
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
import cloud_files as cf
import cloud_queue as cq
import cloud_relay as cr
import cloud_worker as worker
from cloud_transport import CloudError
from launcher_api import cloud

MIB = 1 << 20


class PureTests(unittest.TestCase):
    def test_block_for_small_files_use_all_connections(self):
        self.assertEqual(cf.block_for(200 * MIB, 12), 8 * MIB)          # 大文件照旧 8 MiB
        b = cf.block_for(2 * MIB, 8)                                      # 2 MB 的图：8 路
        self.assertEqual(b, 256 << 10)
        self.assertEqual(-(-2 * MIB // b), 8)
        b = cf.block_for(46 * MIB, 12)                                    # 46 MB 的 LoRA：12 路
        self.assertEqual(-(-46 * MIB // b), 12)
        self.assertEqual(b % (64 << 10), 0)
        self.assertEqual(cf.block_for(10 << 10, 12), cf.MIN_BLOCK)        # 太小的不切碎
        self.assertEqual(cf.block_for(16 * MIB, 1), 8 * MIB)

    def test_bundles(self):
        big = cf.BUNDLE_FILE_MAX + 1
        groups = cf.bundles([("a", 1), ("b", big), ("c", 2), ("d", 3)])
        self.assertEqual(groups, [["b"], ["a", "c", "d"]])
        with mock.patch.object(cf, "BUNDLE_MAX", 5):
            self.assertEqual(cf.bundles([("a", 3), ("b", 3), ("c", 2)]), [["a"], ["b", "c"]])

    def test_sync_lanes_by_size(self):
        sizes = [46 * MIB] + [2 * MIB] * 7
        self.assertGreaterEqual(cf.sync_lanes(46 * MIB, sizes, 8), 6)     # 以前只有 8 // 8 = 1 路
        self.assertEqual(cf.sync_lanes(2 * MIB, sizes, 8), 1)
        self.assertEqual(cf.sync_lanes(5, [5], 8), 8)


class UnpackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.target = self.dir/"datasets"/"WWY"

    def make(self, files):
        import zipfile
        stage = self.dir/".wwy-upload-x.zip"
        listing = []
        with zipfile.ZipFile(stage, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
                listing.append([name, len(data), hashlib.sha256(data).hexdigest()])
        return stage, listing

    def test_unpack_skip_same_and_keep_different(self):
        self.target.mkdir(parents=True)
        (self.target/"same.png").write_bytes(b"same")
        (self.target/"diff.png").write_bytes(b"old!")
        stage, listing = self.make({"a.png": b"aaa", "a.txt": b"tag", "same.png": b"same", "diff.png": b"new!"})
        r = worker.run(dict(op="unpack_files", stage=str(stage), dir=str(self.target), files=listing))
        self.assertEqual(sorted(r["saved"]), ["a.png", "a.txt"])
        self.assertEqual(r["skipped"], ["same.png"])
        self.assertEqual(r["conflicts"], ["diff.png"])
        self.assertEqual((self.target/"diff.png").read_bytes(), b"old!")
        self.assertFalse(stage.exists())
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), ["a.png", "a.txt", "diff.png", "same.png"])

    def test_unpack_rejects_unlisted_or_unsafe(self):
        stage, listing = self.make({"a.png": b"aaa"})
        with self.assertRaises(ValueError):
            worker.run(dict(op="unpack_files", stage=str(stage), dir=str(self.target), files=[]))
        stage, listing = self.make({"a.png": b"aaa"})
        bad = [["../a.png", 3, listing[0][2]]]
        with self.assertRaises(ValueError):
            worker.run(dict(op="unpack_files", stage=str(stage), dir=str(self.target), files=bad))
        stage, listing = self.make({"a.png": b"aaa"})
        listing[0][2] = "0" * 64
        r = None
        with self.assertRaises(ValueError):
            r = worker.run(dict(op="unpack_files", stage=str(stage), dir=str(self.target), files=listing))
        self.assertIsNone(r)
        self.assertFalse((self.target/"a.png").exists())


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.owner = mock.Mock(cfg={})
        self.s = cloud.Session(self.owner, self.tmp/"cloud")


class BundleUploadTests(Offline):
    def test_upload_bundle_end_to_end(self):
        root = self.tmp/"server"
        src = self.tmp/"local"
        src.mkdir()
        paths = []
        for i in range(5):
            p = src/f"{i:02d}.png"
            p.write_bytes(bytes([i]) * (400 << 10))
            paths.append(p)
            t = src/f"{i:02d}.txt"
            t.write_text("1girl", encoding="utf8")
            paths.append(t)
        writes = []

        class Stream:
            def __init__(self, path, mode): self.f = open(path, mode)
            def __enter__(self): return self
            def __exit__(self, *a): self.f.close()
            def set_pipelined(self, flag): pass
            def seek(self, n): self.f.seek(n)
            def write(self, b):
                writes.append(self.f.tell())
                self.f.write(b)

        dials = []

        def connect():
            dials.append(1)
            ssh = mock.MagicMock()
            ssh.open_sftp.return_value.__enter__.return_value.open.side_effect = Stream
            return ssh

        f = cf.Files(self.s, mock.Mock(), root.as_posix(), "trainer", connect=connect, connections=8)
        f.call = lambda op, **kw: worker.run(dict(op=op, **kw))
        result = f.upload_bundle(paths, "input")
        target = root/"datasets"/"WWY"
        self.assertEqual(len(result["saved"]), 10)
        for p in paths:
            self.assertEqual((target/p.name).read_bytes(), p.read_bytes())
        self.assertEqual(len(dials), 8)                                  # 一个包、8 路一起传
        self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".wwy")], [])
        again = f.upload_bundle(paths, "input")                          # 再传一次：全部跳过
        self.assertEqual(len(again["skipped"]), 10)

    def test_upload_bundle_rejects_duplicate_names(self):
        a, b = self.tmp/"a", self.tmp/"b"
        a.mkdir(); b.mkdir()
        (a/"x.png").write_bytes(b"1")
        (b/"x.png").write_bytes(b"2")
        f = cf.Files(self.s, mock.Mock(), "/srv", "comfy", connect=mock.Mock())
        with self.assertRaises(CloudError):
            f.upload_bundle([a/"x.png", b/"x.png"], "input")

    def test_queue_groups_dataset_but_not_models(self):
        src = self.tmp/"local"
        src.mkdir()
        imgs = []
        for i in range(31):
            p = src/f"{i}.png"
            p.write_bytes(b"x" * 10)
            imgs.append(str(p))
        big = src/"big.png"
        big.write_bytes(b"x" * 100)
        with mock.patch.object(cf, "BUNDLE_FILE_MAX", 50):
            rows = list(cq.describe(self.s, "upload", dict(iid="a", paths=imgs + [str(big)], role="input"), "trainer"))
        self.assertEqual(len(rows), 2)
        bundle = next(r for r in rows if r["_args"].get("bundle"))
        self.assertEqual(len(bundle["_args"]["paths"]), 31)
        self.assertIn("31 个文件", bundle["name"])
        self.assertEqual(bundle["size"], 310)
        loras = []
        for i in range(3):
            p = src/f"{i}.safetensors"
            p.write_bytes(b"x" * 10)
            loras.append(str(p))
        rows = list(cq.describe(self.s, "upload", dict(iid="a", paths=loras, role="LoRA"), "comfy"))
        self.assertEqual(len(rows), 3)
        self.assertFalse(any(r["_args"].get("bundle") for r in rows))


class RelayUsableTests(unittest.TestCase):
    def setUp(self):
        cr._usable.clear()

    def test_no_ticket_means_skip_and_is_cached(self):
        with mock.patch.object(cr, "_ticket", side_effect=CloudError("魔搭没有返回可安全使用的临时下载地址")) as t:
            self.assertFalse(cr.usable("tok", "me"))
            self.assertFalse(cr.usable("tok", "me"))
        self.assertEqual(t.call_count, 1)

    def test_network_error_not_cached(self):
        with mock.patch.object(cr, "_ticket", side_effect=OSError("down")) as t:
            self.assertFalse(cr.usable("tok", "me"))
            self.assertFalse(cr.usable("tok", "me"))
        self.assertEqual(t.call_count, 2)

    def test_redirect_ok(self):
        with mock.patch.object(cr, "_ticket", return_value="https://x.oss.aliyuncs.com/a"):
            self.assertTrue(cr.usable("tok", "me"))
        self.assertFalse(cr.usable("", "me"))

    def test_modelscope_raises_before_upload(self):
        with mock.patch.object(cr, "usable", return_value=False), mock.patch.object(cr, "_account") as acc:
            with self.assertRaises(CloudError) as cm:
                cr.modelscope("p", "tok", "me", lambda u: None, lambda t: None)
        self.assertEqual(str(cm.exception), cr.NO_TICKET)
        acc.assert_not_called()


class ImageKindTests(Offline):
    def test_learned_kind_for_unnamed_image(self):
        self.s.api = mock.Mock(token="t")
        self.s.remember = True
        self.s.images = [dict(id="adf6f508-xx", name="adf6f508-xx", original_owner=True)]
        self.assertEqual(self.s.public_images()[0]["hint"], "")
        self.assertTrue(self.s.public_images()[0]["unnamed"])
        with self.s._lock:
            self.s.learn_image("adf6f508-xx", "comfy")
            self.s.learn_image(cloud.TRAINER, "comfy")        # 固定镜像不记
            self.s.learn_image("other", "other_trainer")      # 只记 WebUI / ComfyUI
        self.assertEqual(self.s.image_kinds, {"adf6f508-xx": "comfy"})
        self.assertEqual(self.s.public_images()[0]["hint"], "comfy")


class SymlinkModelTests(unittest.TestCase):
    """仙宫云把模型存成指向 /.xgcos/.links/ 的符号链接：模型列表、模型详情都要认"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.store, self.models = base/"store", base/"models"
        (self.models/"Lora").mkdir(parents=True)
        self.store.mkdir()
        blob = self.store/"abc.safetensors"
        blob.write_bytes(b"x" * 10)
        try:
            (self.models/"Lora"/"a.safetensors").symlink_to(blob)
            (self.models/"Lora"/"broken.safetensors").symlink_to(self.store/"gone.safetensors")
        except OSError:
            self.skipTest("这台机器不能建符号链接")
        (self.models/"Lora"/"real.safetensors").write_bytes(b"y" * 3)

    def tearDown(self):
        self.tmp.cleanup()

    def names(self, **extra):
        r = worker.run(dict(op="list", dir=str(self.models), ext=[".safetensors"], limit=100, **extra))
        return sorted(rel for _, rel, _ in r["files"])

    def test_list_includes_symlinked_models_only_when_asked(self):
        self.assertEqual(self.names(), ["Lora/real.safetensors"])
        self.assertEqual(self.names(links=True), ["Lora/a.safetensors", "Lora/real.safetensors"])

    def test_model_detail_follows_link(self):
        r = worker.run(dict(op="model", dir=str(self.models), rel="Lora/a.safetensors", digest=True))
        self.assertEqual(r["digest"], hashlib.sha256(b"x" * 10).hexdigest())
        with self.assertRaises(ValueError):
            worker.run(dict(op="model", dir=str(self.models), rel="../store/abc.safetensors", digest=True))


if __name__ == "__main__":
    unittest.main()
