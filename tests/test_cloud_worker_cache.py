"""Worker integrity and at-most-once dispatch, without SSH or an account."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_detectors, cloud_mirror, cloud_relay
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
import cloud_transport as ct


class WorkerCache(unittest.TestCase):
    def setUp(self):
        self.client = mock.MagicMock()
        self.client._wwy_worker = ct.Worker()
        self.sftp = self.client.open_sftp.return_value.__enter__.return_value
        self.upload = self.sftp.open.return_value.__enter__.return_value.write

    def test_worker_bytes_match_full_hash_and_hot_call_needs_no_sftp(self):
        source = Path(ct.__file__).with_name("cloud_worker.py").read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        dest = "/root/.wwy/worker-" + digest[:12] + ".py"
        with mock.patch.object(ct, "_invoke", return_value={}) as invoke:
            for op in ("plugins", "list"):
                ct.remote(self.client, None, op)
        self.client.open_sftp.assert_called_once()
        self.upload.assert_called_once_with(source)
        self.sftp.posix_rename.assert_called_once_with(mock.ANY, dest)
        self.sftp.stat.assert_not_called()
        for call in invoke.call_args_list:
            command = call.args[1]
            self.assertIn("sha256sum " + dest, command)
            self.assertIn(digest, command)
            self.assertNotIn("def performance()", command)

    def test_two_channels_report_same_corruption_only_one_repair(self):
        barrier = threading.Barrier(2, timeout=5)
        def invoke(client, command, report, op, kwargs):
            if client._wwy_worker.revision == 1:
                barrier.wait()
                return ct._MISSING
            return op
        with mock.patch.object(ct, "_invoke", side_effect=invoke), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(ct.remote, self.client, None, op) for op in ("plugins", "perf")]
            self.assertEqual([f.result(8) for f in futures], ["plugins", "perf"])
        self.assertEqual(self.upload.call_count, 2)

    def test_json_null_is_a_result_not_a_request_to_replay_a_mutation(self):
        channel = self.client.get_transport.return_value.open_session.return_value
        channel.makefile.return_value.readline.return_value = b'{"result":null}'
        self.assertIsNone(ct.remote(self.client, None, "plugin"))
        channel.sendall.assert_called_once()
        self.upload.assert_called_once()

    def test_only_failure_before_stdin_is_known_to_be_unsent(self):
        channel = self.client.get_transport.return_value.open_session.return_value
        channel.exec_command.side_effect = EOFError
        with self.assertRaises(ct.ChannelFailure):
            ct.remote(self.client, None, "plugin_move")
        channel.sendall.assert_not_called()
        channel.exec_command.side_effect = None
        channel.sendall.side_effect = EOFError
        with self.assertRaises(EOFError):
            ct.remote(self.client, None, "plugin_move")
        channel.sendall.assert_called_once()
