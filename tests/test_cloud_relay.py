"""Cloud relay: wire protocol, token lookup, and the camera's LAN fallback."""

import asyncio
import socket
import struct
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests._modules import load_camera, load_module

camera = load_camera()
api = load_module("hikconnect_api")
vtm = load_module("lib.vtm_client")
decoder = load_module("lib.hik_decoder")


def packet(channel, code, body):
    return struct.pack(">BBHHH", 0x24, channel, len(body), 0, code) + body


def rtp(seq, payload, marker=False):
    return bytes([0x80, 0xE0 if marker else 0x60]) + struct.pack(">HII", seq, 9000, 1) + payload


def read_request(conn):
    header = b""
    while len(header) < 8:
        header += conn.recv(8 - len(header))
    _, _, size, _, code = struct.unpack(">BBHHH", header)
    body = b""
    while len(body) < size:
        body += conn.recv(size - len(body))
    return code, vtm._parse_fields(body)


class RelayClientTests(unittest.TestCase):
    def serve(self, *handlers):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        port = server.getsockname()[1]
        self.requests = []

        def run():
            for handler in handlers:
                conn, _ = server.accept()
                with conn:
                    self.requests.append(read_request(conn))
                    handler(conn, port)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        return vtm.build_relay_url("127.0.0.1", port, "S", 2, "token", sub=True)

    @staticmethod
    def redirect(conn, port):
        url = f"ysproto://127.0.0.1:{port}/live?x=1"
        conn.sendall(packet(0, 0x13C, b"\x08\x01" + vtm._string(5, "key") + vtm._string(7, url)))

    def client(self, url, **kwargs):
        client = vtm.VtmRelayClient(url, 2, connect_timeout=2, recv_timeout=1, **kwargs)
        self.addCleanup(client.close)
        return client

    def test_follows_redirect_and_feeds_the_lan_decoder(self):
        def stream(conn, port):
            media = (
                packet(1, 7, rtp(1, b"\x67sps"))
                + packet(1, 7, rtp(2, b"\x68pps"))
                + packet(1, 7, rtp(3, b"\x65idr", marker=True))
            )
            conn.sendall(packet(0, 0x13C, b"\x08\x00" + vtm._string(4, "ssn")) + media[:30])
            conn.sendall(media[30:])
            conn.recv(1)

        client = self.client(self.serve(self.redirect, stream))
        client.start()
        dec = decoder.HikStreamDecoder(2)
        units = []
        while not units:
            dec.feed(client.read_chunk())
            units = dec.take_units()
        client.close()
        sc = b"\x00\x00\x00\x01"
        self.assertEqual(units, [(9000, sc + b"\x67sps" + sc + b"\x68pps" + sc + b"\x65idr")])
        self.assertEqual(dec.codec, "h264")
        (_, first), (_, second) = self.requests
        self.assertIn(b"chn=2&stream=2", first[1])
        self.assertNotIn(2, first)
        self.assertEqual(second[2], b"key")

    def test_refusal_raises_without_leaking_the_token(self):
        client = self.client(
            self.serve(lambda conn, port: conn.sendall(packet(0, 0x13C, b"\x08\x85\x2a")))
        )
        with self.assertRaisesRegex(vtm.RelayError, "result 5381") as ctx:
            client.start()
        self.assertNotIn("token", str(ctx.exception))

    def test_keepalives_are_sent_and_answered(self):
        codes = []

        def stream(conn, port):
            conn.sendall(packet(0, 0x13C, b"\x08\x00" + vtm._string(4, "ssn")))
            conn.sendall(packet(0, 0x132, b""))
            codes.extend(read_request(conn) for _ in range(2))

        client = self.client(self.serve(stream))
        with patch.object(vtm, "_KEEPALIVE_SEC", 0.1):
            client.start()
            with self.assertRaisesRegex(vtm.RelayError, "closed"):
                client.read_chunk()
        self.assertEqual({code for code, _ in codes}, {0x132, 0x133})
        self.assertEqual({fields[1] for _, fields in codes}, {b"ssn"})

    def test_silent_relay_times_out_as_empty_read(self):
        done = threading.Event()
        self.addCleanup(done.set)

        def stream(conn, port):
            conn.sendall(packet(0, 0x13C, b"\x08\x00" + vtm._string(4, "ssn")))
            done.wait(3)

        client = self.client(self.serve(stream))
        client.start()
        self.assertEqual(client.read_chunk(), b"")

    def test_program_stream_is_reported(self):
        def stream(conn, port):
            conn.sendall(packet(0, 0x13C, b"\x08\x00" + vtm._string(4, "ssn")))
            conn.sendall(packet(1, 7, b"\x00\x00\x01\xba" + bytes(20)))

        client = self.client(self.serve(stream))
        client.start()
        with self.assertRaisesRegex(vtm.RelayError, "MPEG-PS"):
            client.read_chunk()


class RelayAddressTests(unittest.TestCase):
    def make_client(self):
        return api.HikConnectClient("account", "password")

    def test_relay_url_carries_token_and_stream(self):
        client = self.make_client()
        client._get = Mock(return_value={
            "streamServerConfig": {"externalIp": "192.0.2.7", "port": 8554}
        })
        client._post = Mock(return_value={"resultCode": "0", "tokenArray": ["tok"]})
        url = client.get_relay_url("S1", 2, sub=True)
        self.assertTrue(url.startswith("ysproto://192.0.2.7:8554/live?"))
        self.assertIn("dev=S1&chn=2&stream=2", url)
        self.assertIn("ssn=tok", url)

    def test_missing_server_or_token_is_an_error(self):
        client = self.make_client()
        client._get = Mock(return_value={"meta": {"code": 2003}})
        with self.assertRaisesRegex(api.HikConnectError, "2003"):
            client.get_relay_url("S1", 1)
        client._post = Mock(return_value={"resultCode": "1001"})
        with self.assertRaisesRegex(api.HikConnectError, "1001"):
            client._relay_token()

    def test_placeholder_channels_are_not_cameras(self):
        client = self.make_client()
        client._get = Mock(return_value={"cameraInfos": [
            {"channelNo": 1, "cameraName": "OUTDOOR STATION"},
            {"channelNo": 2, "cameraName": "camera 2@S1", "deviceChannelInfo": {"signalStatus": 1}},
            {"channelNo": 3, "cameraName": "camera 3@S1"},
            {"channelNo": 4, "cameraName": "S1"},
        ]})
        device = api.HikDevice("S1", "Station", None, "DS-KH7300EY-WTE2")
        self.assertEqual([c.channel for c in client.get_cameras(device)], [1, 2])

    def test_no_channel_is_invented_without_a_lan_address(self):
        client = self.make_client()
        client._get = Mock(return_value={"cameraInfos": []})
        self.assertEqual(client.get_cameras(api.HikDevice("S1", "Panel", None, "AX")), [])
        self.assertEqual(len(client.get_cameras(api.HikDevice("S1", "Door", "192.0.2.1", "KH"))), 1)


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    def make_stream(self, relay=True, local_ip="192.0.2.1"):
        cam = SimpleNamespace(serial="S", channel=1, name="Door", local_ip=local_ip)
        status = SimpleNamespace(data={})
        stream = camera._ChannelStream(
            None, None, cam, asyncio.Semaphore(1), {}, "q", status, relay=relay
        )
        stream._open_lan = AsyncMock(return_value=None)
        stream._open_relay = AsyncMock(return_value="relay")
        return stream

    async def test_lan_is_preferred(self):
        stream = self.make_stream()
        stream._open_lan.return_value = "lan"
        self.assertEqual(await stream._open_source(), "lan")
        stream._open_relay.assert_not_awaited()

    async def test_relay_is_kept_after_a_lan_failure(self):
        stream = self.make_stream()
        self.assertEqual(await stream._open_source(), "relay")
        self.assertEqual(await stream._open_source(), "relay")
        stream._open_lan.assert_awaited_once()

    async def test_lan_is_retried_when_due_or_when_the_station_moves(self):
        stream = self.make_stream()
        await stream._open_source()
        stream._lan_retry_at = 0.0
        await stream._open_source()
        self.assertEqual(stream._open_lan.await_count, 2)
        stream._status.data = {"S": {"local_ip": "192.0.2.9"}}
        await stream._open_source()
        self.assertEqual(stream._open_lan.await_count, 3)

    async def test_lan_is_retried_when_the_relay_fails_too(self):
        stream = self.make_stream()
        stream._open_relay.return_value = None
        self.assertIsNone(await stream._open_source())
        await stream._open_source()
        self.assertEqual(stream._open_lan.await_count, 2)

    async def test_disabled_relay_stays_on_the_lan(self):
        stream = self.make_stream(relay=False)
        self.assertIsNone(await stream._open_source())
        stream._open_relay.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
