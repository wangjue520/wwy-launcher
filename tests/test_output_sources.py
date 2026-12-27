"""训练器输出分组、左侧来源的移除 / 记名、LoRA 放进模型库。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import output_index as oi
import output_sources as osrc
from launcher_api import outputs


def _rows(names, base="D:\\o\\run"):
    out = []
    for i, n in enumerate(names, 1):
        p = os.path.join(base, *n.split("/"))
        out.append(dict(id=i, path=p, name=os.path.basename(p), kind=oi.kind_of(p), size=10, mtime=i))
    return out


ORIG_TARGET = outputs._lora_target

class Grouping(unittest.TestCase):
    def test_epochs_final_and_leftovers(self):
        run, = osrc.group_runs(_rows([
            "a-000001.safetensors", "a-000002.safetensors", "a.safetensors",
            "sample/a_e000000_00_20261222231904_42.png", "sample/a_e000001_00_20261222231904_42.png",
            "sample/a_e000001_01_20261222231904_42.png", "sample/a_e000002_00_20261222231904_42.png",
            "sample/a_e000003_00_20261222231904_42.png"]))
        self.assertEqual([(x["by"], x["n"], x["images"]) for x in run["loras"]],
                         [("final", 0, [8]), ("epoch", 2, [7]), ("epoch", 1, [5, 6])])
        self.assertEqual(run["others"], [4])

    def test_picture_arrives_before_its_lora(self):
        """训练中：第 2 轮的图先到、LoRA 还在传，不能把图挂到别的轮上"""
        run, = osrc.group_runs(_rows(["a-000001.safetensors", "sample/a_e000002_00_20261222231904_42.png"]))
        self.assertEqual(run["loras"][0]["images"], [])
        self.assertEqual(run["others"], [2])

    def test_steps_moss_and_comfy_copy(self):
        run, = osrc.group_runs(_rows([
            "m-step00000500.safetensors", "sample/m_000500_00_20261222231904_42.png",
            "m-000004.safetensors", "m-000004_comfy.safetensors", "samples/epoch-000004.png"]))
        got = {(x["by"], x["n"], x["comfy"]): x["images"] for x in run["loras"]}
        self.assertEqual(got, {("step", 500, False): [2], ("epoch", 4, False): [5], ("epoch", 4, True): [5]})

    def test_names_with_digits_are_not_epochs(self):
        self.assertEqual(osrc.lora_key("style_v000003.safetensors")[1], "final")
        self.assertEqual(osrc.image_key("hero_e2_shot.png"), (None, "", 0))
        self.assertEqual(osrc.image_key("cat_e000001_v2_e000003_00_20261223083000_1.png"), ("cat_e000001_v2", "epoch", 3))

    def test_two_names_in_one_folder(self):
        run, = osrc.group_runs(_rows(["a-000003.safetensors", "b-000003.safetensors", "sample/a_e000003_00_20261223083000_1.png",
                                      "sample/b_e000003_00_20261223083100_2.png"]))
        self.assertEqual({x["name"][0]: x["images"] for x in run["loras"]}, {"a": [3], "b": [4]})

    def test_sync_copy_suffix(self):
        run, = osrc.group_runs(_rows(["a-000003.safetensors", "a-000003_0123456789.safetensors", "b_0123456789.safetensors"]))
        self.assertEqual({x["name"]: (x["base"], x["by"], x["n"]) for x in run["loras"]},
                         {"a-000003.safetensors": ("a", "epoch", 3), "a-000003_0123456789.safetensors": ("a", "epoch", 3),
                          "b_0123456789.safetensors": ("b_0123456789", "final", 0)})

    def test_final_waits_for_its_own_picture(self):
        """同步到一半：成品（第 5 轮）到了，第 3 轮的图到了、LoRA 没到，不能把第 3 轮的图给成品"""
        rows = _rows(["a-000001.safetensors", "a-000002.safetensors", "a.safetensors", "sample/a_e000003_00_20261223083000_1.png"])
        for r, t in zip(rows, (100, 200, 500, 300)):
            r["mtime"] = t
        self.assertEqual(osrc.group_runs(rows)[0]["loras"][0]["images"], [])
        rows += [dict(rows[3], id=5, name="a_e000005_00_20261223083000_1.png", mtime=495)]
        self.assertEqual(osrc.group_runs(rows)[0]["loras"][0]["images"], [5])

    def test_filter_does_not_change_pairs(self):
        rows = _rows(["a-000001.safetensors", "a-000002.safetensors", "a.safetensors", "sample/a_e000001_00_20261223083000_1.png",
                      "sample/a_e000003_00_20261223083000_1.png"])
        run, = osrc.only_shown(osrc.group_runs(rows), {3, 4})
        self.assertEqual(([x["images"] for x in run["loras"]], run["others"]), ([[]], [4]))

    def test_two_runs_stay_apart(self):
        runs = osrc.group_runs(_rows(["a.safetensors"], "D:\\o\\r1") + _rows(["b.safetensors", "c.png"], "D:\\o\\r2"))
        self.assertEqual([r["name"] for r in runs], ["r2", "r1"])


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "d", "s.json")

    def test_hide_restore_and_names_survive_restart(self):
        s = osrc.Sources(self.path)
        s.remember({"xgc:a": {"name": "训练", "kind": "trainer"}})
        s.remember({"xgc:a": {"name": "", "kind": ""}})      # 没读到名字时别把旧的抹掉
        s.hide("xgc:a")
        s.hide("xgc:a")
        s = osrc.Sources(self.path)
        self.assertEqual(s.known("xgc:a"), {"name": "训练", "kind": "trainer"})
        self.assertEqual(s.hidden(), {"xgc:a"})
        s.restore_all()
        self.assertEqual(osrc.Sources(self.path).hidden(), set())

    def test_broken_file(self):
        os.makedirs(os.path.dirname(self.path))
        Path(self.path).write_text('{"known": 3, "hidden": {"a": 1}}', encoding="utf-8")
        self.assertEqual(osrc.Sources(self.path).hidden(), set())


class Api(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, value in (("DB_PATH", str(self.root/"i.db")), ("DATA_DIR", tmp.name), ("THUMB_DIR", str(self.root/"t"))):
            p = mock.patch.object(oi, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.idx = oi.OutputIndex()
        self.addCleanup(lambda: self.idx.db.close())
        self.lib = self.root/"lib"
        p = mock.patch.object(outputs.ml, "detect_kind", lambda p: "lora")
        self.kind = p
        p.start()
        self.addCleanup(mock.patch.stopall)
        self.me = mock.Mock(_out_index=self.idx, _out_sources=osrc.Sources(str(self.root/"s.json")), _xgc=None)
        for target, value in (("_outidx", lambda s: self.idx), ("_lora_target", lambda s: (str(self.lib), "共享模型库"))):
            p = mock.patch.object(outputs, target, value)
            p.start()
            self.addCleanup(p.stop)

    def scan(self):
        self.idx.scan([("xgc:t", [str(self.root/"run")])])
        return {r["name"]: r["id"] for r in self.idx.rows({})}

    def put(self, rel, data):
        p = self.root/"run"/rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def test_one_lora_with_its_picture(self):
        self.put("r/a-000001.safetensors", b"one")
        self.put("r/a-000002.safetensors", b"two")
        self.put("r/sample/a_e000002_00_20261222231904_42.png", b"pic")
        ids = self.scan()
        r = outputs._api_outputs_to_library(self.me, ids["a-000002.safetensors"])
        self.assertTrue(r["ok"], r)
        self.assertEqual(sorted(p.name for p in self.lib.iterdir()), ["a-000002.preview.png", "a-000002.safetensors"])
        self.assertTrue(outputs._api_outputs_to_library(self.me, ids["a-000002.safetensors"])["existed"])
        self.assertFalse(outputs._api_outputs_to_library(self.me, ids["a_e000002_00_20261222231904_42.png"])["ok"])

    def test_same_name_other_content_is_kept(self):
        self.put("r/a.safetensors", b"new one")
        self.lib.mkdir()
        (self.lib/"a.safetensors").write_bytes(b"old")
        self.assertTrue(outputs._api_outputs_to_library(self.me, self.scan()["a.safetensors"])["ok"])
        self.assertEqual((self.lib/"a.safetensors").read_bytes(), b"old")
        self.assertEqual((self.lib/"a_1.safetensors").read_bytes(), b"new one")

    def test_same_name_and_size_but_retrained(self):
        """同名、同大小、重新练过：不能当成已经在模型库里"""
        self.put("r1/a.safetensors", b"A" * 200000)
        self.put("r2/a.safetensors", b"B" * 200000)
        self.scan()
        ids = [r["id"] for r in sorted(self.idx.rows({}), key=lambda r: r["path"])]
        self.assertTrue(outputs._api_outputs_to_library(self.me, ids[0])["ok"])
        got = {lo["id"]: lo["in_library"] for run in outputs._api_outputs_runs(self.me, {"iid": "xgc:t"})["runs"] for lo in run["loras"]}
        self.assertEqual(got, {ids[0]: True, ids[1]: False})
        self.assertFalse(outputs._api_outputs_to_library(self.me, ids[1]).get("existed"))
        got = [lo["in_library"] for run in outputs._api_outputs_runs(self.me, {"iid": "xgc:t"})["runs"] for lo in run["loras"]]
        self.assertEqual(got, [True, True])         # 存成 a_1 了也认得出来

    def test_two_clicks_and_foreign_part(self):
        self.put("r1/a.safetensors", b"A" * 9000)
        self.put("r2/a.safetensors", b"B" * 9000)
        self.scan()
        self.lib.mkdir()
        (self.lib/"a.safetensors.part").write_bytes(b"half")        # 别的下载留下的断点
        out = []
        ts = [threading.Thread(target=lambda i=r["id"]: out.append(outputs._api_outputs_to_library(self.me, i))) for r in self.idx.rows({})]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertTrue(all(r["ok"] for r in out), out)
        self.assertEqual({p.read_bytes()[:1] for p in self.lib.glob("*.safetensors")}, {b"A", b"B"})
        self.assertEqual((self.lib/"a.safetensors.part").read_bytes(), b"half")
        self.assertEqual(len(list(self.lib.iterdir())), 3)

    def test_nowhere_to_put_makes_no_folder(self):
        """没有实例也没有模型库：不自己新建，告诉用户 LoRA 在哪"""
        self.put("r/a.safetensors", b"x")
        i = self.scan()["a.safetensors"]
        before = sorted(p.name for p in self.root.iterdir())
        with mock.patch.object(outputs, "_lora_target", lambda me: ("", "当前实例")):
            r = outputs._api_outputs_to_library(self.me, i)
        self.assertFalse(r["ok"])
        self.assertIn(str(self.root/"run"/"r"), r["error"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)

    def test_no_library_uses_the_current_instance(self):
        """没开模型库、或者库文件夹不在了：放进当前 WebUI / ComfyUI 的 LoRA 文件夹，不新建模型库"""
        self.put("r/a.safetensors", b"x")
        i = self.scan()["a.safetensors"]
        gone = self.root/"没了的库"
        for n, (sub, cfg) in enumerate((("webui/models/Lora", {}), ("comfy/ComfyUI/models/loras", {"model_library_enabled": False}),
                                        ("webui2/models/Lora", {"model_library_enabled": True, "model_library_path": str(gone)}))):
            self.me.cfg = dict(cfg)
            with mock.patch.object(outputs, "_lora_target", ORIG_TARGET), \
                    mock.patch.object(outputs.api_library.ml, "instance_model_dirs", lambda *a: {"loras": str(self.root/sub)}), \
                    mock.patch.object(outputs.cm, "active_instance", lambda cfg: {"name": "我的 WebUI"}):
                r = outputs._api_outputs_to_library(self.me, i)
            self.assertTrue(r["ok"], r)
            self.assertIn("我的 WebUI", r["text"])
            self.assertEqual((self.root/sub/"a.safetensors").read_bytes(), b"x")
        self.assertFalse(gone.exists())

    def test_checkpoint_is_not_a_lora(self):
        self.put("r/a.safetensors", b"x")
        i = self.scan()["a.safetensors"]
        for kind in ("full", "vae", None):
            with mock.patch.object(outputs.ml, "detect_kind", lambda p: kind):
                self.assertFalse(outputs._api_outputs_to_library(self.me, i)["ok"])

    def test_chosen_folder_keeps_local_pictures(self):
        """同步到本机 WebUI 的输出目录：同名但已经换成本机出的图，移除来源时不能删"""
        home = self.root/"app"
        rec = home/"launcher_data"/"cloud"/"outputs"/"t"/".synced"
        rec.mkdir(parents=True)
        for n, body in (("1.png", b"cloud1"), ("2.png", b"cloud2"), ("3.png", b"cloud3")):
            self.put("r/" + n, body)
            p = self.root/"run"/"r"/n
            (rec/(n + ".json")).write_text(json.dumps(dict(path=str(p), size=6, mtime=p.stat().st_mtime)) if n != "3.png" else "{}")
        (self.root/"run"/"r"/"2.png").write_bytes(b"local picture")
        self.scan()
        with mock.patch.object(outputs, "APP_DIR", str(home)), \
                mock.patch.object(outputs.ml, "send_to_trash", side_effect=lambda p: os.remove(p) or True):
            r = outputs._api_outputs_source_remove(self.me, "xgc:t", True)
        self.assertEqual((r["deleted"], r["kept"]), (1, 2))
        self.assertEqual(sorted(p.name for p in (self.root/"run"/"r").iterdir()), ["2.png", "3.png"])

    def test_nothing_is_deleted_when_the_list_cannot_be_saved(self):
        self.put("r/a.safetensors", b"x")
        self.scan()
        with mock.patch.object(outputs.ml, "send_to_trash") as trash, mock.patch.object(osrc.os, "replace", side_effect=OSError("满了")):
            self.assertFalse(outputs._api_outputs_source_remove(self.me, "xgc:t", True)["ok"])
            trash.assert_not_called()
        self.assertEqual(self.me._out_sources.hidden(), set())

    def test_old_index_rows_become_models(self):
        self.put("r/a.safetensors", b"x")
        self.scan()
        self.idx.db.execute("UPDATE outputs SET kind='other'")
        self.idx.db.commit()
        self.idx.db.close()
        self.idx = oi.OutputIndex()
        self.assertEqual(self.idx.model_sources(), {"xgc:t"})

    def test_remove_source_keeps_files_unless_asked(self):
        self.put("r/a.safetensors", b"x")
        self.scan()
        p = self.root/"run"/"r"/"a.safetensors"
        rec = self.root/"app"/"launcher_data"/"cloud"/"outputs"/"t"/".synced"
        rec.mkdir(parents=True)
        (rec/"a.json").write_text(json.dumps(dict(path=str(p), size=1, mtime=p.stat().st_mtime)), encoding="utf-8")
        self.patch_app = mock.patch.object(outputs, "APP_DIR", str(self.root/"app"))
        self.patch_app.start()
        self.addCleanup(self.patch_app.stop)
        with mock.patch.object(outputs.ml, "send_to_trash", side_effect=lambda p: os.remove(p) or True) as trash:
            self.assertTrue(outputs._api_outputs_source_remove(self.me, "xgc:t")["ok"])
            trash.assert_not_called()
            self.assertTrue(outputs._api_outputs_source_remove(self.me, "local1", True)["ok"])   # 本机实例从不删文件
            trash.assert_not_called()
            self.assertEqual(outputs._api_outputs_source_remove(self.me, "xgc:t", True)["deleted"], 1)
        self.assertEqual(self.idx.count(), 0)


if __name__ == "__main__":
    unittest.main()
