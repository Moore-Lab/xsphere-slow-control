"""
Offline tests for PLC state continuity (docs/plc-continuity.md): a restart of
the Pi, of the slow-control service or of the PLC leaves the cryostat doing
what it was doing.

    python -m pytest tests/test_plc_continuity.py -q      (from the repo root)

Built on the fake CLICK of test_pid_windup.py (PID loops, mode rung, fake
clock).  A PLC restart is `power_cycle(rig, keep=...)`: the memory classes not
kept read zero afterwards, as non-retentive memory does, and — if C is lost —
the loops come back in Manual with the mode rung seeing no change on its
command register (the worst case: only a fresh 0 → 1 brings Auto back).
"""

import json
import logging

import pytest

from test_pid_windup import C0, C_COIL_BASE, GAINS, ZONES, Rig, cmd_writes

from slowcontrol.drivers import plc as plc_mod              # noqa: E402
from slowcontrol.drivers import plc_continuity as cont      # noqa: E402

STATUS = "xsphere/status/plc_continuity"
ALERT = "xsphere/alerts/plc_memory_lost"
INTERLOCK = "xsphere/status/pv_interlock"


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def power_cycle(rig, keep=("ds", "df", "c"), modes_after="manual"):
    """The PLC restarts.  Memory classes not in `keep` read zero afterwards."""
    plc = rig.plc
    if "df" not in keep:
        for n in list(plc.df):
            plc.df[n] = 0.0
    if "ds" not in keep:
        for n in list(plc.ds):
            plc.ds[n] = 0
    if "c" not in keep:
        for a in list(plc.coils):
            plc.coils[a] = False
        for lp in plc.loops.values():
            lp.mode = modes_after
    for z, (_dfb, _dsb, _cb, cmd, _ch) in ZONES.items():
        plc.loops[z].last_cmd = plc.df.get(cmd, 0.0)    # the rung sees no change


def journal(rig):
    return json.loads(rig.state_path.read_text())


def sp_k(rig, zone):
    return rig.plc.get(zone, 0) + C0


def wrote_3k(rig, since=0):
    """Did anything write the interlock's SP = 3 K since write number `since`?"""
    sps = {ZONES[z][0] for z in ZONES}
    return any(n in sps and abs(v - (3.0 - C0)) < 1e-3 for n, v in rig.plc.writes[since:])


def coil(rig, n):
    return rig.plc.coils.get(C_COIL_BASE + n - 1, False)


def tripped(rig):
    return rig.mqtt.last[INTERLOCK]["tripped"]


# ---------------------------------------------------------------------------
# Service / Pi restarts
# ---------------------------------------------------------------------------

def test_the_journal_records_the_operators_settings(rig):
    rig.expressions()
    rig.cmd("top", "mode", {"mode": "auto"})
    rig.tick(3)
    j = journal(rig)
    assert j["version"] == 1 and j["markers_written"] is True
    assert j["pid"]["bottom"]["setpoint_expr"] == "165"
    assert j["pid"]["bottom"]["pv_expr"] == "rtd2"
    assert j["pid"]["top"]["mode_cmd"] == 1
    kp, ti, td, ts = GAINS["nozzle"]
    assert (j["pid"]["nozzle"]["kp"], j["pid"]["nozzle"]["ki"], j["pid"]["nozzle"]["kd"]) == (kp, ti, td)
    assert j["pid"]["nozzle"]["co_hi"] == 100.0
    assert j["pid"]["nozzle"]["sample_ms"] == round(ts * 1000)
    assert j["valve"]["cryostat"] == {"auto_open": 0, "auto_close": 0}


def test_a_restart_keeps_setpoints_and_pv_sources_and_never_writes_3k(rig):
    rig.expressions()
    rig.tick(3)
    n = len(rig.plc.writes)
    rig.start()
    rig.tick(10)
    assert not wrote_3k(rig, n)
    assert tripped(rig) is False
    for zone, (*_x, ch) in ZONES.items():
        s = rig.status(zone)
        assert (s["setpoint_expr"], s["pv_expr"]) == ("165", f"rtd{ch}")
        assert sp_k(rig, zone) == pytest.approx(165.0, abs=1e-3)


