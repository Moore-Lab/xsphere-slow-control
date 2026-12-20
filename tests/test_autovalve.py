"""
Offline tests for the optional Python autovalve controller
(slowcontrol/controllers/autovalve.py; `autovalve.enabled: false` in
config.yaml — the PLC ladder owns autofill).

    python -m pytest tests/test_autovalve.py -q      (from the repo root)

Until 2026-12-20 the controller republished {"raw", "filtered"} on the same
xsphere/sensors/level/{vessel} topic it subscribes to, so with it enabled
every reading fed itself back forever.  These tests run it on a bus that,
like the broker, hands every publish to every matching subscriber.
"""

import json
import time
import uuid

import paho.mqtt.client as paho
import pytest

from slowcontrol.controllers.autovalve import AutovalveController
from slowcontrol.core.config import ServiceConfig
from slowcontrol.core.mqtt import MqttClient

LEVEL = "xsphere/sensors/level/{}"
VIEW = "xsphere/status/autovalve/{}"
VALVE = "xsphere/commands/valve/{}/state"


class Bus:
    """Delivers every publish to every matching subscriber at once, the way
    the broker (or the MqttClient loopback) would; refuses to recurse deeper
    than a sane bound, so a self-feeding subscriber fails the test instead of
    hanging it."""

    MAX_DEPTH = 20

    def __init__(self):
        self.subs = []
        self.log = []            # (topic, payload)
        self.depth = 0

    def publish(self, topic, payload, qos=1, retain=False):
        payload = json.loads(json.dumps(payload))
        self.log.append((topic, payload))
        self.depth += 1
        try:
            if self.depth > self.MAX_DEPTH:
                raise RecursionError(f"publish loop on {topic}")
            for pattern, cb in list(self.subs):
                if paho.topic_matches_sub(pattern, topic):
                    cb(topic, payload)
        finally:
            self.depth -= 1

    def publish_status(self, *parts, payload, retain=True):
        self.publish("xsphere/status/" + "/".join(parts), payload, retain=retain)

    def publish_sensor(self, *parts, payload, retain=False):
        self.publish("xsphere/sensors/" + "/".join(parts), payload, retain=retain)

    def subscribe(self, topic, callback, qos=1):
        self.subs.append((topic, callback))

    def on(self, topic):
        return [p for t, p in self.log if t == topic]


@pytest.fixture
def cfg():
    c = ServiceConfig()
    c.autovalve.enabled = True
    return c


@pytest.fixture
def av(cfg):
    bus = Bus()
    ctl = AutovalveController(cfg, bus)
    ctl.start()
    yield bus, ctl
    ctl.stop()


def test_a_reading_is_taken_once_and_the_view_goes_to_its_own_topic(av):
    bus, _ = av
    bus.publish(LEVEL.format("ballast"), {"raw": 1.0})      # the GHS ESP32
    assert bus.on(LEVEL.format("ballast")) == [{"raw": 1.0}]  # nothing republished there
    assert bus.on(VIEW.format("ballast")) == [
        {"raw": 1.0, "filtered": 1.0, "valve_open": 0, "auto_open": 0, "auto_close": 0}]


def test_the_plc_cryostat_level_is_left_alone(av):
    bus, _ = av
    bus.publish(LEVEL.format("cryostat"), {"raw": 2.0, "filtered": 2.1})   # PlcDriver
    assert bus.on(LEVEL.format("cryostat")) == [{"raw": 2.0, "filtered": 2.1}]
    assert bus.on(VIEW.format("cryostat"))[-1]["raw"] == 2.0


def test_auto_open_still_opens_on_a_low_level(av):
    bus, _ = av
    bus.publish("xsphere/commands/valve/ballast/auto_open", {"enabled": True})
    bus.publish(LEVEL.format("ballast"), {"raw": 0.1})       # below level_low 0.5
    assert bus.on(VALVE.format("ballast")) == [{"state": 1}]
    assert bus.on(VIEW.format("ballast"))[-1]["auto_open"] == 1
    for _ in range(5):                                        # already open: no repeats
        bus.publish(LEVEL.format("ballast"), {"raw": 0.1})
    assert bus.on(VALVE.format("ballast")) == [{"state": 1}]


def test_no_loop_through_the_real_client_while_the_broker_is_away(cfg):
    """The MqttClient's local loopback (broker away) is where a self-feeding
    subscriber would now spin: one reading must stay one reading."""
    c = MqttClient("127.0.0.1", 1, client_id=f"xsphere-test-{uuid.uuid4().hex[:8]}",
                   keepalive=10, reconnect_max_s=1)
    ctl = AutovalveController(cfg, c)
    ctl.start()
    try:
        c.connect(wait_timeout=2.0)                          # nothing listens on port 1
        assert not c.is_connected()
        c.publish(LEVEL.format("primary_xe"), {"raw": 1.2})
        time.sleep(0.5)
        s = c.outage_summary()
        # The reading reached the controller once; nothing here listens to
        # its view, which waits (retained) for the broker.
        assert s["local"] == 1
        assert s["dropped_sensor"] == 1 and s["retained_topics"] == 1
        assert list(c._held_retained) == [VIEW.format("primary_xe")]
    finally:
        ctl.stop()
        c.disconnect()
