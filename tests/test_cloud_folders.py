"""Per-instance sync folder, and the platform's own OS / Jupyter pages."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_files as cf
import cloud_folders
import output_index as oi
from cloud_transport import CloudError
from launcher_api import cloud


class Folders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root/"cloud"
        self.mine = self.root/"webui"/"output"
        self.mine.mkdir(parents=True)
        self.remote = self.root/"remote"

    def picture(self, rel, data=b"cloud", base=None):
        path = (base or self.remote)/rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def files(self):
        files = cf.Files(mock.Mock(), mock.MagicMock(), "/root/app", "webui", {"output": "/root/app/output"})
        rows = [(time.time()-60, p.relative_to(self.remote).as_posix(), p.stat().st_size)
                for p in sorted(self.remote.rglob("*.png"))]
        files.call = lambda op, **kw: dict(files=[(1700000000, r, s) for _, r, s in rows], more=False)
        files.pull = lambda group, rel, folder, **kw: shutil.copyfile(self.remote/rel, folder/kw["filename"])
        return files

    def test_categories_kept_and_local_files_never_overwritten(self):
        rel = "txt2img-images/2026-12-18/00000-1.png"
        self.picture(rel)
        self.picture("img2img-images/2026-12-18/00001-2.png")
        local = self.picture(rel, b"local", self.mine)
        folder = cloud_folders.choose(self.home, "abc", str(self.mine))
        cache = cloud_folders.default(self.home, "abc")
        files = self.files()
        self.assertEqual(files.sync_outputs(cache, target=folder)["copied"], 2)
        self.assertEqual(files.sync_outputs(cache, target=folder)["copied"], 0)
        self.assertEqual(local.read_bytes(), b"local")
        self.assertTrue((self.mine/"img2img-images/2026-12-18/00001-2.png").is_file())
        self.assertEqual(len(list(local.parent.glob("00000-1_*.png"))), 1)
        self.assertFalse((self.mine/".synced").exists())
        # Back to the default: nothing already fetched is fetched twice.
        cloud_folders.choose(self.home, "abc", "")
        self.assertEqual(files.sync_outputs(cache, target="")["copied"], 0)

        with mock.patch.object(oi, "DATA_DIR", str(self.root)), mock.patch.object(oi, "DB_PATH", ":memory:"):
            index = oi.OutputIndex()
        self.addCleanup(index.db.close)
        sources = [("local", [str(self.mine)])]
        index.scan(sources)
        self.assertEqual(index.instance_counts(), {"local": 3})
        owned = cloud_folders.owned(self.home)
        self.assertEqual(index.scan(sources, owned=owned)["updated"], 2)
        self.assertEqual(index.instance_counts(), {"local": 1, "xgc:abc": 2})
        self.assertEqual(index.scan(sources, owned=owned)["updated"], 0)
        # A folder outside every local instance still shows its synced pictures.
        index.scan([], owned=owned)
        self.assertEqual(index.instance_counts(), {"xgc:abc": 2})

    def test_missing_folder_pauses_instead_of_recreating(self):
        self.picture("a.png")
        folder = cloud_folders.choose(self.home, "abc", str(self.mine))
        shutil.rmtree(self.mine)
        with self.assertRaisesRegex(CloudError, "同步文件夹不存在"):
            self.files().sync_outputs(cloud_folders.default(self.home, "abc"), target=folder)
        self.assertFalse(self.mine.exists())

    def test_bad_folders_refused_and_each_instance_is_separate(self):
        (self.home/"outputs").mkdir(parents=True)
        for bad in ("relative", str(self.root/"none"), self.root.anchor, str(self.home/"outputs"), str(self.home)):
            with self.assertRaises(CloudError, msg=bad):
                cloud_folders.choose(self.home, "abc", bad)
        cloud_folders.choose(self.home, "abc", str(self.mine))
        self.assertEqual(cloud_folders.chosen(self.home, "abc"), str(self.mine))
        self.assertEqual(cloud_folders.chosen(self.home, "other"), "")

    def test_request_without_login(self):
        session = cloud.Session(mock.Mock(), self.home)
        result = session.request("sync_folder", dict(iid="abc", folder=str(self.mine)))
        self.assertEqual(result, dict(ok=True, sync_folder=str(self.mine)))
        self.assertFalse(session.request("sync_folder", dict(iid="../x", folder=str(self.mine)))["ok"])
        self.assertFalse(session.request("sync_folder", dict(iid="abc", folder="nope"))["ok"])


class Pages(unittest.TestCase):
    def test_address(self):
        info = dict(status="running", jupyter_url="https://j.example/lab", jupyter_token="a b",
                    xgcos_url="os.example/?token=x", xgcos_token="y")
        self.assertEqual(cloud.page_url(info, "jupyter"), "https://j.example/lab?token=a+b")
        self.assertEqual(cloud.page_url(info, "xgcos"), "https://os.example/?token=x")
        for change, page in ((dict(status="shutdown"), "jupyter"), (dict(jupyter_url=""), "jupyter"),
                             (dict(jupyter_url="http://j.example"), "jupyter"), ({}, "ssh")):
            with self.assertRaises(CloudError):
                cloud.page_url(dict(info, **change), page)

    def test_opens_while_the_app_is_still_starting_without_leaking_the_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            owner = mock.Mock()
            session = cloud.Session(owner, Path(tmp))
            session.api = mock.Mock()
            session.api.instance.return_value = dict(id="abc", status="running", jupyter_url="https://j.example",
                                                     jupyter_token="secret")
            session._tasks["abc"] = session.background_task("open", "abc")
            result = session.request("instance_page", dict(iid="abc", page="jupyter"))
            self.assertEqual(result, dict(ok=True))
            owner.open_url.assert_called_once_with("https://j.example/?token=secret")


if __name__ == "__main__":
    unittest.main()
