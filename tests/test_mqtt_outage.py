"""
Offline tests: the slow-control MQTT client and watchdog through a broker
outage.

    python -m pytest tests/test_mqtt_outage.py -q      (from the repo root)

A stub broker (tests/mqtt_stub_broker.py) on 127.0.0.1 stands in for
Mosquitto; the client under test is the real core.mqtt.MqttClient on a real
paho client.  Client ids are test-only (never xsphere-slowcontrol): a second
client with a production id would knock the Pi's own client off its broker.
"""

import json
import logging
import time
import uuid

import paho.mqtt.client as paho
import pytest

from mqtt_stub_broker import StubBroker
from slowcontrol.core import mqtt_watchdog as wd
from slowcontrol.core.mqtt import MqttClient

STATUS = "xsphere/status/test/thing"
SENSOR = "xsphere/sensors/test/reading"
COMMAND = "xsphere/commands/test/go"


def wait_for(cond, timeout=8.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def _free_port():
    b = StubBroker().start()
    port = b.port
    b.stop()
    return port


@pytest.fixture
def broker():
    b = StubBroker()
    yield b
    b.stop()


@pytest.fixture
def make_client():
    made = []

    def make(port, **kw):
        kw.setdefault("reconnect_max_s", 1)
        c = MqttClient("127.0.0.1", port,
                       client_id=f"xsphere-test-{uuid.uuid4().hex[:8]}",
                       keepalive=10, **kw)
        made.append(c)
        return c
    yield make
    for c in made:
        try:
            c.disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------

def test_probe_answers_only_while_the_broker_is_up(broker, make_client):
    port = _free_port()
    c = make_client(port)
    assert c.probe_broker(timeout=1.0) is False
    broker.port = port
    broker.start()
    assert c.probe_broker(timeout=1.0) is True
    # Its own client id, never the service's: the broker would otherwise
    # hand the service's session to the probe.
    assert broker.connects == [f"{c._client_id}-probe"]
    broker.stop()
    assert c.probe_broker(timeout=1.0) is False


# ---------------------------------------------------------------------------
# Start-up with the broker away
# ---------------------------------------------------------------------------

def test_startup_without_a_broker_carries_on_and_catches_up(broker, make_client):
    port = _free_port()
    c = make_client(port)
    got = []
    t0 = time.monotonic()
    c.connect(wait_timeout=5.0)          # used to raise ConnectionRefusedError
    assert time.monotonic() - t0 < 3.0   # the refusal ends the wait early
    assert not c.is_connected()

    c.subscribe("xsphere/commands/test/+", lambda t, p: got.append((t, p)))
    c.publish_sensor("test", "reading", payload={"value": 1})      # dropped
    c.publish_status("test", "thing", payload={"n": 1})            # kept…
    c.publish_status("test", "thing", payload={"n": 2})            # …newest only
    c.publish(COMMAND, {"go": 1})                                  # held, in order
    c.publish(COMMAND, {"go": 2})
    s = c.outage_summary()
    assert (s["dropped_sensor"], s["retained_topics"], s["held_now"]) == (1, 1, 2)
    assert c.seconds_disconnected() > 0

    broker.port = port
    broker.start()
    assert wait_for(c.is_connected, timeout=5)
    assert wait_for(lambda: len(got) == 2)

    assert (c._client_id, "xsphere/commands/test/+", 1) in broker.subscriptions
    assert [json.loads(p) for p in broker.received_on(STATUS)] == [{"n": 2}]
    assert json.loads(broker.retained[STATUS]) == {"n": 2}
    assert [json.loads(p) for p in broker.received_on(COMMAND)] == [{"go": 1}, {"go": 2}]
    assert broker.received_on(SENSOR) == []
    assert got == [(COMMAND, {"go": 1}), (COMMAND, {"go": 2})]
    assert c.seconds_disconnected() == 0
    assert c.seconds_since_publish_ok() < 2
    assert c.outage_summary()["retained_topics"] == 0


# ---------------------------------------------------------------------------
# An outage while running
# ---------------------------------------------------------------------------

def test_an_outage_mid_run_holds_and_flushes_without_replaying_readings(broker, make_client):
    broker.start()
    c = make_client(broker.port)
    got = []
    c.subscribe("xsphere/commands/test/+", lambda t, p: got.append(p))
    c.connect(wait_timeout=5.0)
    assert c.is_connected()
    c.publish_sensor("test", "reading", payload={"value": 0})
    assert wait_for(lambda: len(broker.received_on(SENSOR)) == 1)

    broker.stop()                                   # Mosquitto goes down
    assert wait_for(lambda: not c.is_connected())
    for i in range(1, 2000):                        # ~a minute of readings
        c.publish_sensor("test", "reading", payload={"value": i})
    for i in range(3):
        c.publish_status("test", "thing", payload={"n": i})
    c.publish(COMMAND, {"go": "late"})
    assert c._client._out_messages == {} or len(c._client._out_messages) < 5

    broker.start()                                  # … and comes back
    assert wait_for(c.is_connected, timeout=5)
    assert wait_for(lambda: got == [{"go": "late"}])
    # Re-subscribed with the qos it was asked for (paho's default would be 0).
    assert sum(1 for s in broker.subscriptions
               if s == (c._client_id, "xsphere/commands/test/+", 1)) == 2
    assert [json.loads(p) for p in broker.received_on(STATUS)] == [{"n": 2}]
    assert [json.loads(p) for p in broker.received_on(SENSOR)] == [{"value": 0}]

    c.publish_sensor("test", "reading", payload={"value": "fresh"})
    assert wait_for(lambda: len(broker.received_on(SENSOR)) == 2)


def test_held_commands_are_capped_oldest_first(broker, make_client):
    port = _free_port()
    c = make_client(port, held_max=3)
    c.connect(wait_timeout=3.0)
    for i in range(5):
        c.publish(COMMAND, {"i": i})
    assert c.outage_summary()["overflow"] == 2
    broker.port = port
    broker.start()
    assert wait_for(lambda: len(broker.received_on(COMMAND)) == 3)
    assert [json.loads(p)["i"] for p in broker.received_on(COMMAND)] == [2, 3, 4]


def test_unreachable_broker_logs_a_summary_not_a_line_per_publish(broker, make_client, caplog):
    port = _free_port()
    c = make_client(port)
    with caplog.at_level(logging.WARNING, logger="slowcontrol.core.mqtt"):
        c.connect(wait_timeout=3.0)
        assert len(caplog.records) == 1             # "not reachable — carrying on"
        assert "carrying on" in caplog.records[0].getMessage()
        caplog.clear()
        for i in range(500):
            c.publish_sensor("test", "reading", payload={"value": i})
            c.publish_status("test", "thing", payload={"n": i})
    assert len(caplog.records) == 0


# ---------------------------------------------------------------------------
# The watchdog's verdicts
# ---------------------------------------------------------------------------

class FakeMqtt:
    host, port = "broker", 1883

    def __init__(self):
        self.since_ok = 0.0
        self.broker_up = True
        self.connected = True
        self.probes = 0

    def seconds_since_publish_ok(self):
        return self.since_ok

    def probe_broker(self):
        self.probes += 1
        return self.broker_up

    def is_connected(self):
        return self.connected

    def seconds_disconnected(self):
        return 0.0 if self.connected else self.since_ok

    def outage_summary(self):
        return {"retained_topics": 3, "held_now": 0, "dropped_sensor": 99}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def dog():
    m, clock = FakeMqtt(), Clock()
    return m, clock, wd.MqttWatchdog(m, timeout_s=60, grace_s=60, clock=clock)


def step(m, clock, dog, dt=10.0):
    clock.t += dt
    m.since_ok += dt
    return dog.check()


def test_a_healthy_client_is_ok_and_never_probes(dog):
    m, clock, w = dog
    for _ in range(20):
        clock.t += 10
        assert w.check() == wd.OK
    assert m.probes == 0


def test_an_absent_broker_never_restarts_the_service(dog, caplog):
    m, clock, w = dog
    m.broker_up, m.connected = False, False
    verdicts = []
    with caplog.at_level(logging.WARNING, logger="slowcontrol.core.mqtt_watchdog"):
        for _ in range(int(22 * 60 / 10)):          # the 22-minute backup
            verdicts.append(step(m, clock, w))
    assert wd.WEDGED not in verdicts
    assert verdicts[:7] == [wd.OK] * 6 + [wd.BROKER_AWAY]
    assert set(verdicts[7:]) == {wd.BROKER_AWAY}
    # One line a minute, not one per heartbeat.
    assert 20 <= len(caplog.records) <= 23

    m.broker_up = True                              # back: paho reconnects…
    assert step(m, clock, w) == wd.RECONNECTING
    m.since_ok, m.connected = 0.0, True             # …and publishes again
    assert w.check() == wd.OK


def test_a_wedged_client_with_the_broker_up_restarts_the_service(dog):
    m, clock, w = dog                               # 2026-06-07: socket up, rc=15
    verdicts = [step(m, clock, w) for _ in range(13)]
    assert verdicts[:7] == [wd.OK] * 6 + [wd.RECONNECTING]
    assert set(verdicts[7:12]) == {wd.RECONNECTING}
    assert verdicts[12] == wd.WEDGED
    # 130 s after the last good publish: past the 60 s timeout, then 60 s of
    # the broker answering while this client still could not publish.
    assert m.since_ok == 130


def test_the_grace_restarts_when_the_broker_drops_out_again(dog):
    m, clock, w = dog
    m.since_ok = 100.0
    assert w.check() == wd.RECONNECTING
    assert step(m, clock, w, 50) == wd.RECONNECTING
    m.broker_up = False
    assert step(m, clock, w) == wd.BROKER_AWAY
    m.broker_up = True
    assert step(m, clock, w, 50) == wd.RECONNECTING  # grace counted afresh…
    assert step(m, clock, w, 50) == wd.RECONNECTING
    assert step(m, clock, w) == wd.WEDGED            # …60 s from here


def test_timeout_zero_disables_the_watchdog():
    m = FakeMqtt()
    m.since_ok, m.broker_up = 1e6, True
    assert wd.MqttWatchdog(m, timeout_s=0, grace_s=60).check() == wd.OK
    assert m.probes == 0


# ---------------------------------------------------------------------------
# Watchdog + real client + stub broker
# ---------------------------------------------------------------------------

def test_watchdog_on_a_real_client_outage_then_a_wedge(broker, make_client):
    broker.start()
    c = make_client(broker.port)
    c.connect(wait_timeout=5.0)
    w = wd.MqttWatchdog(c, timeout_s=0.5, grace_s=1.5)

    def beat():
        c.publish_status("service", "heartbeat", payload={"uptime_s": 1})
        return w.check()

    assert beat() == wd.OK
    broker.stop()
    assert wait_for(lambda: not c.is_connected())
    end = time.monotonic() + 3.0                    # 6× the timeout, 2× the grace
    verdicts = []
    while time.monotonic() < end:
        verdicts.append(beat())
        time.sleep(0.1)
    assert wd.BROKER_AWAY in verdicts and wd.WEDGED not in verdicts

    broker.start()
    assert wait_for(c.is_connected, timeout=5)
    assert beat() == wd.OK

    # Now wedge the client the way paho was on 2026-06-07: connected, but
    # every publish comes back MQTT_ERR_QUEUE_SIZE.
    real_publish = c._client.publish

    def queue_full(*a, **k):
        info = paho.MQTTMessageInfo(0)
        info.rc = paho.MQTT_ERR_QUEUE_SIZE
        return info
    c._client.publish = queue_full
    try:
        end = time.monotonic() + 5.0
        verdict = None
        while time.monotonic() < end and verdict != wd.WEDGED:
            verdict = beat()
            time.sleep(0.1)
        assert verdict == wd.WEDGED
    finally:
        c._client.publish = real_publish