def test_a_labjack_late_within_the_grace_does_not_trip(rig):
    rig.expressions()
    rig.tick(3)
    n = len(rig.plc.writes)
    rig.start()
    rig.lj_alive = False                # e.g. the broker still starting
    rig.tick(20)
    assert tripped(rig) is False and not wrote_3k(rig, n)
    assert rig.mqtt.last[STATUS]["starting_s"] > 0
    pvs = {ZONES[z][0] + 11 for z in ZONES}
    assert [w for w in rig.plc.writes[n:] if w[0] in pvs] == []    # no blind PV writes
    rig.cmd("top", "setpoint", {"value_k": 160.0})                  # held until readings are in
    assert sp_k(rig, "top") == pytest.approx(165.0, abs=1e-3)
    rig.lj_alive = True
    rig.tick(3)
    assert tripped(rig) is False and not wrote_3k(rig, n)
    assert rig.mqtt.last[STATUS]["starting_s"] == 0.0
    assert sp_k(rig, "top") == pytest.approx(160.0, abs=1e-3)


def test_the_backup_replayed_restart_while_the_feed_is_gone_then_back(rig):
    """2026-12-06: the broker down for the backup, the LabJack feed with it,
    slowcontrol restarted meanwhile.  Past the grace the interlock trips (heat
    off on a blind PV, as it should); when the feed returns the setpoints on
    record come back by themselves — they used to stay at 3 K."""
    rig.expressions()
    rig.tick(3)
    rig.lj_alive = False
    rig.tick(15)
    assert tripped(rig) is True
    rig.start()
    n = len(rig.plc.writes)
    rig.tick(25)                        # inside the grace: no trip, and nothing written —
    assert tripped(rig) is False        # the old trip's 3 K stays where it is, heat stays off
    for zone in ZONES:
        assert sp_k(rig, zone) == pytest.approx(3.0, abs=1e-3)
    sps = {ZONES[z][0] for z in ZONES} | {ZONES[z][0] + 11 for z in ZONES}
    assert [w for w in rig.plc.writes[n:] if w[0] in sps] == []
    rig.tick(10)                        # the grace ends: tripped again
    assert tripped(rig) is True and sp_k(rig, "bottom") == pytest.approx(3.0, abs=1e-3)
    rig.lj_alive = True
    rig.tick(3)
    assert tripped(rig) is False
    for zone in ZONES:
        assert sp_k(rig, zone) == pytest.approx(165.0, abs=1e-3)


def test_a_reading_that_goes_stale_inside_the_grace_still_trips(rig):
    """The grace only excuses 'no reading yet', not a feed that stopped."""
    rig.start()
    rig.tick(2)
    rig.lj_alive = False
    rig.tick(12)
    assert tripped(rig) is True


def test_an_absurd_reading_inside_the_grace_trips_at_once(rig):
    rig.start()
    rig.rtd_k[2] = -100000.0
    rig.tick(2)
    assert tripped(rig) is True


def test_first_look_adopts_the_plcs_setpoints_but_not_the_interlocks_3k(rig):
    """A first start with no journal: SP 165 K on top and bottom becomes the
    setpoint on record (so a later trip gives it back); the nozzle's 3 K is the
    interlock's, nobody's intent, and stays unrecorded.  The markers go in."""
    rig.plc.df[ZONES["nozzle"][0]] = 3.0 - C0
    n = len(rig.plc.writes)
    rig.tick(1)
    assert rig.status("top")["setpoint_expr"] == "165.0"
    assert rig.status("bottom")["setpoint_expr"] == "165.0"
    assert rig.status("nozzle")["setpoint_expr"] == ""
    assert all(abs(v - (165.0 - C0)) < 1e-3 for m, v in rig.plc.writes[n:]
               if m in (ZONES["top"][0], ZONES["bottom"][0]))
    assert rig.plc.ds[cont.DS_MARKER] == cont.MARKER_DS
    assert rig.plc.df[cont.DF_MARKER] == cont.MARKER_DF
    assert coil(rig, cont.C_MARKER) is True
    assert rig.mqtt.last[STATUS]["memory"] == {"ds": "unset", "df": "unset", "c": "unset"}
    rig.tick(1)
    assert rig.mqtt.last[STATUS]["memory"] == {"ds": "intact", "df": "intact", "c": "intact"}


