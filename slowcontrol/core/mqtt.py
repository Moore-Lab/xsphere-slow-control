"""
Thin paho-mqtt wrapper.

Provides a single MqttClient class used by the service, drivers, and
controllers. All publish calls go through here so topic prefixes and QoS
are consistent.

The broker may be away (it is stopped every Sunday 02:00 for the IOTstack
backup, ~22 min).  The service is meant to ride that out, so this client
never raises for a missing broker:

  * connect() hands the first connection to paho's network thread, which keeps
    retrying with backoff (1 s doubling up to reconnect_max_s) for as long as
    it takes, and returns.
  * subscribe() records the subscription; it is (re)sent on every connect.
  * publish() while disconnected delivers the message to this process's own
    matching subscribers (the "local loopback", below), and does not hand it
    to paho, whose queue would otherwise grow by every QoS-1 message (~30 a
    second here) and replay them all, stale, on reconnect.  For the broker:
      - a retained message is held, newest per topic, and published once when
        the connection is back, so the broker's retained state catches up;
      - a reading on xsphere/sensors/... is dropped: it is stale by the time
        anyone could read it, and a late copy would be logged by Telegraf, and
        taken by this service's own PV interlock, as fresh;
      - a command or event that a subscriber in this process has already
        taken is not sent again (the broker would echo it back and it would be
        acted on twice); one nobody here listens to is held in order, up to
        held_max, and published in that order when the connection is back.

Local loopback.  Every in-process path normally runs through the broker: the
LabJack controller publishes the cube RTDs and PlcDriver's PV interlock
subscribes to them; the level-probe driver publishes the LN level that
PlcDriver writes to DF333; controllers publish commands that PlcDriver acts
on.  Without the broker those paths would go dead and, e.g., the PV interlock
would trip on "stale" RTDs although the LabJack and the service are both fine.
So while disconnected, publish() queues each message for this process's own
subscribers and a dispatcher thread delivers it, decoded exactly as a message
from the broker would be.  While connected nothing changes: everything goes
through the broker, as before.  Callbacks still never run concurrently — local
and broker deliveries share one dispatch lock — and on reconnect anything
still queued locally is delivered before the first message from the broker.
"""

from __future__ import annotations

import collections
import json
import logging
import socket
import struct
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)

# All topics live under this prefix.
TOPIC_PREFIX = "xsphere"
SENSOR_PREFIX = f"{TOPIC_PREFIX}/sensors/"

# A failed publish while connected is logged at most this often per return
# code (with a count of the ones in between).  An unreachable broker used to
# log one line per publish — ~2000 a minute.
PUBLISH_FAIL_LOG_EVERY_S = 60.0

# At most this many messages wait for this process's own subscribers while the
# broker is away (oldest dropped first); a stuck callback cannot eat memory.
LOCAL_QUEUE_MAX = 10000


def sensor_topic(*parts: str) -> str:
    return f"{TOPIC_PREFIX}/sensors/" + "/".join(parts)


def status_topic(*parts: str) -> str:
    return f"{TOPIC_PREFIX}/status/" + "/".join(parts)


def command_topic(*parts: str) -> str:
    return f"{TOPIC_PREFIX}/commands/" + "/".join(parts)


