"""
Offline tests for the LN2 dewar scale (slowcontrol/drivers/scale.py).

    python -m pytest tests/test_scale.py -q          (from the repo root)

The frames are what the real indicator answered on xbox-pi on 2026-12-21:
b"\\x020213.4\\r" to a bare "W" with 213.4 on its display, b"\\x02?a\\r" while
in motion, b"\\x02?`\\r" to anything else.
"""

import json

import paho.mqtt.client as paho
import pytest

from slowcontrol.core.config import ServiceConfig, load
from slowcontrol.drivers import scale as sc_mod
from slowcontrol.drivers.scale import KG_PER_LB, ScaleDriver, parse_frame
from slowcontrol.state import default_schema_path, load_state_schema

STABLE = b"\x020213.4\r"
MOTION = b"\x02?a\r"
WHAT = b"\x02?`\r"
SENSOR = "xsphere/sensors/scale/ln_dewar"
STATUS = "xsphere/status/scale/ln_dewar"
TARE = "xsphere/commands/scale/ln_dewar/tare"
SCALE, OTHER = "/dev/ttyUSB2", "/dev/ttyUSB3"
T0 = 1_800_000_000.0            # a whole minute: 1800000000 / 60 = 30000000


class FakeMqtt:
    def __init__(self):
        self.last = {}
        self.all = {}
        self.subs = []

    def publish(self, topic, payload, qos=1, retain=False):
        payload = json.loads(json.dumps(payload))
        self.last[topic] = payload
        self.all.setdefault(topic, []).append(payload)
        for pattern, callback in list(self.subs):
            if paho.topic_matches_sub(pattern, topic):
                callback(topic, payload)

    def publish_status(self, *parts, payload, retain=True):
        self.publish("xsphere/status/" + "/".join(parts), payload)

    def publish_sensor(self, *parts, payload, retain=False):
        self.publish("xsphere/sensors/" + "/".join(parts), payload)

    def subscribe(self, topic, callback, qos=1):
        self.subs.append((topic, callback))


class Clock:
    def __init__(self):
        self.mono = 1000.0
        self.wall = T0 + 0.5

    def monotonic(self):
        return self.mono

    def time(self):
        return self.wall


class ScaleLink:
    """The indicator on its serial cable: each "W" gets the next answer queued
    with `answer` (or the standing one); anything else gets "?`".  read()
    with nothing pending is a timeout and moves the clock on."""

    def __init__(self, clock, standing=STABLE):
        self.clock = clock
        self.standing = standing
        self.queue = []
        self.pending = b""
        self.dead = False
        self.written = []

    def answer(self, *frames):
        self.queue.extend(frames)

    @property
    def in_waiting(self):
        return len(self.pending)

    def reset_input_buffer(self):
        self.pending = b""

    def write(self, data):
        if self.dead:
            raise OSError("write failed: device disconnected")
        self.written.append(data)
        if data == b"W":
            self.pending += self.queue.pop(0) if self.queue else self.standing
        else:
            self.pending += WHAT

    def read(self, n):
        if self.dead:
            raise OSError("device reports readiness to read but returned no data")
        if not self.pending:
            self.clock.mono += 0.5          # pyserial blocks for timeout_s
            return b""
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def close(self):
        pass