def test_a_setpoint_changed_at_the_plc_while_away_is_adopted(rig):
    rig.expressions()
    rig.tick(3)
    rig.driver.disconnect()                         # service stopped …
    rig.plc.df[ZONES["bottom"][0]] = 170.0 - C0     # … SP changed at the PLC meanwhile
    rig.start()
    rig.tick(3)
    assert rig.status("bottom")["setpoint_expr"] == "170.0"
    assert sp_k(rig, "bottom") == pytest.approx(170.0, abs=1e-3)
    assert rig.status("top")["setpoint_expr"] == "165"
    assert journal(rig)["pid"]["bottom"]["setpoint_expr"] == "170.0"


def test_a_live_setpoint_expression_carries_on_through_a_restart(rig):
    rig.expressions()
    rig.cmd("top", "setpoint_expr", {"expr": "rtd2 + 2"})
    rig.tick(3)
    rig.plc.df[ZONES["top"][0]] = 150.0 - C0
    rig.start()
    rig.tick(3)
    assert rig.status("top")["setpoint_expr"] == "rtd2 + 2"
    assert sp_k(rig, "top") == pytest.approx(rig.rtd_k[2] + 2.0, abs=1e-3)


def test_a_corrupt_journal_is_set_aside_and_the_plc_adopted(rig):
    rig.expressions()
    rig.tick(3)
    rig.state_path.write_text("{ not json")
    rig.start()
    rig.tick(3)
    st = rig.mqtt.last[STATUS]
    assert st["journal"]["loaded"].startswith("unreadable")
    assert rig.status("bottom")["setpoint_expr"] == "165.0"     # adopted from the PLC
    assert st["memory"] == {"ds": "intact", "df": "intact", "c": "intact"}
    assert journal(rig)["pid"]["bottom"]["setpoint_expr"] == "165.0"


def test_the_journal_is_written_only_when_something_changes(rig, monkeypatch):
    rig.expressions()
    rig.tick(3)
    saves = []
    real = cont.Journal.save
    monkeypatch.setattr(cont.Journal, "save", lambda self: saves.append(1) or real(self))
    rig.tick(30)
    assert saves == []
    rig.cmd("bottom", "setpoint", {"value_k": 166.0})
    rig.tick(2)
    assert len(saves) == 1
    assert journal(rig)["pid"]["bottom"]["setpoint_expr"] == "166.0"


def test_a_plc_that_is_not_up_yet_does_not_disable_the_driver(rig):
    """After a lab power cut the PLC (or the router) can come up after the Pi.
    connect() used to raise, and the driver stayed off for good."""
    up = [False]
    rig.plc.connect = lambda: up[0]
    rig.start()                                     # no exception
    rig.tick(3)
    assert rig.driver._client is None
    up[0] = True
    rig.tick(3)
    assert rig.driver._client is rig.plc
    assert rig.mqtt.last[STATUS]["memory"]["ds"] in ("intact", "unset")


# ---------------------------------------------------------------------------
# PLC restarts
# ---------------------------------------------------------------------------

