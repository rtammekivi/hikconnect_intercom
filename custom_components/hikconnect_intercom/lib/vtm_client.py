"""Cloud relay (VTM/VTDU) client for stations the LAN client can't reach.

Framing and protobuf fields follow pyEzvizApi's ``streaming/cloud/protocol.py``.
"""

from __future__ import annotations

import socket
import struct
import time
from urllib.parse import urlencode, urlsplit

_MAGIC = 0x24
_HEADER = struct.Struct(">BBHHH")
_CH_MESSAGE = 0x00
_CH_STREAM = 0x01

_KEEPALIVE_REQ = 0x132
_KEEPALIVE_RSP = 0x133
_STREAMINFO_REQ = 0x13B
_STREAMINFO_RSP = 0x13C

_CLIENT_VERSION = "v3.6.3.20221124"
_KEEPALIVE_SEC = 5.0
_MAX_REDIRECTS = 3
_PS_START = b"\x00\x00\x01\xba"
_LAN_PREFIX = bytes(12) + b"\x0d"


class RelayError(ConnectionError):
    """The cloud relay refused or ended the stream."""


def build_relay_url(
    host: str, port: int, serial: str, channel: int, token: str, *, sub: bool = False
) -> str:
    query = urlencode(
        {
            "biz": "1",
            "dev": serial,
            "chn": channel,
            "stream": 2 if sub else 1,
            "cln": 9,
            "isp": 0,
            "auth": 1,
            "ssn": token,
            "vip": 0,
            "timestamp": int(time.time() * 1000),
        }
    )
    return f"ysproto://{host}:{port}/live?{query}"


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _string(field: int, value: str) -> bytes:
    data = value.encode()
    return _varint(field << 3 | 2) + _varint(len(data)) + data


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise RelayError("malformed relay response")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def _parse_fields(data: bytes) -> dict[int, int | bytes]:
    fields: dict[int, int | bytes] = {}
    pos = 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        kind = key & 7
        if kind == 0:
            fields[key >> 3], pos = _read_varint(data, pos)
            continue
        if kind == 2:
            size, pos = _read_varint(data, pos)
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
        else:
            raise RelayError("malformed relay response")
        if pos + size > len(data):
            raise RelayError("malformed relay response")
        fields[key >> 3] = data[pos : pos + size]
        pos += size
    return fields


def _text(value: int | bytes | None) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else ""


class VtmRelayClient:
    """Drop-in for ``Cpd7LanClient``: same lifecycle, same media framing."""

    def __init__(
        self,
        url: str,
        channel: int = 1,
        connect_timeout: float = 5.0,
        recv_timeout: float = 8.0,
    ) -> None:
        self._url = url
        self._marker = bytes([_MAGIC, channel & 255])
        self._connect_timeout = connect_timeout
        self._recv_timeout = recv_timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._seq = 0
        self._ssn = ""
        self._next_keepalive = 0.0
        self._closed = False

    def start(self) -> None:
        """Negotiate the stream, following the VTM -> VTDU redirect."""
        if self._sock is not None:
            raise RuntimeError("already started")
        url, key = self._url, ""
        try:
            for _ in range(_MAX_REDIRECTS + 1):
                info = self._request_stream(url, key)
                result = info.get(1, 0)
                self._ssn = _text(info.get(4))
                if not result and self._ssn:
                    self._next_keepalive = time.monotonic() + _KEEPALIVE_SEC
                    return
                url, key = _text(info.get(7)), _text(info.get(5))
                self._disconnect()
                if not (result and url and key):
                    raise RelayError(f"relay refused the stream (result {result})")
            raise RelayError("too many relay redirects")
        except BaseException:
            self._disconnect()
            raise

    def _request_stream(self, url: str, key: str) -> dict[int, int | bytes]:
        target = urlsplit(url)
        if target.scheme != "ysproto" or not target.hostname or not target.port:
            raise RelayError("relay returned an invalid address")
        self._sock = socket.create_connection(
            (target.hostname, target.port), timeout=self._connect_timeout
        )
        self._buf.clear()
        self._seq = 0
        request = _string(1, url)
        if key:
            request += _string(2, key)
        request += _string(3, _CLIENT_VERSION) + b"\x20\x00" + _string(6, _CLIENT_VERSION)
        self._send(_STREAMINFO_REQ, request)
        deadline = time.monotonic() + self._recv_timeout
        while True:
            while (packet := self._next_packet()) is not None:
                _, code, body = packet
                if code == _STREAMINFO_RSP:
                    return _parse_fields(body)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RelayError("relay did not answer")
            self._sock.settimeout(remaining)
            self._receive()

    def _send(self, code: int, body: bytes) -> None:
        header = _HEADER.pack(_MAGIC, _CH_MESSAGE, len(body), self._seq, code)
        self._seq = (self._seq + 1) & 0xFFFF
        self._sock.settimeout(self._connect_timeout)
        self._sock.sendall(header + body)

    def _receive(self) -> None:
        chunk = self._sock.recv(65536)
        if not chunk:
            raise RelayError("relay closed the connection")
        self._buf.extend(chunk)

    def _next_packet(self) -> tuple[int, int, bytes] | None:
        if len(self._buf) < _HEADER.size:
            return None
        magic, channel, size, _, code = _HEADER.unpack_from(self._buf)
        if magic != _MAGIC:
            raise RelayError("relay stream lost framing")
        end = _HEADER.size + size
        if len(self._buf) < end:
            return None
        body = bytes(self._buf[_HEADER.size : end])
        del self._buf[:end]
        return channel, code, body

    def _drain(self) -> bytes:
        """Buffered media, re-framed the way the station sends it on the LAN."""
        out = bytearray()
        while (packet := self._next_packet()) is not None:
            channel, code, body = packet
            if channel == _CH_STREAM:
                if body.startswith(_PS_START):
                    raise RelayError("relay sent MPEG-PS video, which is not supported")
                size = len(_LAN_PREFIX) + len(body)
                if size <= 0xFFFF:
                    out += self._marker + size.to_bytes(2, "big") + _LAN_PREFIX + body
            elif channel == _CH_MESSAGE and code == _KEEPALIVE_REQ:
                self._send(_KEEPALIVE_RSP, _string(1, self._ssn))
        return bytes(out)

    def read_chunk(self) -> bytes:
        """Blocking read.  Returns b'' when no media arrives in time."""
        deadline = time.monotonic() + self._recv_timeout
        try:
            while self._sock is not None and not self._closed:
                if media := self._drain():
                    return media
                now = time.monotonic()
                if now >= deadline:
                    break
                if now >= self._next_keepalive:
                    self._send(_KEEPALIVE_REQ, _string(1, self._ssn))
                    self._next_keepalive = now + _KEEPALIVE_SEC
                self._sock.settimeout(max(0.01, min(deadline, self._next_keepalive) - now))
                try:
                    self._receive()
                except TimeoutError:
                    continue
        except (OSError, AttributeError):
            if not self._closed:
                raise
        return b""

    def _disconnect(self) -> None:
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    def close(self) -> None:
        self._closed = True
        self._disconnect()