class Rig:
    def __init__(self, clock, tmp_path, port="auto", unit="lb", with_scale=True):
        self.clock = clock
        self.mqtt = FakeMqtt()
        self.link = ScaleLink(clock)
        self.ports = {SCALE: self.link} if with_scale else {}
        self.plugged = {SCALE: 1}
        self.busy = set()
        self.opens = []
        self.links = [self.link]
        self.state_path = str(tmp_path / "scale_state.json")
        config = ServiceConfig()
        config.scale.enabled = True
        config.scale.port = port
        config.scale.unit = unit
        self.config = config
        self.driver = self._driver()

    def _driver(self):
        d = ScaleDriver(self.config, self.mqtt, open_link=self._open,
                        list_ports=lambda: sorted(self.ports),
                        plugged_in_at=lambda tty: self.plugged.get(tty, 0),
                        describe=lambda tty: tty, state_path=self.state_path)
        d.connect()
        return d

    def restart(self):
        self.mqtt.subs.clear()
        self.driver = self._driver()

    def plug(self, tty, link=None):
        link = link or ScaleLink(self.clock)
        link.dead = False
        self.ports[tty] = link
        self.plugged[tty] = self.plugged.get(tty, 0) + 1
        if link not in self.links:
            self.links.append(link)
        return link

    def unplug(self, tty):
        link = self.ports.pop(tty)
        link.dead = True
        return link

    def _open(self, tty):
        self.opens.append(tty)
        if tty not in self.ports:
            raise OSError(f"could not open port {tty}: No such file or directory")
        if tty in self.busy:
            raise OSError(f"Could not exclusively lock port {tty}")
        return self.ports[tty]

    def poll(self, n=1, dt=1.0):
        for _ in range(n):
            self.clock.mono += dt
            self.clock.wall += dt
            self.driver.poll()

    def to_next_minute(self):
        """Poll once a second up to and including the first poll of the next minute."""
        while True:
            before = int(self.clock.wall // 60)
            self.poll()
            if int(self.clock.wall // 60) != before:
                return

    def tare(self, payload):
        self.mqtt.publish(TARE, payload)

    @property
    def status(self):
        return self.mqtt.last[STATUS]

    @property
    def minutes(self):
        return self.mqtt.all.get(SENSOR, [])


@pytest.fixture
def rig(monkeypatch, tmp_path):
    clock = Clock()
    monkeypatch.setattr(sc_mod, "time", clock)
    r = Rig(clock, tmp_path)
    yield r
    # Only ever the weight request — never Z (zero), T (tare), U (unit), X (off).
    assert all(set(link.written) <= {b"W"} for link in r.links)


def _rig(monkeypatch, tmp_path, **kwargs):
    clock = Clock()
    monkeypatch.setattr(sc_mod, "time", clock)
    return Rig(clock, tmp_path, **kwargs)


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def test_parse_the_real_frames():
    f = parse_frame(STABLE)
    assert f.weight == 213.4 and f.unit == "" and f.status is None and not f.motion
    f = parse_frame(MOTION)
    assert f.weight is None and f.status == 0x61 and f.motion
    f = parse_frame(WHAT)
    assert f.weight is None and f.status == 0x60 and not f.motion


@pytest.mark.parametrize("raw, weight, unit", [
    (b"\x02-012.5\r", -12.5, ""),
    (b"\x02 0000.0\r", 0.0, ""),
    (b"\x02  97.35kg\r", 97.35, "kg"),
    (b"\x02213.4 lb\r", 213.4, "lb"),
    (b"noise\x020213.4\r", 213.4, ""),          # garbage before the STX is skipped
])
def test_parse_other_weight_frames(raw, weight, unit):
    f = parse_frame(raw)
    assert f.weight == weight and f.unit == unit


@pytest.mark.parametrize("raw", [
    b"", b"0213.4\r", b"\x020213.4", b"\x02?\r", b"\x02?ab\r", b"\x02abc\r",
    b"\x0212.3 oz\r", b"\x02\xff\xfe\r", b"median delta = 742.4 | pwm = 129\r\n",
])
def test_not_frames(raw):
    assert parse_frame(raw) is None


# ---------------------------------------------------------------------------
# Finding the scale
# ---------------------------------------------------------------------------

def test_finds_the_scale_and_reads_it(rig):
    rig.poll()
    assert rig.status["connected"] is True and rig.status["port"] == SCALE
    assert rig.status["error"] == "" and rig.status["unit"] == "lb"
    assert rig.status["stable"] is True and rig.status["reading"] == 213.4
    assert rig.status["reading_lb"] == 213.4
    assert rig.status["reading_kg"] == round(213.4 * KG_PER_LB, 3)
    assert rig.link.written == [b"W"]
    rig.poll(4)
    assert rig.link.written == [b"W"] * 5            # one request a second


def test_in_motion_gives_no_reading(rig):
    rig.poll()
    rig.link.answer(MOTION)
    rig.poll()
    assert rig.status["connected"] is True
    assert rig.status["stable"] is False and rig.status["reading"] is None
    assert rig.status["reading_kg"] is None and rig.status["motion"] is True
    assert rig.status["status_byte"] == 0x61
    rig.poll()
    assert rig.status["reading"] == 213.4 and rig.status["motion"] is False


def test_an_adapter_answering_something_else_is_left_alone(rig):
    other = rig.plug("/dev/ttyUSB1", ScaleLink(rig.clock, standing=b"hello\r\n"))
    rig.poll(6)
    assert rig.status["connected"] is True and rig.status["port"] == SCALE
    n = len(rig.opens)
    rig.unplug(SCALE)
    rig.poll(40)
    # The other adapter is not opened again until it is re-plugged.
    assert "/dev/ttyUSB1" not in rig.opens[n:]
    assert rig.status["connected"] is False
    assert other.written                              # it was asked, once, before
    assert set(other.written) == {b"W"}


def test_a_silent_adapter_is_asked_again_later(rig):
    rig.link.standing = b""                           # indicator switched off
    rig.poll(8)
    assert rig.status["connected"] is False
    assert rig.status["error"]
    opened = rig.opens.count(SCALE)
    rig.link.standing = STABLE                        # switched on
    rig.poll(40)
    assert rig.opens.count(SCALE) > opened
    assert rig.status["connected"] is True and rig.status["reading"] == 213.4


def test_goes_unconnected_when_the_scale_stops_answering(rig):
    rig.poll(3)
    rig.link.standing = b""
    rig.poll(5)
    assert rig.status["connected"] is True            # within stale_s
    rig.poll(10)
    assert rig.status["connected"] is False and rig.status["reading"] is None
    assert "does not answer" in rig.status["error"]
    rig.link.standing = STABLE
    rig.poll()
    assert rig.status["connected"] is True and rig.status["error"] == ""


def test_moving_the_cable_needs_nothing(rig):
    rig.poll(2)
    rig.unplug(SCALE)
    rig.poll()
    assert rig.status["connected"] is False
    rig.plug(OTHER, ScaleLink(rig.clock))
    rig.poll(5)
    assert rig.status["connected"] is True and rig.status["port"] == OTHER


def test_busy_adapter_is_skipped_and_tried_later(rig):
    rig.busy.add(SCALE)
    rig.poll(3)
    assert rig.status["connected"] is False
    rig.busy.clear()
    rig.poll(35)
    assert rig.status["connected"] is True


def test_nothing_plugged_in(monkeypatch, tmp_path):
    r = _rig(monkeypatch, tmp_path, with_scale=False)
    r.poll(3)
    assert r.status["connected"] is False
    assert "067b:23a3" in r.status["error"]
    assert SENSOR not in r.mqtt.last


def test_a_bad_unit_in_the_config_opens_nothing(monkeypatch, tmp_path):
    r = _rig(monkeypatch, tmp_path, unit="stone")
    r.poll(70)
    assert r.opens == [] and SENSOR not in r.mqtt.last
    assert "must be kg or lb" in r.status["error"]


def test_pinned_port_is_used_without_identification(monkeypatch, tmp_path):
    r = _rig(monkeypatch, tmp_path, port=SCALE)
    r.poll()
    assert r.opens == [SCALE] and r.status["connected"] is True


# ---------------------------------------------------------------------------
# The one-minute median
# ---------------------------------------------------------------------------

def test_one_point_a_minute_with_the_median(rig):
    rig.tare({"value": 250, "unit": "lb"})
    rig.poll()                                        # 0.5 s into a minute
    # Somebody steps on for a while, and the platform moves a bit.
    rig.link.answer(*([b"\x020398.0\r"] * 12 + [MOTION] * 5))
    rig.to_next_minute()
    assert len(rig.minutes) == 1
    p = rig.minutes[0]
    assert p["gross_lb"] == 213.4 and p["gross_kg"] == round(213.4 * KG_PER_LB, 3)
    assert p["tare_lb"] == 250.0 and p["tare_kg"] == round(250 * KG_PER_LB, 3)
    assert p["ln_lb"] == round(213.4 - 250, 3)
    assert p["ln_kg"] == round((213.4 - 250) * KG_PER_LB, 3)
    # 59 polls in the minute (0.5 s in, once a second): 54 stable (12 of them
    # the person), 5 in motion.
    assert p["unstable"] == 5 and p["samples"] == 54
    assert p["window_end_utc"] == "2027-01-15T08:01:00Z"
    assert rig.status["last_minute"] == p
    # Nothing in between: the live reading never reaches the sensor topic.
    rig.poll(30)
    assert len(rig.minutes) == 1


def test_median_resists_a_person_on_the_scale_for_most_of_a_minute(rig):
    rig.tare({"value": 100, "unit": "kg"})
    rig.poll()
    rig.link.answer(*([b"\x020380.0\r"] * 25))        # 25 of 60 s stood on
    rig.to_next_minute()
    assert rig.minutes[-1]["gross_lb"] == 213.4


def test_a_minute_with_too_few_stable_readings_records_no_mass(rig):
    rig.tare({"value": 120, "unit": "kg"})
    rig.poll()
    rig.link.standing = MOTION                        # the dewar being rolled on
    rig.link.answer(*([STABLE] * 4))                  # + the first poll's = 5
    rig.to_next_minute()
    p = rig.minutes[-1]
    assert p["samples"] == 5 and p["unstable"] > 50
    assert "gross_kg" not in p and "ln_kg" not in p
    assert p["tare_kg"] == 120.0                      # the tare is still recorded


def test_no_point_without_a_tare_has_no_ln(rig):
    rig.poll()
    rig.to_next_minute()
    p = rig.minutes[-1]
    assert p["gross_lb"] == 213.4
    assert "ln_kg" not in p and "tare_kg" not in p


def test_a_minute_the_scale_never_answered_publishes_nothing(rig):
    rig.link.standing = b""
    rig.poll()
    rig.to_next_minute()
    rig.to_next_minute()
    assert rig.minutes == []


def test_kg_indicator(monkeypatch, tmp_path):
    r = _rig(monkeypatch, tmp_path, unit="kg")
    r.link.standing = b"\x020096.8\r"
    r.tare({"value": 200, "unit": "lb"})
    r.poll()
    r.to_next_minute()
    p = r.minutes[-1]
    assert p["gross_kg"] == 96.8 and p["gross_lb"] == round(96.8 / KG_PER_LB, 3)
    assert p["ln_kg"] == round(96.8 - 200 * KG_PER_LB, 3)
    assert p["ln_lb"] == round(96.8 / KG_PER_LB - 200, 3)


def test_a_frame_that_names_its_unit_wins_over_the_config(rig):
    rig.link.standing = b"\x02 96.80kg\r"
    rig.poll()
    assert rig.status["reading_kg"] == 96.8
    assert rig.status["reading_lb"] == round(96.8 / KG_PER_LB, 3)
    assert "indicator says kg" in rig.status["note"]


# ---------------------------------------------------------------------------
# The tare
# ---------------------------------------------------------------------------

def test_tare_in_kg_and_in_lb(rig):
    rig.tare({"value": 117.5, "unit": "kg"})
    s = rig.status
    assert s["tare_kg"] == 117.5 and s["tare_lb"] == round(117.5 / KG_PER_LB, 3)
    assert s["tare_value"] == 117.5 and s["tare_unit"] == "kg"
    assert s["last_tare"]["ok"] is True and s["tare_set_utc"]
    rig.tare({"value": "265", "unit": "LBS"})
    s = rig.status
    assert s["tare_lb"] == 265.0 and s["tare_unit"] == "lb"
    assert s["tare_kg"] == round(265 * KG_PER_LB, 3)


@pytest.mark.parametrize("payload, why", [
    ({"value": 120}, "unit"),
    ({"value": 120, "unit": "stone"}, "unit"),
    ({"value": -1, "unit": "kg"}, "≥ 0"),
    ({"value": "nan", "unit": "kg"}, "finite"),
    ({"value": float("inf"), "unit": "lb"}, "finite"),
    ({"value": "abc", "unit": "kg"}, "number"),
    ({"value": True, "unit": "kg"}, "number"),
    ({"value": None, "unit": "kg"}, "number"),
    ({"value": "", "unit": "kg"}, "number"),
    ({"value": 5000, "unit": "lb"}, "max_tare_kg"),
    ("120 kg", "expected"),
])
def test_bad_tares_are_refused_and_change_nothing(rig, payload, why):
    rig.tare({"value": 100, "unit": "kg"})
    rig.mqtt.publish(TARE, payload)
    s = rig.status
    assert s["tare_kg"] == 100.0 and s["tare_unit"] == "kg"
    assert s["last_tare"]["ok"] is False and why in s["last_tare"]["text"]


def test_zero_tare_is_allowed(rig):
    rig.tare({"value": 0, "unit": "kg"})
    assert rig.status["tare_kg"] == 0.0 and rig.status["last_tare"]["ok"] is True


def test_the_tare_survives_a_restart(rig):
    rig.tare({"value": 265.5, "unit": "lb"})
    with open(rig.state_path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["tare_value"] == 265.5 and saved["tare_unit"] == "lb"
    rig.restart()
    rig.poll()
    assert rig.status["tare_value"] == 265.5 and rig.status["tare_unit"] == "lb"
    assert rig.driver.tare()[1] == 265.5


def test_a_spoilt_state_file_means_no_tare(rig):
    with open(rig.state_path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    rig.restart()
    rig.poll()
    assert rig.status["tare_kg"] is None


# ---------------------------------------------------------------------------
# Wiring: config, registry, Telegraf, the Control page's / DAQ's route
# ---------------------------------------------------------------------------

def test_shipped_config():
    cfg = load("slowcontrol/config.yaml")
    assert cfg.scale.enabled and cfg.scale.port == "auto"
    assert cfg.scale.usb_id == "067b:23a3" and cfg.scale.baud_rate == 9600
    assert cfg.scale.unit == "kg" and cfg.scale.name == "ln_dewar"   # Lucas, 2026-12-21
    assert cfg.scale.window_s == 60 and cfg.scale.min_samples == 10


def _build_payload(tmpl, value):
    # The Control page's buildPayload() / the DAQ's build_payload().
    return {k: (value if v == "$value" else (1 if value else 0) if v == "$value01" else v)
            for k, v in tmpl.items()}


def test_registry_tare_controls_reach_the_driver(rig):
    schema = load_state_schema(default_schema_path("slowcontrol/config.yaml"))
    by_id = {s.id: s for s in schema.states}
    for sid in ("scale_connected", "scale_stable", "scale_live_kg", "scale_live_lb",
                "scale_gross_kg", "scale_gross_lb", "scale_tare_kg", "scale_tare_lb",
                "scale_ln_kg", "scale_ln_lb", "scale_samples"):
        assert sid in by_id, sid
    for sid, unit, value in (("scale_tare_kg", "kg", 117.5), ("scale_tare_lb", "lb", 259.0)):
        ctl = by_id[sid].control
        assert ctl.topic == TARE
        rig.mqtt.publish(ctl.topic, _build_payload(dict(ctl.payload), value))
        assert rig.status["tare_unit"] == unit and rig.status["tare_value"] == value
    # Every key the registry reads is one the driver publishes.
    rig.poll()
    rig.to_next_minute()
    rig.tare({"value": 100, "unit": "kg"})
    for s in schema.states:
        if s.id.startswith("scale_") and s.source is not None:
            payload = rig.mqtt.last[s.source.topic]
            assert all(k in payload for k in s.source.keys), (s.id, s.source.keys)


def test_telegraf_stores_the_minute_point_and_aicontrol_can_find_it():
    pytest.importorskip("tomllib")
    from aicontrol.history import build_history_map
    entries, unavailable = build_history_map("slowcontrol/state.yaml", "telegraf/telegraf.conf")
    for sid, field in (("scale_gross_kg", "gross_kg"), ("scale_gross_lb", "gross_lb"),
                       ("scale_ln_kg", "ln_kg"), ("scale_ln_lb", "ln_lb"),
                       ("scale_samples", "samples")):
        assert entries[sid]["measurement"] == "scale", sid
        assert entries[sid]["field"] == field and entries[sid]["topic"] == SENSOR
    # The 1 Hz status topic (live reading, tare as set) is not stored.
    assert "not stored" in unavailable["scale_live_kg"]
    import tomllib
    with open("telegraf/telegraf.conf", "rb") as fh:
        conf = tomllib.load(fh)
    scale_inputs = [i for i in conf["inputs"]["mqtt_consumer"]
                    if i.get("topics") == ["xsphere/sensors/scale/+"]]
    assert len(scale_inputs) == 1
    paths = {f["path"] for f in scale_inputs[0]["json_v2"][0]["field"]}
    assert paths == {"gross_kg", "gross_lb", "tare_kg", "tare_lb", "ln_kg", "ln_lb",
                     "samples", "unstable"}


def test_service_starts_the_driver():
    with open("slowcontrol/core/service.py", encoding="utf-8") as fh:
        src = fh.read()
    assert "ScaleDriver(self._config, self._mqtt)" in src and "config.scale.enabled" in src