def test_a_plc_restart_that_keeps_its_memory_changes_nothing(rig):
    rig.expressions()
    rig.tick(3)
    power_cycle(rig, keep=("ds", "df", "c"))
    rig.tick(10)
    st = rig.mqtt.last[STATUS]
    assert st["last_restore"] is None and ALERT not in rig.mqtt.last
    assert st["memory"] == {"ds": "intact", "df": "intact", "c": "intact"}
    assert all(rig.plc.mode(z) == "auto" for z in ZONES)


def test_a_plc_back_without_df_memory_gets_its_pid_settings_back(rig, caplog):
    rig.expressions()
    rig.tick(3)
    power_cycle(rig, keep=("ds", "c"))
    with caplog.at_level(logging.ERROR, logger="slowcontrol.drivers.plc"):
        rig.tick(8)
    for zone, (dfb, _dsb, _cb, cmd, ch) in ZONES.items():
        kp, ti, td, _ts = GAINS[zone]
        assert (rig.plc.df[dfb + 5], rig.plc.df[dfb + 6], rig.plc.df[dfb + 7]) == (kp, ti, td)
        assert rig.plc.df[dfb + 10] == 100.0                    # output ceiling
        assert rig.plc.df[cmd] == 1.0                           # mode command Auto
        assert sp_k(rig, zone) == pytest.approx(165.0, abs=1e-3)          # the expression
        assert rig.plc.df[dfb + 11] == pytest.approx(rig.rtd_k[ch] - C0, abs=0.05)
        assert rig.plc.mode(zone) == "auto"
    rec = rig.mqtt.last[STATUS]["last_restore"]
    assert rec["lost"] == ["df"] and any("bottom kp 41" in r for r in rec["restored"])
    assert rig.mqtt.last[ALERT]["rule"] == "plc_memory_lost"
    assert "without its DF (float) memory" in caplog.text
    j = journal(rig)
    assert j["pid"]["top"]["kp"] == GAINS["top"][0]             # never zeros on record
    assert j["last_restore"]["lost"] == ["df"]


def test_a_plc_back_without_ds_memory_gets_its_switches_and_gas_valves_back(rig):
    rig.expressions()
    rig.mqtt.publish("xsphere/commands/valve/cryostat/auto_close", {"enabled": True})
    rig.mqtt.publish("xsphere/commands/pneumatic_control/enable", {"enabled": True})
    rig.mqtt.publish("xsphere/commands/pneumatic/bottle/state", {"state": 0})   # close it
    rig.mqtt.publish("xsphere/commands/valve/cryostat/state", {"state": 1})     # a manual fill
    rig.tick(3)
    assert rig.plc.ds[1105] == 1 and rig.plc.ds[153] == 1 and rig.plc.ds[1006] == 1
    power_cycle(rig, keep=("df", "c"))
    rig.tick(3)
    assert rig.plc.ds[1105] == 1                    # cryostat auto-close on again
    assert rig.plc.ds[153] == 1                     # bottle valve closed again
    assert rig.plc.ds[1006] == 0                    # the fill is not resumed blind
    for zone, (_dfb, dsb, *_x) in ZONES.items():
        assert rig.plc.ds[dsb + 5] == round(GAINS[zone][3] * 1000)   # sample time
    assert rig.mqtt.last[STATUS]["last_restore"]["lost"] == ["ds"]


def test_gas_valves_are_left_alone_when_restore_pneumatic_is_off(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path, restore_pneumatic=False)
    rig.mqtt.publish("xsphere/commands/pneumatic_control/enable", {"enabled": True})
    rig.mqtt.publish("xsphere/commands/pneumatic/bottle/state", {"state": 0})
    rig.tick(3)
    power_cycle(rig, keep=("df", "c"))
    rig.tick(3)
    assert rig.plc.ds.get(153, 0) == 0


def test_a_restore_never_overwrites_a_value_the_plc_came_back_with(rig):
    """A program download with new initial values is the PLC's say, not a loss."""
    rig.expressions()
    rig.tick(3)
    power_cycle(rig, keep=("ds", "c"))
    rig.plc.df[ZONES["bottom"][0] + 5] = 50.0       # new initial Kp from the project
    rig.tick(4)
    assert rig.plc.df[ZONES["bottom"][0] + 5] == 50.0
    assert rig.plc.df[ZONES["top"][0] + 5] == GAINS["top"][0]
    assert journal(rig)["pid"]["bottom"]["kp"] == 50.0


