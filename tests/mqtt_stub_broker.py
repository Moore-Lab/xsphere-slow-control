"""
A minimal in-process MQTT broker for offline tests — just enough of MQTT
3.1.1 and 5.0 for paho and for MqttClient.probe_broker:

  CONNECT / CONNACK, SUBSCRIBE / SUBACK (retained messages delivered on
  subscribe), PUBLISH at QoS 0/1 (PUBACK; retained store; forwarded to
  matching subscribers at QoS 0), PINGREQ / PINGRESP, DISCONNECT.

stop() closes the listener and every connection, the way Mosquitto going
down looks to a client; start() brings it back on the same port.  The
retained store survives, like Mosquitto's persistence.  Everything a client
publishes is recorded in `received`.

Never point a production service at this, and never give a test client a
production client id (xsphere-slowcontrol, xsphere-webcontrol, …).
"""

from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Dict, List, Optional, Tuple

import paho.mqtt.client as paho


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _read_varint(buf: bytes, i: int) -> Tuple[int, int]:
    mult, val = 1, 0
    while True:
        b = buf[i]
        i += 1
        val += (b & 0x7F) * mult
        if not b & 0x80:
            return val, i
        mult *= 128


def _str(buf: bytes, i: int) -> Tuple[str, int]:
    (n,) = struct.unpack_from("!H", buf, i)
    return buf[i + 2:i + 2 + n].decode(), i + 2 + n


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


class _Conn:
    def __init__(self, broker: "StubBroker", sock: socket.socket):
        self.broker = broker
        self.sock = sock
        self.level = 4
        self.client_id = ""
        self.subs: Dict[str, int] = {}
        self.send_lock = threading.Lock()
        self.alive = True

    def send(self, data: bytes) -> None:
        with self.send_lock:
            try:
                self.sock.sendall(data)
            except OSError:
                self.alive = False

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _props_len(self, buf: bytes, i: int) -> int:
        if self.level == 5:
            n, i = _read_varint(buf, i)
            i += n
        return i

    def publish_packet(self, topic: str, payload: bytes, retain: bool) -> bytes:
        t = topic.encode()
        body = struct.pack("!H", len(t)) + t
        if self.level == 5:
            body += b"\x00"                     # no properties
        body += payload
        return bytes([0x30 | (1 if retain else 0)]) + _varint(len(body)) + body

    def run(self) -> None:
        try:
            while self.alive:
                h = _recv_exact(self.sock, 1)[0]
                mult, length = 1, 0
                while True:
                    b = _recv_exact(self.sock, 1)[0]
                    length += (b & 0x7F) * mult
                    mult *= 128
                    if not b & 0x80:
                        break
                body = _recv_exact(self.sock, length) if length else b""
                self.handle(h >> 4, h & 0x0F, body)
        except (ConnectionError, OSError, IndexError, struct.error):
            pass
        finally:
            self.close()
            self.broker._drop(self)

    def handle(self, ptype: int, flags: int, body: bytes) -> None:
        b = self.broker
        if ptype == 1:                                      # CONNECT
            _, i = _str(body, 0)
            self.level = body[i]
            i += 4                                          # level, flags, keepalive
            i = self._props_len(body, i)
            self.client_id, i = _str(body, i)
            b._connected(self)
            if self.level == 5:
                self.send(b"\x20\x03\x00\x00\x00")
            else:
                self.send(b"\x20\x02\x00\x00")
        elif ptype == 8:                                    # SUBSCRIBE
            (pid,) = struct.unpack_from("!H", body, 0)
            i = self._props_len(body, 2)
            granted, filters = [], []
            while i < len(body):
                topic, i = _str(body, i)
                qos = body[i] & 0x03
                i += 1
                self.subs[topic] = qos
                filters.append(topic)
                granted.append(min(qos, 1))
                b._subscribed(self, topic, qos)
            ack = struct.pack("!H", pid) + (b"\x00" if self.level == 5 else b"") + bytes(granted)
            self.send(b"\x90" + _varint(len(ack)) + ack)
            for t, p in b._retained_matching(filters):
                self.send(self.publish_packet(t, p, True))
        elif ptype == 3:                                    # PUBLISH
            qos = (flags >> 1) & 0x03
            retain = bool(flags & 0x01)
            topic, i = _str(body, 0)
            pid = None
            if qos:
                (pid,) = struct.unpack_from("!H", body, i)
                i += 2
            i = self._props_len(body, i)
            payload = body[i:]
            if qos == 1:
                self.send(b"\x40\x02" + struct.pack("!H", pid))
            b._published(self, topic, payload, qos, retain)
        elif ptype == 12:                                   # PINGREQ
            self.send(b"\xd0\x00")
        elif ptype == 14:                                   # DISCONNECT
            self.alive = False
        # PUBACK etc. from the client: nothing to do (we forward at QoS 0)


