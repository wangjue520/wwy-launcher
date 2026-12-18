"""A saturated SSH link must not be mistaken for a broken one (blank WebUI page)."""
import http.server
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_detectors, cloud_mirror, cloud_relay
cloud_detectors.FILES = []
cloud_mirror.KINDS = dict.fromkeys(cloud_mirror.KINDS, False)
from launcher_api import cloud
import cloud_transport as ct


class BusyLink(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = cloud.Session(mock.Mock(), Path(tmp.name))
        self.addCleanup(self.s.sync.stop)
        self.s.api = mock.Mock()
        self.info = dict(id="abc", name="n", status="running", image_id="img")
        self.s.api.instance.side_effect = lambda iid: dict(self.info)
        self.s.known["abc"] = dict(self.info, profile={}, hint="webui")
        self.clients = []

        def connect(info):
            client = mock.MagicMock()
            client._wwy_seen = None
            tr = client.get_transport.return_value
            tr.is_active.return_value = True
            tr.open_channel.side_effect = lambda typ, dest, *a, **kw: socket.create_connection(dest)
            self.clients.append(client)
            return client
        self.s._connect = connect

        class HTTP(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"page")

            def log_message(self, *args):
                pass
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        token = self.s._context.set(self.s.background_task("open", "abc"))
        client = self.s.links.acquire(self.info)
        self.tunnel = ct.Forward(client, web.server_port)
        self.tunnel.kind = "webui"
        self.s.tunnels["abc"] = self.tunnel
        self.s.links.promoted("abc", client)
        self.s._context.reset(token)
        self.addCleanup(lambda: self.s.links.forget("abc"))

    def page(self, url):
        with ct.requests.Session() as session:
            session.trust_env = False
            return session.get(url, timeout=8).content

    def test_probe_timeout_keeps_busy_tunnel(self):
        for error in (ct.ChannelFailure("slow"), TimeoutError()):
            self.clients[0]._wwy_seen = time.monotonic()
            with mock.patch.object(ct, "remote", side_effect=error):
                self.assertFalse(self.s.links.sample("abc")["ok"])
            self.assertIs(self.s.tunnels["abc"], self.tunnel)
        self.clients[0].close.assert_not_called()
        self.assertEqual(self.page(self.tunnel.url), b"page")
        # One for commands, one for the page: a loading page cannot starve the rest.
        self.assertEqual(len(self.clients), 2)
        self.clients[0].get_transport.return_value.open_channel.assert_not_called()
        side = ct.Forward(self.clients[0], self.tunnel.port, own_link=False)
        self.addCleanup(side.retire)
        self.assertEqual(self.page(side.url), b"page")
        self.assertEqual(len(self.clients), 2)

    def test_page_shares_the_link_when_a_second_login_is_refused(self):
        self.clients[0]._wwy_dial = mock.Mock(side_effect=OSError("limit"))
        tunnel = ct.Forward(self.clients[0], self.tunnel.port)
        self.addCleanup(tunnel.retire)
        self.assertEqual(self.page(tunnel.url), b"page")
        self.assertEqual(self.page(tunnel.url), b"page")
        self.clients[0]._wwy_dial.assert_called_once_with()

    def test_busy_mutation_never_replayed_after_send(self):
        self.clients[0]._wwy_seen = time.monotonic()
        with mock.patch.object(ct, "remote", side_effect=TimeoutError()) as remote:
            result = self.s.request("plugin_move", dict(iid="abc", name="demo", action="remove"))
        self.assertFalse(result["ok"])
        self.assertEqual(sum(c.args[2] == "plugin_move" for c in remote.call_args_list) <= 1, True)
        self.assertIs(self.s.tunnels["abc"], self.tunnel)

    def test_dead_link_returns_on_the_same_port(self):
        url = self.tunnel.url
        self.clients[0].get_transport.return_value.is_active.return_value = False
        with mock.patch.object(ct, "remote", return_value={"gpu": 1}):
            self.assertTrue(self.s.links.sample("abc")["ok"])
        self.assertEqual(len(self.clients), 2)
        self.assertIsNot(self.s.tunnels["abc"], self.tunnel)
        self.assertEqual(self.s.tunnels["abc"].url, url)
        self.assertEqual(self.s.tunnels["abc"].kind, "webui")
        self.assertEqual(self.page(url), b"page")

    def test_silent_link_is_replaced(self):
        self.clients[0]._wwy_seen = time.monotonic()-60
        calls = []

        def remote(client, report, op, **kw):
            calls.append(client)
            if client is self.clients[0]:
                raise ct.ChannelFailure("silent")
            return {"gpu": 1}
        with mock.patch.object(ct, "remote", side_effect=remote):
            self.assertTrue(self.s.links.sample("abc")["ok"])
        self.assertEqual(len(self.clients), 2)

    def test_release_does_not_restore(self):
        self.s.links.forget("abc")
        self.assertNotIn("abc", self.s.links.lost)
        self.assertNotIn("abc", self.s.tunnels)

    def test_traffic_is_recorded(self):
        client = mock.Mock()
        packets = client.get_transport.return_value.packetizer
        read = packets.read_message = mock.Mock(return_value="m")
        ct.watch_traffic(client)
        self.assertEqual(packets.read_message(), "m")
        read.assert_called_once_with()
        self.assertTrue(ct.busy(client))
        client.get_transport.return_value.is_active.return_value = False
        self.assertFalse(ct.busy(client))


if __name__ == "__main__":
    unittest.main()