def test_a_lost_setpoint_with_nothing_on_record_is_made_safe_not_left_at_0c(rig):
    """0 °C is 273 K: under a cold PV that would be a full-on heater."""
    rig.plc.df[ZONES["nozzle"][0]] = 3.0 - C0       # the interlock's SP: not recorded
    rig.tick(3)
    assert rig.status("nozzle")["setpoint_expr"] == ""
    power_cycle(rig, keep=("ds", "c"))
    rig.tick(2)
    assert sp_k(rig, "nozzle") == pytest.approx(3.0, abs=1e-3)


def test_loops_that_come_back_in_manual_are_put_back_in_auto(rig):
    rig.expressions()
    rig.tick(3)
    power_cycle(rig, keep=("ds", "df"), modes_after="manual")
    rig.tick(2)
    assert all(rig.plc.mode(z) == "manual" for z in ZONES)
    rig.tick(int(plc_mod.MODE_CHECK_DELAY_S) + 2)
    assert all(rig.plc.mode(z) == "auto" for z in ZONES)
    assert rig.mqtt.last[STATUS]["last_restore"]["lost"] == ["c"]


def test_an_operator_mode_command_after_the_restart_is_not_undone(rig):
    rig.expressions()
    rig.tick(3)
    power_cycle(rig, keep=("ds", "df"), modes_after="manual")
    rig.tick(1)
    rig.cmd("bottom", "mode", {"mode": "manual"})   # the operator wants it Manual
    rig.tick(int(plc_mod.MODE_CHECK_DELAY_S) + 3)
    assert rig.plc.mode("bottom") == "manual"
    assert rig.plc.mode("top") == "auto"


def test_a_lost_memory_is_noticed_while_the_service_keeps_running(rig):
    """No service restart in between: the next poll's marker check catches it."""
    rig.expressions()
    rig.tick(30)
    power_cycle(rig, keep=("c",))
    rig.tick(3)
    assert rig.mqtt.last[STATUS]["last_restore"]["lost"] == ["ds", "df"]
    assert rig.plc.df[ZONES["top"][0] + 5] == GAINS["top"][0]


# ---------------------------------------------------------------------------
# Heartbeat, the ladder's fallback settings and its counters
# ---------------------------------------------------------------------------

def test_the_heartbeat_moves_every_poll_and_the_fallback_settings_are_written(rig):
    seen = []
    for _ in range(4):
        rig.tick(1)
        seen.append(rig.plc.ds[cont.DS_HEARTBEAT])
    assert len(set(seen)) == 4 and all(1 <= h <= cont.HEARTBEAT_MAX for h in seen)
    assert rig.plc.ds.get(cont.DS_PI_LOSS_HEATER, 0) == 0          # heaters off
    assert rig.plc.ds.get(cont.DS_WATCHDOG_S, 0) == 60
    assert rig.plc.ds.get(cont.DS_BACKSTOP_MODE, 0) == 2           # always
    assert rig.plc.df[cont.DF_BACKSTOP_OPEN_C] == pytest.approx(135.0 - C0, abs=1e-3)
    assert rig.plc.df[cont.DF_BACKSTOP_CLOSE_C] == pytest.approx(110.0 - C0, abs=1e-3)
    assert rig.plc.df[cont.DF_BACKSTOP_MAX_S] == 600.0
    assert rig.plc.df[cont.DF_BACKSTOP_GAP_S] == 1200.0
    fb = rig.mqtt.last[STATUS]["fallback"]
    assert fb["pi_loss_heaters"] == "off" and fb["ln2_backstop"] == "always"


def test_the_heartbeat_picks_up_where_the_register_is_after_a_restart(rig):
    rig.tick(3)
    before = rig.plc.ds[cont.DS_HEARTBEAT]
    rig.start()
    rig.tick(1)
    assert rig.plc.ds[cont.DS_HEARTBEAT] == before % cont.HEARTBEAT_MAX + 1


def test_other_fallback_choices_reach_the_registers(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path, pi_loss_heaters="plc_rtd", ln2_backstop="pi_silent",
              pi_watchdog_s=120.0)
    rig.tick(2)
    assert rig.plc.ds.get(cont.DS_PI_LOSS_HEATER, 0) == 1
    assert rig.plc.ds.get(cont.DS_BACKSTOP_MODE, 0) == 1
    assert rig.plc.ds.get(cont.DS_WATCHDOG_S, 0) == 120


def test_an_unknown_fallback_word_falls_back_safely(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path, pi_loss_heaters="warm", ln2_backstop="sometimes")
    rig.tick(2)
    assert rig.plc.ds.get(cont.DS_PI_LOSS_HEATER, 0) == 0          # off
    assert rig.plc.ds.get(cont.DS_BACKSTOP_MODE, 0) == 2           # always


def test_the_ladders_counters_are_reported_once(rig, caplog):
    rig.tick(2)
    rig.plc.ds[cont.DS_LADDER_VERSION] = 1
    rig.plc.ds[cont.DS_WATCHDOG_TRIPS] = 1
    rig.plc.ds[cont.DS_BACKSTOP_FILLS] = 2
    rig.plc.coils[C_COIL_BASE + cont.C_PI_SILENT - 1] = False
    with caplog.at_level(logging.WARNING, logger="slowcontrol.drivers.plc"):
        rig.tick(2)
        rig.start()
        rig.tick(2)
    assert rig.mqtt.last[STATUS]["ladder"] == {"version": 1, "pi_silent": 0,
                                               "watchdog_trips": 1, "backstop_fills": 2}
    assert caplog.text.count("Pi-silent episode") == 1
    assert caplog.text.count("RTD4 backstop fill") == 1


def test_no_rescue_or_extra_mode_writes_in_plain_running(rig):
    rig.expressions()
    rig.tick(60)
    assert cmd_writes(rig) == []


# ---------------------------------------------------------------------------
# The pure parts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, magic, written, want", [
    (cont.MARKER_DS, cont.MARKER_DS, True, "intact"),
    (0, cont.MARKER_DS, True, "lost"),
    (0, cont.MARKER_DS, False, "unset"),
    (None, cont.MARKER_DS, True, "unknown"),
    (cont.MARKER_DF, cont.MARKER_DF, True, "intact"),
    (0.0, cont.MARKER_DF, True, "lost"),
    (float("nan"), cont.MARKER_DF, True, "lost"),
    (True, True, True, "intact"),
    (False, True, True, "lost"),
])
def test_marker_state(value, magic, written, want):
    assert cont.marker_state(value, magic, written) == want


@pytest.mark.parametrize("current, saved, want", [
    (0, 1, True), (0.0, 41.0, True), (0, 0, False), (5, 1, False), (0.0, None, False),
    (None, 1, False), (0, float("nan"), False), (0, True, False),
])
def test_fills(current, saved, want):
    assert cont.fills(current, saved) is want


@pytest.mark.parametrize("expr, want", [("165", 165.0), ("165.25", 165.25), (" 3.0 ", 3.0),
                                        ("rtd1 + 2", None), ("", None), ("nan", None)])
def test_constant_of(expr, want):
    assert cont.constant_of(expr) == want


def test_a_journal_of_another_version_is_not_used(tmp_path):
    p = tmp_path / "j.json"
    p.write_text(json.dumps({"version": 99, "pid": {"top": {"setpoint_expr": "1"}}}))
    j = cont.Journal(str(p))
    j.load()
    assert j.loaded.startswith("unreadable") and j.data["pid"] == {}