class StubBroker:
    def __init__(self, port: int = 0):
        self.port = port
        self._lsock: Optional[socket.socket] = None
        self._conns: List[_Conn] = []
        self._lock = threading.Lock()
        self.retained: Dict[str, bytes] = {}
        # (time, client_id, topic, payload bytes, qos, retain)
        self.received: List[Tuple[float, str, str, bytes, int, bool]] = []
        self.subscriptions: List[Tuple[str, str, int]] = []   # (client_id, topic, qos)
        self.connects: List[str] = []                          # client ids, in order
        self.up = False

    # -- lifecycle ------------------------------------------------------

    def start(self) -> "StubBroker":
        for _ in range(50):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", self.port))
                break
            except OSError:
                s.close()
                time.sleep(0.1)
        else:
            raise RuntimeError(f"cannot bind 127.0.0.1:{self.port}")
        s.listen(16)
        self.port = s.getsockname()[1]
        self._lsock = s
        self.up = True
        threading.Thread(target=self._accept, args=(s,), daemon=True,
                         name="stub-broker-accept").start()
        return self

    def stop(self) -> None:
        self.up = False
        if self._lsock is not None:
            try:
                self._lsock.close()
            except OSError:
                pass
            self._lsock = None
        with self._lock:
            conns, self._conns = self._conns, []
        for c in conns:
            c.close()

    def _accept(self, lsock: socket.socket) -> None:
        while True:
            try:
                sock, _ = lsock.accept()
            except OSError:
                return
            c = _Conn(self, sock)
            with self._lock:
                self._conns.append(c)
            threading.Thread(target=c.run, daemon=True,
                             name="stub-broker-conn").start()

    # -- events from connections ----------------------------------------

    def _drop(self, c: _Conn) -> None:
        with self._lock:
            if c in self._conns:
                self._conns.remove(c)

    def _connected(self, c: _Conn) -> None:
        with self._lock:
            self.connects.append(c.client_id)

    def _subscribed(self, c: _Conn, topic: str, qos: int) -> None:
        with self._lock:
            self.subscriptions.append((c.client_id, topic, qos))

    def _retained_matching(self, filters: List[str]) -> List[Tuple[str, bytes]]:
        with self._lock:
            return [(t, p) for t, p in self.retained.items()
                    if any(paho.topic_matches_sub(f, t) for f in filters)]

    def _published(self, src: _Conn, topic: str, payload: bytes, qos: int,
                   retain: bool) -> None:
        with self._lock:
            self.received.append((time.monotonic(), src.client_id, topic,
                                  payload, qos, retain))
            if retain:
                if payload:
                    self.retained[topic] = payload
                else:
                    self.retained.pop(topic, None)
            targets = [c for c in self._conns
                       if any(paho.topic_matches_sub(f, topic) for f in c.subs)]
        for c in targets:
            c.send(c.publish_packet(topic, payload, False))

    # -- helpers for tests ----------------------------------------------

    def received_on(self, topic: str) -> List[bytes]:
        with self._lock:
            return [r[3] for r in self.received if r[2] == topic]

    def connected_ids(self) -> List[str]:
        with self._lock:
            return [c.client_id for c in self._conns if c.alive]