class MqttClient:
    """Thread-safe MQTT client wrapper."""

    def __init__(self, host: str, port: int = 1883,
                 client_id: str = "xsphere-slowcontrol",
                 keepalive: int = 60,
                 reconnect_max_s: int = 30,
                 held_max: int = 500,
                 local_loopback: bool = True):
        self._host = host
        self._port = port
        self._client_id = client_id
        self._keepalive = keepalive
        self._reconnect_max_s = int(reconnect_max_s)
        self._held_max = int(held_max)
        self._local_loopback = bool(local_loopback)
        # Guards the subscription table, the connected flag and the held
        # messages, and is held around every paho publish / subscribe, so
        # "am I connected?" and "send or hold" are one step.
        self._lock = threading.Lock()
        self._connected = threading.Event()
        # Set by the first connection attempt's outcome, either way.
        self._first_attempt_done = threading.Event()
        # topic pattern -> list of callbacks. Multiple components may subscribe
        # to the same topic (e.g. the PLC driver and the gradient controller
        # both listen on xsphere/commands/pid/+/setpoint); every matching
        # callback is invoked.
        self._subscriptions: Dict[str, List[Callable]] = {}
        self._sub_qos: Dict[str, int] = {}
        # Watchdog signal: monotonic time of the last publish that returned
        # MQTT_ERR_SUCCESS. The service heartbeat loop checks this to detect
        # a stuck paho client (queue-full rc=15 piling up after a network
        # blip — observed post power outage on 2026-06-07); see
        # core/mqtt_watchdog.py for how a stuck client is told from a broker
        # that is simply away.
        self._last_publish_ok_ts: float = time.monotonic()

        # Connection bookkeeping: when the current disconnection started
        # (None while connected), and what publish() did meanwhile.
        self._down_since: Optional[float] = time.monotonic()
        self._ever_connected = False
        self._held_retained: "collections.OrderedDict[str, Tuple[Any, int]]" = \
            collections.OrderedDict()
        self._held_other: Deque[Tuple[str, Any, int]] = collections.deque()
        self._outage = {"dropped_sensor": 0, "retained": 0, "held": 0,
                        "overflow": 0, "local": 0, "consumed_locally": 0,
                        "local_dropped": 0}
        # Local loopback (see the module docstring): messages published while
        # disconnected, for this process's own subscribers, as (topic, raw
        # payload), in order.  Guarded by _lock; drained under _dispatch_lock,
        # which every callback invocation (local or from paho) holds.
        self._local: Deque[Tuple[str, Any]] = collections.deque()
        self._local_wake = threading.Event()
        self._dispatch_lock = threading.Lock()
        self._local_thread: Optional[threading.Thread] = None
        self._local_stop = False
        # rc -> [last time logged, failures since]
        self._fail_log: Dict[int, List[float]] = {}

        self._client = mqtt.Client(client_id=client_id,
                                   protocol=mqtt.MQTTv5)
        self._client.reconnect_delay_set(min_delay=1,
                                         max_delay=self._reconnect_max_s)
        self._client.on_connect = self._on_connect
        self._client.on_connect_fail = self._on_connect_fail
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def connect(self, wait_timeout: float = 10.0) -> None:
        """Start connecting; never raises for an unreachable broker.

        paho's network thread makes the attempts and keeps retrying with
        backoff.  This waits up to `wait_timeout` for the first attempt's
        outcome so that, with the broker up, the subscriptions made right
        after it reach the broker before the first command is published.
        """
        log.info("Connecting to MQTT broker at %s:%d", self._host, self._port)
        if self._local_thread is None:
            self._local_stop = False
            self._local_thread = threading.Thread(
                target=self._local_loop, name="mqtt-local-loopback", daemon=True)
            self._local_thread.start()
        self._first_attempt_done.clear()
        self._client.connect_async(self._host, self._port, self._keepalive)
        self._client.loop_start()
        self._first_attempt_done.wait(timeout=wait_timeout)
        if not self._connected.wait(timeout=0.5):
            log.warning("MQTT broker at %s:%d not reachable — carrying on "
                        "without it: hardware polling and the PV interlock "
                        "run, publishes are held or dropped until it is back "
                        "(see core/mqtt.py), and paho retries with backoff up "
                        "to %d s.", self._host, self._port,
                        self._reconnect_max_s)

    def disconnect(self) -> None:
        with self._lock:
            self._connected.clear()
        self._client.loop_stop()
        self._client.disconnect()
        self._local_stop = True
        self._local_wake.set()
        if self._local_thread is not None:
            self._local_thread.join(timeout=5)
            self._local_thread = None
        log.info("Disconnected from MQTT broker")

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def seconds_disconnected(self) -> float:
        """0 while connected; otherwise how long since the connection was
        lost (or since start-up, if it never came up)."""
        down = self._down_since
        return 0.0 if down is None else time.monotonic() - down

    def outage_summary(self) -> Dict[str, int]:
        """What publish() has done with messages during the current
        disconnection (all zero while connected)."""
        with self._lock:
            out = dict(self._outage)
            out["retained_topics"] = len(self._held_retained)
            out["held_now"] = len(self._held_other)
        return out

    def probe_broker(self, timeout: float = 3.0) -> bool:
        """Does the broker answer a fresh connection right now?

        Independent of the paho client: opens a new TCP connection, sends an
        MQTT 3.1.1 CONNECT (clean session, client id "<client_id>-probe" — not
        the service's own id, which the broker would take from the service's
        session) and waits for a CONNACK.  Any CONNACK counts, even a refusal:
        the broker is up and talking.  Then DISCONNECT and close."""
        cid = f"{self._client_id}-probe".encode()
        body = (_mqtt_str(b"MQTT") + bytes([4, 0x02])       # level 4, clean session
                + struct.pack("!H", 10) + _mqtt_str(cid))      # keepalive 10 s
        connect = bytes([0x10]) + _varint(len(body)) + body
        try:
            with socket.create_connection((self._host, self._port),
                                          timeout=timeout) as s:
                s.settimeout(timeout)
                s.sendall(connect)
                connack = _recv_exact(s, 4)
                try:
                    s.sendall(b"\xe0\x00")
                except OSError:
                    pass
                return len(connack) == 4 and connack[0] == 0x20 and connack[1] == 2
        except OSError:
            return False

    # ------------------------------------------------------------------
    # Publish
    # ------------------------------------------------------------------

    def publish(self, topic: str, payload: Any,
                qos: int = 1, retain: bool = False) -> None:
        """Publish a value. Dicts/lists are JSON-serialised automatically.

        While the broker is away the message is held or dropped instead (see
        the module docstring)."""
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload)
        with self._lock:
            if not self._connected.is_set():
                local = self._loop_back_locked(topic, payload)
                self._hold_locked(topic, payload, qos, retain, local)
                if local:
                    self._local_wake.set()
                return
            result = self._client.publish(topic, payload, qos=qos,
                                          retain=retain)
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            self._note_publish_failure(topic, result.rc)
        else:
            self._last_publish_ok_ts = time.monotonic()

    def seconds_since_publish_ok(self) -> float:
        """How long ago the last MQTT publish returned success.

        Used by the service heartbeat loop as a self-watchdog: if this grows
        large while the broker answers, paho is stuck and we should exit so
        systemd can restart us with a fresh client.
        """
        return time.monotonic() - self._last_publish_ok_ts

    def publish_sensor(self, *path_parts: str, payload: Any,
                       retain: bool = False) -> None:
        self.publish(sensor_topic(*path_parts), payload, retain=retain)

    def publish_status(self, *path_parts: str, payload: Any,
                       retain: bool = True) -> None:
        self.publish(status_topic(*path_parts), payload, retain=retain)

    def _loop_back_locked(self, topic: str, payload: Any) -> bool:
        """Queue a message published while disconnected for this process's
        own subscribers.  True if any subscription matches it."""
        if not self._local_loopback:
            return False
        if not any(mqtt.topic_matches_sub(p, topic) for p in self._subscriptions):
            return False
        if len(self._local) >= LOCAL_QUEUE_MAX:
            self._local.popleft()
            self._outage["local_dropped"] += 1
            if self._outage["local_dropped"] == 1:
                log.warning("MQTT local loopback: %d messages waiting for this "
                            "process's subscribers — dropping the oldest",
                            LOCAL_QUEUE_MAX)
        self._local.append((topic, payload))
        self._outage["local"] += 1
        return True

    def _hold_locked(self, topic: str, payload: Any, qos: int,
                     retain: bool, delivered_locally: bool = False) -> None:
        if retain:
            self._held_retained.pop(topic, None)
            self._held_retained[topic] = (payload, qos)
            self._outage["retained"] += 1
        elif topic.startswith(SENSOR_PREFIX):
            self._outage["dropped_sensor"] += 1
        elif delivered_locally:
            self._outage["consumed_locally"] += 1
        else:
            if len(self._held_other) >= self._held_max:
                dropped = self._held_other.popleft()
                self._outage["overflow"] += 1
                if self._outage["overflow"] == 1:
                    log.warning("MQTT broker away: more than %d commands / "
                                "events held — dropping the oldest from now "
                                "on (first: %s)", self._held_max, dropped[0])
            self._held_other.append((topic, payload, qos))
            self._outage["held"] += 1

    def _flush_held_locked(self, client) -> Tuple[int, int]:
        """Publish what was held during the disconnection: the newest
        retained payload per topic, then the commands / events in order.
        Returns (published, failed)."""
        ok = failed = 0
        items = [(t, p, q, True) for t, (p, q) in self._held_retained.items()]
        items += [(t, p, q, False) for t, p, q in self._held_other]
        self._held_retained.clear()
        self._held_other.clear()
        for topic, payload, qos, retain in items:
            rc = client.publish(topic, payload, qos=qos, retain=retain).rc
            if rc == mqtt.MQTT_ERR_SUCCESS:
                ok += 1
            else:
                failed += 1
        if ok:
            self._last_publish_ok_ts = time.monotonic()
        return ok, failed

    def _note_publish_failure(self, topic: str, rc: int) -> None:
        now = time.monotonic()
        with self._lock:
            entry = self._fail_log.setdefault(int(rc), [float("-inf"), 0])
            entry[1] += 1
            if now - entry[0] < PUBLISH_FAIL_LOG_EVERY_S:
                return
            count, entry[0], entry[1] = entry[1], now, 0
        log.warning("MQTT publish failed on %s: rc=%s (%s)%s", topic, int(rc),
                    mqtt.error_string(rc),
                    "" if count <= 1 else
                    f" — {count} failures with this code since the last "
                    f"line like this")

    # ------------------------------------------------------------------
    # Subscribe
    # ------------------------------------------------------------------

    def subscribe(self, topic: str,
                  callback: Callable[[str, Any], None],
                  qos: int = 1) -> None:
        """Register a callback for a topic. callback(topic, payload).

        Multiple callbacks may be registered for the same topic; all of them
        are invoked when a matching message arrives. The broker subscription
        is sent once per topic, and again on every (re)connect.
        """
        with self._lock:
            first = topic not in self._subscriptions
            self._subscriptions.setdefault(topic, []).append(callback)
            if first:
                self._sub_qos[topic] = qos
                if self._connected.is_set():
                    self._client.subscribe(topic, qos=qos)
        log.debug("Subscribed to %s (%d callback(s))",
                  topic, len(self._subscriptions[topic]))

    # ------------------------------------------------------------------
    # Callbacks (paho's network thread: must never raise — an exception
    # out of a callback ends that thread, and with it every reconnect)
    # ------------------------------------------------------------------

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        try:
            if rc != 0:
                log.error("MQTT broker refused the connection: %s", rc)
                return
            with self._lock:
                for topic in self._subscriptions:
                    client.subscribe(topic, qos=self._sub_qos.get(topic, 1))
                outage = dict(self._outage)
                n_retained = len(self._held_retained)
                sent, failed = self._flush_held_locked(client)
                down_s = self.seconds_disconnected()
                self._connected.set()
                self._down_since = None
                again = self._ever_connected
                self._ever_connected = True
                for k in self._outage:
                    self._outage[k] = 0
            if not again:
                log.info("MQTT connected (%d subscriptions%s)",
                         len(self._subscriptions),
                         f"; {down_s:.0f} s after start-up" if down_s >= 5 else "")
            else:
                log.info("MQTT connected again after %.0f s", down_s)
            if any(outage.values()) or failed:
                log.info("MQTT: while away — %d messages went straight to "
                         "subscribers in this process (%d lost to a full "
                         "queue); for the broker, %d retained updates to %d "
                         "topics (the newest of each sent now), %d commands / "
                         "events nobody here took (%d dropped as overflow, the "
                         "rest sent now in order), %d taken here and not "
                         "re-sent, %d sensor readings dropped%s.",
                         outage["local"], outage["local_dropped"],
                         outage["retained"], n_retained, outage["held"],
                         outage["overflow"], outage["consumed_locally"],
                         outage["dropped_sensor"],
                         f"; {failed} of the {sent + failed} sends failed"
                         if failed else "")
            # Whatever is still queued for local subscribers goes before the
            # first message from the broker (paho delivers none until this
            # callback returns).
            self._drain_local()
        except Exception:
            log.exception("Error in MQTT on_connect")
        finally:
            self._first_attempt_done.set()

    def _on_connect_fail(self, client, userdata):
        # A refused / failed attempt: ends connect()'s wait, which logs it.
        self._first_attempt_done.set()

    def _on_message(self, client, userdata, msg):
        with self._dispatch_lock:
            self._dispatch(msg.topic, msg.payload)

    def _dispatch(self, topic: str, raw: Any) -> None:
        """Decode a payload and hand it to every matching callback.  The
        caller holds _dispatch_lock, so callbacks never run concurrently."""
        data = _payload_bytes(raw)
        try:
            payload = json.loads(data.decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = data.decode(errors="replace")

        # Match against subscriptions (including wildcards via paho)
        with self._lock:
            matched = [
                cb
                for pattern, cbs in self._subscriptions.items()
                if mqtt.topic_matches_sub(pattern, topic)
                for cb in cbs
            ]
        for cb in matched:
            try:
                cb(topic, payload)
            except Exception:
                log.exception("Error in MQTT callback for %s", topic)

    def _drain_local(self) -> bool:
        """Deliver the local-loopback messages queued when this pass starts,
        in order.  Messages the callbacks publish meanwhile wait for the next
        pass, so a callback that feeds itself (publishes to a topic it
        listens to) cannot keep the dispatch lock — and with it paho's
        on_connect / on_message — forever.  True if more are waiting."""
        with self._dispatch_lock:
            with self._lock:
                n = len(self._local)
            for _ in range(n):
                with self._lock:
                    if not self._local:
                        break
                    topic, raw = self._local.popleft()
                self._dispatch(topic, raw)
            with self._lock:
                return bool(self._local)

    def _local_loop(self) -> None:
        while not self._local_stop:
            self._local_wake.wait(1.0)
            self._local_wake.clear()
            try:
                if self._drain_local():
                    self._local_wake.set()
            except Exception:
                log.exception("MQTT local loopback: dispatch failed")

    def _on_disconnect(self, client, userdata, rc, properties=None, reason_code=None):
        # paho-mqtt v5 / callback-API v2 may pass None for `rc` and put the
        # actual code in a later positional / keyword arg; use %s so logging
        # never crashes on an unexpected type.
        try:
            with self._lock:
                was = self._connected.is_set()
                self._connected.clear()
                if was:
                    self._down_since = time.monotonic()
            if was:
                log.warning("MQTT connection lost (rc=%s); paho "
                            "reconnects with backoff up to %d s. Meanwhile "
                            "retained updates and commands are held and "
                            "sensor readings dropped; hardware polling and "
                            "the PV interlock carry on.",
                            rc, self._reconnect_max_s)
        except Exception:
            log.exception("Error in MQTT on_disconnect")


# ----------------------------------------------------------------------
# Wire helpers
# ----------------------------------------------------------------------

def _payload_bytes(raw: Any) -> bytes:
    """A payload as paho puts it on the wire (its _encode_payload), so a
    locally looped-back message decodes exactly like one from the broker."""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if raw is None:
        return b""
    if isinstance(raw, str):
        return raw.encode("utf-8")
    if isinstance(raw, (int, float)):
        return str(raw).encode("ascii")
    raise TypeError(f"payload must be a string, bytearray, int, float or None, not {type(raw)}")


def _mqtt_str(b: bytes) -> bytes:
    return struct.pack("!H", len(b)) + b


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf
