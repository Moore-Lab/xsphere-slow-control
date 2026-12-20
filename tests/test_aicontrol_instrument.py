"""
Instrument On/Off in the AI control service (2026-12-20): the DAQ's signed
grant, suspensions that restore within the window, the turbo group, the
sign-in hand-off and the endpoints for the DAQ.

    python -m pytest tests/test_aicontrol_instrument.py -q      (from the repo root)

The DAQ is a fake fetch function that signs grants with the contract's test
secret; slowcontrol is the FakeSlowcontrol of test_aicontrol_actions plus a
fake turbovac driver.  The fake clock drives both the wall clock and the
monotonic one.
"""

import copy
import hashlib
import hmac
import json
import os
import stat
from pathlib import Path

import pytest

from aicontrol.app import Service, create_app
from aicontrol.arms import GROUPS, RESTORE_SETTLE_S
from aicontrol.bus import LoopbackTransport, is_allowed_command
from aicontrol.config import ConfigError, Settings
from aicontrol.instrument import (MAX_VALID_S, SESSION_COOKIE, GrantError, HandoffError,
                                  NonceStore, SecretFile, b64url_encode, canonical, check_grant,
                                  grant_signature, groups_document, verify_handoff)
from aicontrol.rails import RAILS_VERSION, RailsStore, default_rails
from aicontrol.tools import WRITE_TOOLS
from aicontrol.zones import TURBOS
from test_aicontrol_actions import (Clock, FakeSlowcontrol, assert_ok, assert_refused,
                                    full_rails)

SECRET = "0123456789abcdef" * 4

#: The contract's test vector (xsphere-daq docs/instrument.md), verbatim.
VECTOR_TEXT = """{"v": 1, "issuer": "xsphere-daq", "seq": 7, "issued_ts": 1797753600.0,
 "issued_utc": "2026-12-20T08:00:00Z", "valid_s": 60.0, "on": true,
 "since_utc": "2026-12-20T07:00:00Z", "by": "Test Person",
 "slow": {"heaters": true, "ln2": true, "pneumatic": false, "turbo": false},
 "daq": {"nebulizer": true, "laser": true},
 "sig": "6d484f7e40464bb4750288bbf6742ae5531f0dfb6f1cdd0a304c53e6269c7c85"}"""
VECTOR = json.loads(VECTOR_TEXT)
VECTOR_TS = 1797753600.0


def sign(body, secret=SECRET):
    return dict(body, sig=grant_signature(body, secret.encode("ascii")))


# ──────────────────────────────────────────────────────────────────────────
# The grant on its own
# ──────────────────────────────────────────────────────────────────────────

def test_the_contract_test_vector_signs_and_checks():
    body = {k: v for k, v in VECTOR.items() if k != "sig"}
    assert grant_signature(body, SECRET.encode()) == VECTOR["sig"]
    g = check_grant(VECTOR, SECRET.encode(), now=VECTOR_TS)
    assert g["seq"] == 7 and g["on"] is True and g["slow"]["turbo"] is False
    # The exact bytes the DAQ signed (re-serialising the parsed JSON).
    assert canonical(body).startswith(b'{"by":"Test Person","daq":{"laser":true')


def test_the_test_vector_through_the_grant_state(tmp_path):
    secret = tmp_path / "s"
    secret.write_text(SECRET + "\n", encoding="utf-8")
    clock = Clock(VECTOR_TS + 5)
    from aicontrol.instrument import GrantState
    gs = GrantState(SecretFile(secret, check_mode=False), "http://daq/grant",
                    fetch=lambda: VECTOR_TEXT.encode(), clock=clock)
    assert gs.poll_once() is True
    assert gs.allows("heaters") and gs.allows("ln2")
    assert not gs.allows("pneumatic") and not gs.allows("turbo")
    assert gs.view()["by"] == "Test Person" and gs.view()["grant_age_s"] == 5.0


@pytest.mark.parametrize("change", [
    {"on": False}, {"seq": 8}, {"slow": {"heaters": True, "ln2": True, "pneumatic": True,
                                         "turbo": False}}, {"valid_s": 61.0}])
def test_a_changed_field_is_a_forged_grant(change):
    doc = dict(VECTOR, **change)
    with pytest.raises(GrantError) as e:
        check_grant(doc, SECRET.encode(), now=VECTOR_TS)
    assert e.value.kind == "forged"


def test_the_wrong_secret_is_a_forged_grant():
    with pytest.raises(GrantError) as e:
        check_grant(VECTOR, ("f" * 64).encode(), now=VECTOR_TS)
    assert e.value.kind == "forged"


@pytest.mark.parametrize("sig", [None, 7, "", "6D484F7E" * 8, "z" * 64, VECTOR["sig"][:-1]])
def test_a_missing_or_malformed_signature(sig):
    doc = dict(VECTOR, sig=sig)
    with pytest.raises(GrantError) as e:
        check_grant(doc, SECRET.encode(), now=VECTOR_TS)
    assert e.value.kind == "malformed"


@pytest.mark.parametrize("skew, ok", [(-60.0, True), (60.0, True), (60.5, False),
                                      (-60.5, False), (3600.0, False)])
def test_a_stale_or_future_grant(skew, ok):
    if ok:
        check_grant(VECTOR, SECRET.encode(), now=VECTOR_TS + skew)
        return
    with pytest.raises(GrantError) as e:
        check_grant(VECTOR, SECRET.encode(), now=VECTOR_TS + skew)
    assert e.value.kind == "stale"


def test_a_lower_seq_is_refused_and_an_equal_seq_only_if_not_older():
    key = SECRET.encode()
    with pytest.raises(GrantError) as e:
        check_grant(VECTOR, key, now=VECTOR_TS, floor=(8, VECTOR_TS - 100))
    assert e.value.kind == "old_seq"
    with pytest.raises(GrantError) as e:
        check_grant(VECTOR, key, now=VECTOR_TS, floor=(7, VECTOR_TS + 1))
    assert e.value.kind == "replay"
    assert check_grant(VECTOR, key, now=VECTOR_TS, floor=(7, VECTOR_TS))["seq"] == 7
    assert check_grant(VECTOR, key, now=VECTOR_TS, floor=(6, VECTOR_TS + 5))["seq"] == 7


@pytest.mark.parametrize("change, needle", [
    ({"valid_s": MAX_VALID_S + 1}, "valid_s"), ({"valid_s": 0}, "valid_s"),
    ({"on": 1}, "on must be"), ({"slow": {"heaters": 1}}, "slow must"),
    ({"v": 2}, "v must be 1"), ({"seq": -1}, "seq must"), ({"seq": True}, "seq must"),
    ({"issuer": "someone"}, "issuer"), ({"issued_ts": "now"}, "issued_ts"),
    ({"by": 5}, "by must")])
def test_a_signed_but_malformed_grant(change, needle):
    body = {k: v for k, v in VECTOR.items() if k != "sig"}
    body.update(change)
    with pytest.raises(GrantError) as e:
        check_grant(sign(body), SECRET.encode(), now=VECTOR_TS)
    assert e.value.kind == "malformed" and needle in e.value.text


# ──────────────────────────────────────────────────────────────────────────
# Rig: the service in grant mode, a fake DAQ, a fake turbovac driver
# ──────────────────────────────────────────────────────────────────────────

class FakeDaq:
    """The DAQ's GET /instrument/api/grant."""

    def __init__(self, clock, secret=SECRET):
        self.clock = clock
        self.secret = secret
        self.seq = 7
        self.on = True
        self.by = "Test Person"
        self.slow = {g: True for g in GROUPS}
        self.valid_s = 60.0
        self.fail = None            # an exception to raise instead of answering
        self.raw = None             # bytes to answer instead
        self.calls = 0

    def change(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.seq += 1

    def grant(self, **over):
        now = self.clock()
        body = {"v": 1, "issuer": "xsphere-daq", "seq": self.seq, "issued_ts": round(now, 3),
                "issued_utc": "x", "valid_s": self.valid_s, "on": self.on,
                "since_utc": "2026-12-20T07:00:00Z" if self.on else None,
                "by": self.by if self.on else None, "slow": dict(self.slow),
                "daq": {"nebulizer": True}}
        body.update(over)
        return sign(body, self.secret)

    def __call__(self):
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        if self.raw is not None:
            return self.raw
        return json.dumps(self.grant()).encode()


def rails_with_turbo():
    doc = full_rails()
    for p in TURBOS:
        doc["turbo"]["pumps"][p] = {"may_start": True, "may_stop": True, "may_set_mode": True,
                                    "min_interval_s": 30}
    return doc


class GrantRig:
    def __init__(self, tmp_path, *, restore_window_s=300.0, grace_s=180.0, alive_ago=0.0,
                 mode="grant", rails=True, write_secret=True):
        self.tmp = tmp_path
        self.clock = Clock()
        self.transport = LoopbackTransport()
        self.secret_path = tmp_path / "instrument.secret"
        if write_secret:
            self.secret_path.write_text(SECRET + "\n", encoding="utf-8")
        if alive_ago is not None:
            (tmp_path / "continuity.json").write_text(
                json.dumps({"alive_ts": self.clock() - alive_ago, "suspensions": {}}),
                encoding="utf-8")
        self.settings = Settings(state_dir=tmp_path, instrument_mode=mode,
                                 secret_path=self.secret_path, restore_window_s=restore_window_s,
                                 grant_grace_s=grace_s)
        self.daq = FakeDaq(self.clock)
        self.svc = Service(self.settings, self.transport, clock=self.clock, history=None,
                           confirm_timeout_s=0.3, nge_timeout_s=0.3, grant_fetch=self.daq,
                           check_secret_mode=False)
        self.fake = FakeSlowcontrol(self.transport, self.clock)
        self.turbo = {p: {"connected": True, "pinned": True, "control_allowed": True,
                          "control_enabled": 1, "mode": "local", "event": None} for p in TURBOS}
        self.turbo_sens = {p: {"state": "normal", "frequency_hz": 1200, "remote": 0,
                               "drive_on": 1} for p in TURBOS}
        self.turbo_gate = {"enabled": 1, "since_utc": None, "refused": 0,
                           "control_allowed": True}
        self.turbo_obeys = True
        self.transport.add_responder("xsphere/commands/turbo/#", self._on_turbo)
        self.svc.start(threads=False)
        self.clock.advance(600)                     # a full write-token bucket
        self.fake.start()
        self.publish_turbo()
        if rails:
            ok, err, _ = self.svc.rails.replace(rails_with_turbo(), self.svc.rails.revision,
                                                "test")
            assert ok, err
        self.svc.grant.poll_once()
        self.svc.supervisor.tick()
        self.transport.clear()

    # fake turbovac --------------------------------------------------------
    def publish_turbo(self):
        for p in TURBOS:
            self.fake.pub(f"xsphere/status/turbo/{p}", self.turbo[p])
            self.fake.pub(f"xsphere/sensors/turbo/{p}", self.turbo_sens[p])
        self.fake.pub("xsphere/status/turbo_control", self.turbo_gate)

    def _on_turbo(self, topic, payload, _t):
        pump = topic.split("/")[3]
        if self.turbo_gate["enabled"] != 1:
            return
        self.turbo[pump]["mode"] = payload.get("mode")
        if self.turbo_obeys and payload.get("mode") in ("on", "off"):
            self.turbo_sens[pump]["remote"] = 1
        for _ in range(2):
            self.publish_turbo()

    # driving ----------------------------------------------------------------
    def step(self, dt=1.0, *, grant=True, poll=True):
        self.clock.advance(dt)
        if poll:
            self.fake.poll()
            self.publish_turbo()
            self.fake.pub("xsphere/status/interlocks", self.fake.interlocks)
        if grant:
            self.svc.grant.poll_once()
        self.svc.supervisor.tick()

    def run(self, seconds, dt=5.0, **kw):
        t = 0.0
        while t < seconds - 1e-9:
            self.step(dt, **kw)
            t += dt

    def call(self, tool, args):
        return self.svc.registry.call(tool, args)

    def cmds(self):
        return [(t, p) for t, p, _q, _r in self.transport.published_to("xsphere/commands/#")]

    def in_force(self):
        return [g for g in GROUPS if self.svc.arms.is_armed(g)]

    def kinds(self):
        return [e["kind"] for e in self.svc.audit.recent(500)][::-1]

    def details(self, kind=None):
        return [e["detail"] for e in self.svc.audit.recent(500)[::-1]
                if kind is None or e["kind"] == kind]

    def setpoint(self, zone="top"):
        return {"setpoints": {zone: 166.0}, "reason": "test"}


@pytest.fixture
def rig(tmp_path):
    return GrantRig(tmp_path)


# ──────────────────────────────────────────────────────────────────────────
# What a write needs
# ──────────────────────────────────────────────────────────────────────────

def test_a_fresh_grant_with_the_box_ticked_lets_the_write_through(rig):
    assert rig.in_force() == list(GROUPS)
    assert_ok(rig.call("set_heater_setpoints", rig.setpoint()))
    assert rig.cmds() == [("xsphere/commands/pid/top/setpoint", {"value_k": 166.0})]


def test_instrument_off_refuses_every_group(rig):
    rig.daq.change(on=False)
    rig.step()
    assert rig.in_force() == []
    out = assert_refused(rig.call("set_heater_setpoints", rig.setpoint()),
                         "the instrument is OFF on the DAQ", "turn the instrument ON",
                         "http://192.168.8.198:8000/instrument/")
    assert out["published"] == [] and rig.cmds() == []
    view = rig.svc.arms.instrument_view()
    assert view["on"] is False and view["why"] == "the instrument is OFF on the DAQ"
    assert "the DAQ turned the instrument OFF" in " ".join(rig.details("instrument"))


def test_an_unticked_box_refuses_only_its_group_and_names_the_box(rig):
    rig.daq.change(slow=dict(rig.daq.slow, turbo=False, ln2=False))
    rig.step()
    assert rig.in_force() == ["heaters", "pneumatic"]
    assert_refused(rig.call("set_turbo_mode", {"pump": "ghs", "mode": "on", "reason": "r"}),
                   "“Turbo pumps” is not ticked on the DAQ's Instrument page",
                   "Ask a person to tick “Turbo pumps”")
    assert_refused(rig.call("set_ln2_valve", {"vessel": "cryostat", "open": True,
                                              "reason": "r"}), "“LN2 valves” is not ticked")
    assert_ok(rig.call("set_heater_setpoints", rig.setpoint()))
    why = rig.svc.arms.instrument_view()["why"]
    assert "ln2:" in why and "turbo:" in why and "heaters" not in why


def test_a_group_the_grant_does_not_name_is_off(rig):
    rig.daq.change(slow={"heaters": True})
    rig.step()
    assert rig.in_force() == ["heaters"]


def test_a_forged_grant_is_never_trusted(tmp_path):
    rig = GrantRig(tmp_path)
    rig.daq.secret = "f" * 64                 # signed with another key from now on
    rig.daq.change(on=True)
    rig.run(65)
    assert rig.in_force() == []
    out = assert_refused(rig.call("set_heater_setpoints", rig.setpoint()),
                         "no fresh grant from the DAQ", "forged",
                         "tell a person that the DAQ's signed grant is not reaching the Pi")
    assert out["published"] == []
    problems = [d for d in rig.details("instrument") if "not trusted (forged)" in d]
    assert len(problems) == 1                  # audited once, not every poll


def test_a_forged_grant_at_start_gives_nothing(tmp_path):
    secret = tmp_path / "s"
    secret.write_text(SECRET, encoding="utf-8")
    clock = Clock()
    from aicontrol.instrument import GrantState
    forger = FakeDaq(clock, secret="e" * 64)
    gs = GrantState(SecretFile(secret, check_mode=False), "u",
                    fetch=lambda: json.dumps(forger.grant()).encode(), clock=clock)
    assert gs.poll_once() is False and gs.last_problem["kind"] == "forged"
    assert not any(gs.allows(g) or gs.wanted(g) for g in GROUPS)


def test_a_lower_seq_after_an_accepted_grant_is_refused(rig):
    rig.daq.seq = 3                            # the DAQ "goes back" (a replayed old grant)
    rig.run(65)
    assert rig.in_force() == []
    assert rig.svc.grant.last_problem["kind"] == "old_seq"
    assert_refused(rig.call("set_heater_setpoints", rig.setpoint()), "lower than the last")


def test_a_stale_grant_refuses_at_once(rig):
    rig.daq.fail = OSError("connection refused")
    rig.run(60, grant=True)                    # 60 s since the last trusted one: still fresh
    assert rig.in_force() == list(GROUPS)
    rig.step(5)
    assert rig.in_force() == []
    out = assert_refused(rig.call("set_heater_setpoints", rig.setpoint()),
                         "no fresh grant from the DAQ", "connection refused")
    assert out["published"] == []
    why = rig.svc.arms.instrument_view()["why"]        # said once, not per group
    assert why.startswith("no fresh grant from the DAQ") and "heaters:" not in why
    assert "running ramps are paused and stop at" in why


def test_the_secret_missing_gives_nothing_and_says_so(tmp_path):
    rig = GrantRig(tmp_path, write_secret=False)
    assert rig.in_force() == []
    view = rig.svc.arms.instrument_view()
    assert view["available"] is False
    assert "not installed" in view["secret"] and "not installed" in view["why"]


# ──────────────────────────────────────────────────────────────────────────
# The grace time: pause, then tear down
# ──────────────────────────────────────────────────────────────────────────

def start_ramp(rig, target=175.0, rate=1.0):
    assert_ok(rig.call("start_heater_ramp", {"targets": {"top": target},
                                             "rate_k_per_min": rate, "reason": "warm up"}))
    rig.step(60)
    rig.svc.ramps.tick()
    assert rig.cmds()[-1] == ("xsphere/commands/pid/top/setpoint", {"value_k": 166.0})


def test_a_short_grant_gap_pauses_a_ramp_and_resumes_it_without_a_jump(rig):
    start_ramp(rig)
    rig.daq.fail = OSError("timed out")
    for _ in range(6):                         # the last grant is still fresh for 60 s
        rig.step(10)
        rig.svc.ramps.tick()
    assert not rig.svc.arms.paused("heaters")
    n = len(rig.cmds())
    sp = rig.cmds()[-1][1]["value_k"]
    for _ in range(6):                         # 70-120 s without a trusted grant
        rig.step(10)
        rig.svc.ramps.tick()
    assert len(rig.cmds()) == n, "no step without a fresh grant"
    assert [r["zone"] for r in rig.svc.ramps.status()] == ["top"]
    assert rig.svc.ramps.status()[0]["paused"] is True
    assert rig.svc.arms.paused("heaters")
    assert any("ramps paused" in d for d in rig.details("instrument"))
    rig.daq.fail = None
    rig.step(10)
    rig.svc.ramps.tick()
    t, p = rig.cmds()[-1]
    assert t == "xsphere/commands/pid/top/setpoint"
    # 1 K/min for the 10 s since the pause ended, not a minute's worth.
    assert sp < p["value_k"] <= sp + 1.0 * 10.0 / 60.0 + 1e-6
    assert rig.svc.ramps.status()[0]["paused"] is False


def test_no_grant_for_the_grace_time_tears_down_but_moves_nothing(rig):
    start_ramp(rig)
    rig.daq.fail = OSError("timed out")
    for _ in range(6):                         # still fresh: the ramp steps
        rig.step(10)
        rig.svc.ramps.tick()
    n = len(rig.cmds())
    for _ in range(11):                        # to 170 s: paused
        rig.step(10)
        rig.svc.ramps.tick()
    assert rig.svc.ramps.status() != []
    for _ in range(2):                         # past 180 s
        rig.step(10)
        rig.svc.ramps.tick()
    assert rig.svc.ramps.status() == []
    assert len(rig.cmds()) == n, "tearing down moves no hardware"
    assert any("torn down" in d for d in rig.details("instrument"))
    assert any("ramp top" in d and "stopped" in d for d in rig.details("ramp"))
    # A trusted grant later brings the groups back (it is a person's standing
    # decision); the ramp does not restart.
    rig.daq.fail = None
    rig.step(1)
    assert rig.in_force() == list(GROUPS)
    assert rig.svc.ramps.status() == []


def test_instrument_off_stops_ramps_at_once(rig):
    start_ramp(rig)
    rig.daq.change(on=False)
    rig.step(1)
    assert rig.svc.ramps.status() == []


def test_unticking_heaters_stops_ramps_at_once(rig):
    start_ramp(rig)
    rig.daq.change(slow=dict(rig.daq.slow, heaters=False))
    rig.step(1)
    assert rig.svc.ramps.status() == []


# ──────────────────────────────────────────────────────────────────────────
# Suspensions: restore within the window, latch past it
# ──────────────────────────────────────────────────────────────────────────

def test_a_broker_blip_suspends_and_restores_by_itself(rig):
    rig.transport.set_connected(False)
    rig.transport.set_connected(True)
    assert rig.in_force() == []
    assert "lost its MQTT broker connection" in rig.svc.arms.why("ln2")
    assert_refused(rig.call("set_ln2_valve", {"vessel": "cryostat", "open": False,
                                              "reason": "r"}), "suspended", "comes back by itself")
    rig.run(RESTORE_SETTLE_S + 5, dt=1.0)
    assert rig.in_force() == list(GROUPS)
    assert "restore" in rig.kinds()


def test_a_slowcontrol_restart_suspends_and_restores_within_the_window(rig):
    rig.fake.uptime = 3                       # heartbeat uptime falls
    rig.step(1)
    assert rig.in_force() == []
    rig.fake.uptime = 4
    rig.run(20, dt=1.0)
    assert rig.in_force() == list(GROUPS)


def test_a_pv_interlock_trip_suspends_heaters_until_it_clears(rig):
    rig.fake.set_interlock(tripped=True, reasons={"3": "stale"})
    rig.step(1)
    assert rig.in_force() == ["ln2", "pneumatic", "turbo"]
    rig.run(30, dt=1.0)
    assert "heaters" not in rig.in_force(), "still tripped: no restore"
    rig.fake.set_interlock(tripped=False, reasons={})
    rig.run(15, dt=1.0)
    assert rig.in_force() == list(GROUPS)


def test_an_outage_longer_than_the_window_latches_and_needs_a_person(rig):
    rig.fake.uptime = 1
    rig.step(1)
    rig.fake.interlocks = {"rules_active": ["pid_saturated/top"], "ok": False}
    rig.run(310, dt=10.0)                      # heaters unhealthy for longer than 300 s
    assert "heaters" not in rig.in_force()
    assert rig.svc.arms.suspension("heaters")["latched"] is True
    assert "latch" in rig.kinds()
    rig.fake.interlocks = {"rules_active": [], "ok": True}
    rig.run(60, dt=5.0)
    assert "heaters" not in rig.in_force(), "a latch does not undo itself"
    assert_refused(rig.call("set_heater_setpoints", rig.setpoint()), "a person must resume it")
    # The other groups were healthy again inside the window.
    assert rig.in_force() == ["ln2", "pneumatic", "turbo"]


def test_re_ticking_on_the_daq_clears_a_latch(rig):
    rig.svc.arms.disarm("heaters", "test latch", auto=True, restorable=False)
    assert rig.svc.arms.suspension("heaters")["latched"]
    rig.daq.change(slow=dict(rig.daq.slow, heaters=False))
    rig.step(1)
    assert rig.svc.arms.suspension("heaters") is None
    rig.daq.change(slow=dict(rig.daq.slow, heaters=True))
    rig.step(1)
    assert "heaters" in rig.in_force()


def test_turning_the_instrument_off_and_on_clears_every_latch(rig):
    rig.svc.arms.disarm_all("test latch", auto=True, restorable=False)
    rig.daq.change(on=False)
    rig.step(1)
    rig.daq.change(on=True)
    rig.step(1)
    assert rig.in_force() == list(GROUPS)


def test_the_ln2_auto_close_latches_ln2_at_once(rig):
    assert_ok(rig.call("set_ln2_valve", {"vessel": "cryostat", "open": True, "reason": "fill"}))
    rig.fake.valves["cryostat"]["auto_close"] = 1
    rig.run(65, dt=5.0)                       # max_open_minutes = 1
    s = rig.svc.arms.suspension("ln2")
    assert s is not None and s["latched"] is True
    assert "auto_close" in rig.kinds()
    rig.run(400, dt=20.0)
    assert "ln2" not in rig.in_force()


def test_a_restore_window_of_zero_latches_every_suspension(tmp_path):
    rig = GrantRig(tmp_path, restore_window_s=0.0, alive_ago=None)
    # Window 0: a restart is also a latch, so first resume them all.
    assert rig.in_force() == []
    rig.svc.arms.resume(None, by="test")
    rig.step(1)
    assert rig.in_force() == list(GROUPS)
    rig.fake.uptime = 1
    rig.step(1)
    rig.fake.uptime = 2
    rig.run(30, dt=1.0)
    assert rig.in_force() == []


def test_a_long_downtime_starts_every_group_latched(tmp_path):
    rig = GrantRig(tmp_path, alive_ago=1000.0)
    assert rig.in_force() == []
    for g in GROUPS:
        s = rig.svc.arms.suspension(g)
        assert s["latched"] and "was not running for" in s["reasons"][0]
    assert "latch" in rig.kinds()


def test_no_record_of_the_last_run_starts_latched(tmp_path):
    rig = GrantRig(tmp_path, alive_ago=None)
    assert rig.in_force() == []
    assert "no record of when it last ran" in rig.svc.arms.suspension("ln2")["reasons"][0]


def test_a_short_restart_keeps_working_and_reloads_suspensions(tmp_path):
    rig = GrantRig(tmp_path)
    rig.svc.arms.disarm("pneumatic", "kept latched", auto=True, restorable=False)
    rig.step(1)
    rig.svc.shutdown()
    rig.clock.advance(20)                      # back 20 s later: inside the window
    svc = Service(rig.settings, LoopbackTransport(), clock=rig.clock, history=None,
                  grant_fetch=rig.daq, check_secret_mode=False)
    s = svc.arms.suspension("pneumatic")
    assert s is not None and s["latched"] and s["reasons"] == ["kept latched"]
    assert svc.arms.suspension("heaters") is None
    svc.grant.poll_once()
    assert svc.arms.is_armed("heaters") and not svc.arms.is_armed("pneumatic")


def test_the_control_page_stop_suspends_until_a_person_resumes(rig):
    rig.transport.inject(f"{rig.settings.cmd_prefix}/arm",
                         {"group": "all", "armed": False, "by": "control page"})
    assert rig.in_force() == []
    assert all(rig.svc.arms.suspension(g)["latched"] for g in GROUPS)
    assert "stopped by control page" in rig.svc.arms.why("heaters")
    rig.run(400, dt=20.0)
    assert rig.in_force() == []


def test_an_mqtt_arm_is_refused_in_grant_mode(rig):
    rig.daq.change(slow=dict(rig.daq.slow, turbo=False))
    rig.step(1)
    rig.transport.inject(f"{rig.settings.cmd_prefix}/arm",
                         {"group": "turbo", "armed": True, "by": "someone"})
    assert "turbo" not in rig.in_force()
    assert any("grant mode" in d for d in rig.details("arm"))


# ──────────────────────────────────────────────────────────────────────────
# Turbo pumps
# ──────────────────────────────────────────────────────────────────────────

def turbo(rig, mode="on", pump="ghs"):
    return rig.call("set_turbo_mode", {"pump": pump, "mode": mode, "reason": "pump down"})


def test_turbo_on_goes_out_and_is_confirmed(rig):
    out = assert_ok(turbo(rig, "on"))
    assert rig.cmds() == [("xsphere/commands/turbo/ghs/mode", {"mode": "on"})]
    assert out["confirmed"] is True and out["readback"]["ghs"]["mode"] == "on"
    assert out["warnings"] == []


@pytest.mark.parametrize("mode, rail", [("on", "may_start"), ("off", "may_stop"),
                                        ("local", "may_set_mode")])
def test_each_turbo_mode_needs_its_rail(rig, mode, rail):
    doc = rails_with_turbo()
    doc["turbo"]["pumps"]["ghs"][rail] = False
    ok, err, _ = rig.svc.rails.replace(doc, rig.svc.rails.revision, "t")
    assert ok, err
    rig.turbo["ghs"]["mode"] = "off" if mode != "off" else "on"
    rig.step(1)
    out = assert_refused(turbo(rig, mode), f"({rail} is false)")
    assert out["published"] == []


def test_turbo_rails_deny_by_default(tmp_path):
    rig = GrantRig(tmp_path, rails=False)
    ok, err, _ = rig.svc.rails.replace(full_rails(), rig.svc.rails.revision, "t")
    assert ok, err
    for mode, rail in (("on", "may_start"), ("off", "may_stop"), ("local", "may_set_mode")):
        rig.turbo["ghs"]["mode"] = "x"
        rig.step(1)
        assert_refused(turbo(rig, mode), rail)


def test_turbo_needs_the_human_lock(rig):
    rig.turbo_gate["enabled"] = 0
    rig.step(1)
    assert_refused(turbo(rig), "turbo control is disabled on the Control page",
                   "can never change")
    assert rig.cmds() == []


def test_turbo_refuses_an_unpinned_or_absent_pump(rig):
    rig.turbo["outer"]["pinned"] = False
    rig.turbo["ghs"]["connected"] = False
    rig.step(1)
    assert_refused(turbo(rig, pump="outer"), "not pinned")
    assert_refused(turbo(rig, pump="ghs"), "not connected")


def test_turbo_min_interval_between_commands(rig):
    assert_ok(turbo(rig, "on"))
    rig.step(10)
    assert_refused(turbo(rig, "off"), "commanded 10 s ago", "min_interval_s 30")
    rig.step(25)
    assert_ok(turbo(rig, "off"))


def test_turbo_already_in_that_mode_sends_nothing(rig):
    rig.turbo["ghs"]["mode"] = "on"
    rig.step(1)
    out = assert_ok(turbo(rig, "on"))
    assert out["published"] == [] and "already" in out["note"]


def test_a_turbo_that_does_not_hand_the_bus_control_is_reported(rig):
    rig.turbo_obeys = False
    out = assert_ok(turbo(rig, "on"))
    assert any("does not report the bus (USB) in control" in w for w in out["warnings"])


def test_the_ai_can_never_publish_a_lock_or_its_own_commands():
    for topic in ("xsphere/commands/turbo_control/enable",
                  "xsphere/commands/pneumatic_control/enable",
                  "xsphere/commands/ai_control/arm", "xsphere/commands/ai_control/rails",
                  "xsphere/test/commands/ai_control/rails"):
        assert not is_allowed_command(topic)
    assert is_allowed_command("xsphere/commands/turbo/ghs/mode")


def test_no_tool_touches_the_grant_the_boxes_the_secret_or_suspensions(rig):
    names = set(rig.svc.registry.names())
    assert "set_turbo_mode" in names
    for bad in ("instrument", "grant", "secret", "resume", "rails", "arm", "signin", "session"):
        assert not any(bad in n for n in names if n != "get_ai_control"), bad
    assert set(WRITE_TOOLS) == {n for n in names if rig.svc.registry.is_write(n)}
    c = create_app(rig.svc).test_client(use_cookies=False)
    r = c.post("/api/v1/actions/resume", json={}, base_url="http://xbox-pi:8089")
    assert r.status_code == 404


# ──────────────────────────────────────────────────────────────────────────
# The sign-in hand-off
# ──────────────────────────────────────────────────────────────────────────

def token(now, secret=SECRET, **over):
    claims = {"v": 1, "typ": "person", "sub": "acct-17", "name": "Test Person",
              "aud": "xsphere-slow-control", "iat": round(now, 3), "exp": round(now + 120, 3),
              "nonce": os.urandom(8).hex()}
    claims.update(over)
    raw = canonical(claims)
    mac = hmac.new(secret.encode(), raw, hashlib.sha256).digest()
    return b64url_encode(raw) + "." + b64url_encode(mac)


NOW = 1_800_000_000.0


def test_a_good_token():
    c = verify_handoff(token(NOW), SECRET.encode(), now=NOW + 5, nonces=NonceStore())
    assert c["name"] == "Test Person" and c["sub"] == "acct-17"


def test_an_expired_token():
    with pytest.raises(HandoffError) as e:
        verify_handoff(token(NOW), SECRET.encode(), now=NOW + 121, nonces=NonceStore())
    assert e.value.kind == "expired"


def test_a_replayed_token():
    nonces, tok = NonceStore(), token(NOW)
    verify_handoff(tok, SECRET.encode(), now=NOW, nonces=nonces)
    with pytest.raises(HandoffError) as e:
        verify_handoff(tok, SECRET.encode(), now=NOW + 1, nonces=nonces)
    assert e.value.kind == "replayed"


def test_a_token_for_another_audience():
    with pytest.raises(HandoffError) as e:
        verify_handoff(token(NOW, aud="xsphere-daq"), SECRET.encode(), now=NOW,
                       nonces=NonceStore())
    assert e.value.kind == "aud"


def test_a_token_with_a_bad_mac_and_its_nonce_is_not_used_up():
    nonces = NonceStore()
    tok = token(NOW, secret="e" * 64)
    with pytest.raises(HandoffError) as e:
        verify_handoff(tok, SECRET.encode(), now=NOW, nonces=nonces)
    assert e.value.kind == "bad_mac"
    claims, _mac = tok.split(".")
    forged = claims + "." + b64url_encode(b"\0" * 32)
    with pytest.raises(HandoffError):
        verify_handoff(forged, SECRET.encode(), now=NOW, nonces=nonces)


@pytest.mark.parametrize("tok", [None, "", "abc", "a.b.c", "a+b.c", "a.b=", "x" * 9000,
                                 "a.b"])
def test_malformed_tokens(tok):
    with pytest.raises(HandoffError) as e:
        verify_handoff(tok, SECRET.encode(), now=NOW, nonces=NonceStore())
    assert e.value.kind in ("malformed", "bad_mac")


@pytest.mark.parametrize("over, kind", [
    ({"iat": NOW + 600, "exp": NOW + 720}, "expired"),
    ({"exp": NOW + 3600}, "claims"), ({"typ": "service"}, "claims"), ({"v": 2}, "claims"),
    ({"name": ""}, "claims"), ({"nonce": 5}, "claims"), ({"sub": None}, "claims")])
def test_tokens_with_wrong_claims(over, kind):
    with pytest.raises(HandoffError) as e:
        verify_handoff(token(NOW, **over), SECRET.encode(), now=NOW, nonces=NonceStore())
    assert e.value.kind == kind


def test_padding_is_added_back_before_decoding():
    # Claims whose base64url length needs 1 and 2 padding characters.
    for name in ("A", "AB", "ABC"):
        verify_handoff(token(NOW, name=name), SECRET.encode(), now=NOW, nonces=NonceStore())


# ── over HTTP ─────────────────────────────────────────────────────────────

PI = "http://xbox-pi:8089"
CONTROL = "http://xbox-pi:8088"


def client(rig):
    return create_app(rig.svc).test_client(use_cookies=False)


def signed_in(rig, c):
    r = c.get(f"/human/signin?xsphere_token={token(rig.clock())}", base_url=PI)
    assert r.status_code == 303, r.data
    cookie = r.headers["Set-Cookie"]
    return cookie.split(";", 1)[0]


def test_signin_sets_a_session_cookie_and_returns_to_the_control_page(rig):
    c = client(rig)
    r = c.get(f"/human/signin?xsphere_token={token(rig.clock())}", base_url=PI)
    assert r.status_code == 303
    assert r.headers["Location"] == "http://xbox-pi:8088/control#ai"
    sc = r.headers["Set-Cookie"]
    assert sc.startswith(f"{SESSION_COOKIE}=")
    assert "HttpOnly" in sc and "SameSite=Lax" in sc and "Max-Age=43200" in sc
    assert "Test Person signed in" in " ".join(rig.details("signin"))


@pytest.mark.parametrize("make, needle", [
    (lambda now: token(now - 200), "expired"),
    (lambda now: token(now, aud="other"), "is for 'other'"),
    (lambda now: token(now, secret="e" * 64), "signature does not match")])
def test_signin_refuses_bad_tokens_and_audits_them(rig, make, needle):
    r = client(rig).get(f"/human/signin?xsphere_token={make(rig.clock())}", base_url=PI)
    assert r.status_code == 400 and "Set-Cookie" not in r.headers
    assert needle in r.get_data(as_text=True)
    assert any(needle in d for d in rig.details("auth_failed"))


def test_signin_refuses_a_replayed_token(rig):
    c, tok = client(rig), token(rig.clock())
    assert c.get(f"/human/signin?xsphere_token={tok}", base_url=PI).status_code == 303
    r = c.get(f"/human/signin?xsphere_token={tok}", base_url=PI)
    assert r.status_code == 400 and "already been used" in r.get_data(as_text=True)


def test_rails_save_needs_a_session_and_a_pi_origin(rig):
    c = client(rig)
    doc = rails_with_turbo()
    doc["turbo"]["pumps"]["outer"]["may_start"] = False
    body = {"rails": doc, "base_revision": rig.svc.rails.revision, "request_id": "r1"}
    good = {"Origin": CONTROL}
    r = c.post("/human/rails", json=body, headers=good, base_url=PI)
    assert r.status_code == 401
    cookie = signed_in(rig, c)
    r = c.post("/human/rails", json=body, headers={"Cookie": cookie}, base_url=PI)
    assert r.status_code == 403                     # no Origin: not from a page of the Pi
    r = c.post("/human/rails", json=body, base_url=PI,
               headers={"Cookie": cookie, "Origin": "http://evil.example"})
    assert r.status_code == 403
    r = c.post("/human/rails", data=json.dumps(body), base_url=PI,
               headers={"Cookie": cookie, "Origin": CONTROL, "Content-Type": "text/plain"})
    assert r.status_code == 415
    rev = rig.svc.rails.revision
    r = c.post("/human/rails", json=body, base_url=PI, headers={"Cookie": cookie, **good})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["ok"] is True and rig.svc.rails.revision == rev + 1
    assert r.headers["Access-Control-Allow-Origin"] == CONTROL
    assert r.headers["Access-Control-Allow-Credentials"] == "true"
    assert rig.svc.rails.updated_by == "Test Person"
    entry = [e for e in rig.svc.audit.recent(50) if e["kind"] == "rails"][0]
    assert entry["by"] == "Test Person" and entry["account"] == "acct-17"
    assert rig.svc.rails.turbo("outer")["may_start"] is False


def test_rails_over_mqtt_are_refused_in_grant_mode(rig):
    rev = rig.svc.rails.revision
    rig.transport.inject(f"{rig.settings.cmd_prefix}/rails",
                         {"rails": rails_with_turbo(), "base_revision": rev, "by": "x",
                          "request_id": "q"})
    assert rig.svc.rails.revision == rev
    res = rig.svc.last_rails_result
    assert res["ok"] is False and "signed in with a DAQ account" in res["error"]
    assert res["request_id"] == "q"


def test_resume_needs_a_session_and_clears_a_latch(rig):
    rig.svc.arms.disarm("heaters", "test latch", auto=True, restorable=False)
    c = client(rig)
    r = c.post("/human/resume", json={"groups": ["heaters"]}, base_url=PI,
               headers={"Origin": CONTROL})
    assert r.status_code == 401
    cookie = signed_in(rig, c)
    r = c.post("/human/resume", json={"groups": ["nope"]}, base_url=PI,
               headers={"Origin": CONTROL, "Cookie": cookie})
    assert r.status_code == 400
    r = c.post("/human/resume", json={"groups": ["heaters"]}, base_url=PI,
               headers={"Origin": CONTROL, "Cookie": cookie})
    assert r.status_code == 200 and r.get_json()["resumed"] == ["heaters"]
    assert "heaters" in rig.in_force()
    assert any("resumed by Test Person" in d for d in rig.details("resume"))


def test_session_preflight_and_signout(rig):
    c = client(rig)
    r = c.options("/human/rails", base_url=PI,
                  headers={"Origin": "http://192.168.8.116:8088",
                           "Access-Control-Request-Method": "POST"})
    assert r.status_code == 204
    assert r.headers["Access-Control-Allow-Origin"] == "http://192.168.8.116:8088"
    assert c.options("/human/rails", base_url=PI,
                     headers={"Origin": "http://evil.example"}).status_code == 403
    # Another port on the Pi (Node-RED, Grafana) is not the Control page.
    for other in ("http://xbox-pi:1880", "http://xbox-pi:3000", "http://xbox-pi"):
        assert c.options("/human/rails", base_url=PI, headers={"Origin": other}).status_code == 403
    cookie0 = signed_in(rig, c)
    r = c.post("/human/resume", json={}, base_url=PI,
               headers={"Cookie": cookie0, "Origin": "http://xbox-pi:1880"})
    assert r.status_code == 403
    cookie = signed_in(rig, c)
    r = c.get("/human/session", base_url=PI, headers={"Cookie": cookie, "Origin": CONTROL})
    s = r.get_json()
    assert s["signed_in"] is True and s["name"] == "Test Person"
    assert s["signin_url"] == ("http://192.168.8.198:8000/instrument/handoff?to="
                               "http%3A%2F%2Fxbox-pi%3A8089%2Fhuman%2Fsignin")
    assert s["signin_possible"] is True
    r = c.post("/human/signout", json={}, base_url=PI,
               headers={"Cookie": cookie, "Origin": CONTROL})
    assert r.status_code == 200 and r.get_json()["signed_out"] == "Test Person"
    r = c.get("/human/session", base_url=PI, headers={"Cookie": cookie})
    assert r.get_json()["signed_in"] is False


def test_a_session_ends_after_its_hours(rig):
    c = client(rig)
    cookie = signed_in(rig, c)
    rig.clock.advance(12 * 3600 + 1)
    r = c.get("/human/session", base_url=PI, headers={"Cookie": cookie})
    assert r.get_json()["signed_in"] is False


# ──────────────────────────────────────────────────────────────────────────
# The endpoints for the DAQ, and the status
# ──────────────────────────────────────────────────────────────────────────

CONTRACT_KEYS = {"available", "on", "grant_age_s", "seq", "by", "in_force", "why"}


@pytest.mark.parametrize("base", ["http://xbox-pi:8089", "http://192.168.8.116:8089"])
def test_the_instrument_endpoints_answer_the_daq(rig, base):
    c = client(rig)
    r = c.get("/api/v1/instrument/groups", base_url=base)
    assert r.status_code == 200
    groups = r.get_json()["groups"]
    assert [g["key"] for g in groups] == list(GROUPS)
    assert all(g["label"] and g["what"] for g in groups)
    assert r.get_json() == groups_document()
    r = c.get("/api/v1/instrument", base_url=base)
    v = r.get_json()
    assert r.status_code == 200 and CONTRACT_KEYS <= set(v)
    assert v["available"] is True and v["on"] is True and v["seq"] == rig.daq.seq
    assert v["by"] == "Test Person" and isinstance(v["grant_age_s"], float)
    assert v["in_force"] == {g: True for g in GROUPS}
    assert isinstance(v["why"], str)


def test_the_daq_page_itself_may_read_them_but_no_other_origin(rig):
    c = client(rig)
    r = c.get("/api/v1/instrument", base_url=PI,
              headers={"Origin": "http://192.168.8.198:8000"})
    assert r.status_code == 200
    assert r.headers["Access-Control-Allow-Origin"] == "http://192.168.8.198:8000"
    assert "Access-Control-Allow-Credentials" not in r.headers
    assert c.get("/api/v1/instrument", base_url=PI,
                 headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.get("/api/v1/overview", base_url=PI,
                 headers={"Origin": "http://192.168.8.198:8000"}).status_code == 403
    assert c.get("/api/v1/instrument", base_url="http://evil.example:8089").status_code == 421


def test_the_status_carries_the_instrument_object(rig):
    rig.daq.change(slow=dict(rig.daq.slow, pneumatic=False))
    rig.step(1)
    st = rig.svc.status_payload()
    inst = st["instrument"]
    assert CONTRACT_KEYS <= set(inst)
    assert inst["in_force"]["pneumatic"] is False and "Pneumatic gas valves" in inst["why"]
    assert st["armed_turbo"] == 1 and st["armed_pneumatic"] == 0 and st["instrument_on"] == 1
    assert st["mode"] == "grant"
    published = rig.transport.retained_payload(rig.settings.status_topic)
    assert published and "instrument" in published


def test_the_secret_never_appears_anywhere(rig):
    c = client(rig)
    blobs = [json.dumps(rig.svc.status_payload()),
             json.dumps(rig.svc.arms.instrument_view()),
             c.get("/api/v1/ai_control", base_url=PI).get_data(as_text=True),
             c.get("/api/v1/overview?format=json", base_url=PI).get_data(as_text=True),
             rig.settings.audit_path.read_text(encoding="utf-8"),
             repr(rig.settings)]
    for b in blobs:
        assert SECRET not in b
        assert str(rig.secret_path) not in b


# ──────────────────────────────────────────────────────────────────────────
# The AI's view
# ──────────────────────────────────────────────────────────────────────────

def test_get_ai_control_and_the_overview_report_the_instrument(rig):
    rig.daq.change(slow=dict(rig.daq.slow, turbo=False))
    rig.step(1)
    _e, out = rig.call("get_ai_control", {})
    assert out["instrument"]["on"] is True
    assert out["instrument"]["in_force"]["turbo"] is False
    assert out["instrument"]["grant_age_s"] is not None
    assert "instrument_note" in out
    _e, text = rig.call("get_overview", {})
    assert "Instrument ON (from the DAQ, turned on by Test Person" in text
    assert "turbo off (“Turbo pumps” is not ticked" in text
    _e, guide = rig.call("get_guide", {"topic": "turbo"})
    assert "set_turbo_mode" in guide


# ──────────────────────────────────────────────────────────────────────────
# Fallback, config, secret file, rails
# ──────────────────────────────────────────────────────────────────────────

def test_arms_mode_is_the_old_arm_buttons_and_shows_the_grant(tmp_path):
    rig = GrantRig(tmp_path, mode="arms", alive_ago=None)
    assert rig.in_force() == []                    # granted on the DAQ, but not armed here
    rig.transport.inject(f"{rig.settings.cmd_prefix}/arm",
                         {"group": "turbo", "armed": True, "by": "pytest"})
    assert rig.in_force() == ["turbo"]
    v = rig.svc.arms.instrument_view()
    assert v["mode"] == "arms" and v["on"] is True and "arms mode" in v["why"]
    rev = rig.svc.rails.revision
    rig.transport.inject(f"{rig.settings.cmd_prefix}/rails",
                         {"rails": rails_with_turbo(), "base_revision": rev, "by": "x"})
    assert rig.svc.rails.revision == rev + 1      # MQTT rails still work in arms mode
    rig.daq.change(on=False)
    rig.step(1)
    assert rig.in_force() == ["turbo"]             # the grant does not gate in arms mode


def test_settings_from_env():
    s = Settings.from_env({
        "XSPHERE_AICONTROL_INSTRUMENT_MODE": "arms",
        "XSPHERE_AICONTROL_DAQ_URL": "http://192.168.8.200:8000/",
        "XSPHERE_AICONTROL_INSTRUMENT_SECRET": "/etc/x/instrument.secret",
        "XSPHERE_AICONTROL_GRANT_POLL_S": "5", "XSPHERE_AICONTROL_GRANT_GRACE_S": "240",
        "XSPHERE_AICONTROL_RESTORE_WINDOW_S": "0", "XSPHERE_AICONTROL_SESSION_HOURS": "8"})
    assert s.instrument_mode == "arms" and s.daq_url == "http://192.168.8.200:8000"
    assert s.grant_url == "http://192.168.8.200:8000/instrument/api/grant"
    assert s.handoff_url == "http://192.168.8.200:8000/instrument/handoff"
    assert s.secret_path == Path("/etc/x/instrument.secret")
    assert (s.grant_poll_s, s.grant_grace_s, s.restore_window_s, s.session_hours) == \
        (5.0, 240.0, 0.0, 8.0)
    d = Settings.from_env({})
    assert d.instrument_mode == "grant" and d.grant_grace_s == 180.0
    assert d.restore_window_s == 300.0 and d.daq_url == "http://192.168.8.198:8000"
    assert d.secret_path.name == "instrument.secret" and "test-state" in str(d.secret_path)
    p = Settings(instance="production")
    assert p.secret_path == Path.home() / ".xsphere" / "instrument.secret"


@pytest.mark.parametrize("env", [
    {"XSPHERE_AICONTROL_INSTRUMENT_MODE": "open"},
    {"XSPHERE_AICONTROL_DAQ_URL": "ftp://daq"},
    {"XSPHERE_AICONTROL_DAQ_URL": "http://daq:8000/instrument"},
    {"XSPHERE_AICONTROL_DAQ_URL": "http://user:pw@daq:8000"},
    {"XSPHERE_AICONTROL_GRANT_POLL_S": "0.5"}, {"XSPHERE_AICONTROL_GRANT_GRACE_S": "nan"},
    {"XSPHERE_AICONTROL_RESTORE_WINDOW_S": "-1"}, {"XSPHERE_AICONTROL_SESSION_HOURS": "48"}])
def test_bad_settings_are_refused(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_the_secret_file(tmp_path):
    p = tmp_path / "instrument.secret"
    sf = SecretFile(p, check_mode=False)
    assert sf.get() == (None, "the shared secret file is not installed on the Pi")
    p.write_text("short\n", encoding="utf-8")
    assert "too short" in sf.get()[1]
    p.write_bytes(b"\xef\xbb\xbf" + SECRET.encode() + b"\r\n")      # BOM + CRLF (Windows copy)
    assert sf.get() == (SECRET.encode(), None)
    p.write_text("é" * 40, encoding="utf-8")
    assert "ASCII" in sf.get()[1]


def test_a_secret_file_others_can_read_is_refused(tmp_path):
    p = tmp_path / "instrument.secret"
    p.write_text(SECRET, encoding="utf-8")
    if os.name == "posix":
        os.chmod(p, 0o644)
    sf = SecretFile(p, check_mode=True)
    assert "can be read by other users" in sf.get()[1]
    if os.name == "posix":
        os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
        assert sf.get() == (SECRET.encode(), None)


def test_a_version_2_rails_file_loads_migrated(tmp_path):
    doc = copy.deepcopy(full_rails())
    doc.pop("turbo")
    doc.update(version=2, revision=7, zone_fingerprints={"top": "", "bottom": "",
                                                         "nozzle": ""},
               updated_utc="2026-11-26T17:13:11Z", updated_by="control page")
    path = tmp_path / "rails.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    store = RailsStore(path)
    store.load()
    assert store.error is None and store.revision == 7
    assert store.stored()["version"] == RAILS_VERSION == 3
    assert store.turbo("ghs") == default_rails()["turbo"]["pumps"]["ghs"]
    assert store.zone_limits("top") == (150.0, 200.0)
    ok, err, _ = store.replace(store.stored(), 7, "Test Person")
    assert ok, err
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3
