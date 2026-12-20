"""
The tool registry: what the AI sees (name, title, description, input schema,
annotations) and which function answers each call.

The same registry serves MCP (``mcp.handle`` calls :meth:`ToolRegistry.mcp_tools`,
:meth:`~ToolRegistry.has` and :meth:`~ToolRegistry.call`) and the REST API, so
a REST write is held to exactly the same checks as an MCP write.

Descriptions are written for the model: the first sentence says what the tool
does; then the group, the rails it is held to, the preconditions, units
and the software-zone naming.  Input schemas have no root ``anyOf`` / ``oneOf``
(Claude Code flattens them; "at least one of" is ``minProperties``), every
object is ``additionalProperties: false`` and every write requires a
``reason``.  No ``outputSchema``: results are JSON text, and a refusal is a
result with ``isError`` true.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from .actions import WRITE_SCHEMAS
from .reads import QUERY_HISTORY_FALLBACK_SCHEMA, READ_SCHEMAS

log = logging.getLogger(__name__)

_BIG_RESULT = {"anthropic/maxResultSizeChars": 150000}

INSTRUCTIONS = """\
xsphere AI control: the only way you act on the xsphere xenon cryostat (Yale, \
Moore lab). These tools read its slow control and, within limits set by people, \
change heater setpoints and supplies, LN2 fill valves, pneumatic gas valves and \
the turbo pumps.

Always start with get_overview, and read again before each write: it says what \
each zone physically is, what you may do right now, and what is wrong (warnings). \
get_guide explains heaters, LN2, pneumatic valves, history and the safety rules.

Reads are free. A write only goes through while its group (heaters, ln2, \
pneumatic or turbo) is IN FORCE: the instrument is ON on the DAQ and a person has \
ticked that group's box on the DAQ's Instrument page \
(http://192.168.8.198:8000/instrument/), and the group is not suspended. It must \
also stay inside the RAILS (limits) people set on the Control page, \
http://xbox-pi:8088/control. get_ai_control and get_overview show both; you can \
never change the grant, the boxes, a suspension or the rails, and no tool here \
does. Writes are also refused while the Sequencer runs or a tracker is enabled, \
when slowcontrol's data is stale, and while another write is in progress.

Give every write a short, honest "reason": it goes in the audit log Lucas reads. \
A refusal is final: do not retry with variations and do not look for another \
route (other tools, other sessions, web pages, MQTT, files). Tell Lucas what was \
refused, quote the reason, and say what a person would have to change (a box to \
tick on the DAQ, the instrument to turn on, a suspension to resume, a rail). "confirmed": \
false means the status never showed the change: read get_overview and report \
before doing anything else. When in doubt, read and ask; do not write.

Zones top / bottom / nozzle are SOFTWARE names; get_overview states the physical \
heater, sensors and supply channel of each. Use its wording, never infer \
positions from the names.

Heater basics: a PV-interlock trip forces SP 3 K and output 0 on all three zones \
(setpoints return when it clears); a setpoint only heats with a live PV source \
(set_pv_source), so raising one is refused without it. Temperatures are in K, \
the supply in V and A.

History (query_history) and the audit are in UTC; Lucas works in US Eastern time \
(America/New_York) — name the time zone whenever you give a time.
"""

_ZONE_NOTE = ("Zones are software names (top / bottom / nozzle); get_overview says which "
              "physical heater each one is.")

TOOL_TEXT: Dict[str, Tuple[str, str]] = {
    # ── reads ──
    "get_overview": (
        "Overview",
        "One-page plain-text status of the whole experiment — start every task here. "
        "Read-only, no group needed. Shows: local (US Eastern) and UTC time; slowcontrol uptime "
        "and snapshot age; Instrument ON/OFF from the DAQ and, per group, whether it is in force "
        "and what the AI may do right now (grant × suspensions × rails × the PLC's gates); the PV interlock band and trip state; per zone its physical position "
        "and sensors, PID mode, setpoint and expression, PV and its source with a plausibility "
        "flag, output, clamp and cube temperatures and the AI rails; measured ΔT; gradient "
        "controller, Sequencer and trackers; the NGE103 supply channels; LN2 levels, valves, "
        "auto flags and AI open timers; the pneumatic gate and valves; pressures, vacuum, turbos "
        "and the turbo-control lock; a computed WARNINGS list; the last AI actions. format \"json\" returns the "
        "same data as JSON."),
    "list_states": (
        "List states",
        "Compact rows of the slowcontrol registry states: id | label | value unit | freshness | "
        "ai: the tool that writes it (or -). Read-only. Filter by group (pid, temperature, level, "
        "valve, pneumatic, heater_supply, pressure, vacuum, turbo, service, interlock, derived, "
        "…) and/or a text query on id and label. Use the ids with get_states and query_history."),
    "get_states": (
        "Get states",
        "Full snapshot entries (value, unit, freshness, age, source topic, averages) for up to 40 "
        "state ids, plus the raw driver status payload behind any PID, LN2 valve, NGE or "
        "pneumatic state (e.g. setpoint_expr, pv_expr_value_k, voltage_request_v, desired). "
        "Read-only. " + _ZONE_NOTE),
    "get_ai_control": (
        "AI control state",
        "The AI-control service's own state. Read-only. Shows: instrument — the DAQ's signed "
        "grant: ON/OFF, who turned it on, the grant's age, in_force per group and why any "
        "group is not (a box not ticked, instrument off, no fresh grant, suspended and how it "
        "comes back); per group its state (arms); the rails in full as saved (rails) and as "
        "checked (rails_in_force, where a zone saved under a different zone mapping counts as "
        "unset); any rails error; what the AI may do now; running heater ramps; LN2 valves the "
        "AI opened and when the service will close them; counters; the last 20 audit entries. "
        "Only people can change the grant (on the DAQ), suspensions and rails (on the Control "
        "page)."),
    "query_history": (
        "Query history", ""),        # description comes from aicontrol.history
    "get_guide": (
        "Guide",
        "Markdown guide to operating xsphere through these tools: topic safety (the DAQ's "
        "grant, rails, refusals, suspensions), heaters (zones, PID setpoints and expressions, PV "
        "source, PV interlock, ramps, gradient, NGE supply), ln2 (ladder auto-open/close, "
        "timers, level feeds), pneumatic (valve sense, the PLC gate), turbo (modes, the turbo "
        "lock), history (what InfluxDB stores), or all. Read-only."),
    # ── writes ──
    "set_heater_setpoints": (
        "Set heater setpoints",
        "Set the PID setpoint (K) of one or more zones; every zone is checked before any is sent, "
        "and each is sent as xsphere/commands/pid/<zone>/setpoint. Group: heaters. Rails: "
        "the zone's setpoint_min_k and setpoint_max_k must both be set and the value inside "
        "them; max_step_k limits one change and max_rate_k_per_min the average rate (allowance "
        "= rate × minutes since that zone's last AI change, at most 10 min worth), both measured "
        "from the current setpoint — or, while that is outside the rails (e.g. 3 K after a "
        "slowcontrol restart), from the zone's measured PV when it has a live source; from a "
        "point outside the rails the value may land at most max_step_k inside the nearest rail "
        "edge. The result's readback names the anchor_k used. Preconditions: PV interlock not "
        "tripped and the value ≥ 5 K inside its band; live PID status; an INCREASE needs a live "
        "PV source (pv_expr set and evaluating, PV agreeing within 5 K — else set_pv_source "
        "first); a zone whose setpoint is a non-numeric expression is refused unless "
        "replace_expression is true. Confirmed when the PID status shows the new value on two "
        "consecutive messages. Cancels a running ramp for that zone. A zone in manual mode gets "
        "the setpoint but a warning that it has no effect. " + _ZONE_NOTE),
    "set_heater_gradient": (
        "Set heater gradient",
        "Set all three zone setpoints from a base and two differences: top = base_k, bottom = "
        "base_k + dv_k, nozzle = base_k + dl_k, in K. dv and dl use SOFTWARE zone names (dv = "
        "bottom − top, dl = nozzle − top); get_overview says which physical heater each zone is, "
        "so check there whether software 'bottom − top' is physically bottom − top or the "
        "reverse. Exactly the same checks and confirmation as set_heater_setpoints for all "
        "three zones (group heaters, setpoint rails, step / rate, interlock band, live PV "
        "for increases). The slowcontrol gradient controller only adopts the resulting PID "
        "setpoints; its own gradient commands are not available to the AI."),
    "start_heater_ramp": (
        "Start heater ramp",
        "Move one or more zone setpoints to targets (K) at a rate (K/min); the service steps each "
        "setpoint every 10 s through the same checks as set_heater_setpoints. Group: heaters. "
        "Checked now: targets inside the zone rails and ≥ 5 K inside the PV interlock band, the "
        "rate ≤ each zone's max_rate_k_per_min, the current setpoint numeric and inside the rails, "
        "a live PV source for zones going up. The ramp stops on any refusal at a step, the "
        "heaters leaving in force (a short gap in the DAQ's grant only pauses it), an interlock "
        "trip, a change of the setpoint by anyone else, a direct AI setpoint "
        "for the zone, reaching the target, or stop_heater_ramp. Returns at once; follow it with "
        "get_ai_control or get_overview. Ramps are not kept across a service restart. "
        + _ZONE_NOTE),
    "stop_heater_ramp": (
        "Stop heater ramp",
        "Stop running heater ramps (all, or the listed zones); the setpoint stays where the ramp "
        "left it. No group needed — stopping is always allowed — but it is audited with your "
        "reason."),
    "set_heater_auto": (
        "Return zone to auto",
        "Switch a zone's PID from manual back to auto (xsphere/commands/pid/<zone>/mode). "
        "Group: heaters. Only acts when the zone reads manual (already auto: nothing sent). "
        "Requires: the zone's setpoint rails set; its setpoint expression a plain number inside "
        "the rails and ≥ 5 K inside the PV interlock band (else 'set a setpoint first'); a live "
        "PV source; the interlock not tripped. Confirmed when mode reads auto on two consecutive "
        "messages. The AI cannot put a zone into manual or set its output. " + _ZONE_NOTE),
    "set_pv_source": (
        "Set PV source",
        "Choose which sensor a zone's PID regulates on (its process value): cube = the zone's "
        "LabJack cube RTD, clamp = its PLC clamp RTD (the nozzle has only cube). Sent as "
        "xsphere/commands/pid/<zone>/pv_expr with the sensor's rtd alias. Group: heaters. "
        "Rails: the source must be in the zone's pv_sources. Requires the sensor's reading "
        "fresh, the interlock not tripped, and — if the zone already has a PV source — the new "
        "reading within 10 K of the current PV. Confirmed when the status shows the new pv_expr "
        "evaluating on two consecutive messages; if not confirmed within 5 s the previous PV "
        "source is put back and the call fails. Without a live PV source a setpoint does not "
        "regulate (500 K = interlock surrogate). " + _ZONE_NOTE),
    "set_heater_supply": (
        "Set heater supply",
        "Set an NGE103 heater-supply channel's voltage (V, sent rounded to 0.01), current limit "
        "(A, rounded to 0.001) and/or output on/off; give at least one. Group: heaters. "
        "Steps run voltage → current → output, each waiting for the supply's status to confirm "
        "it (5 s) before the next; a later step is not sent if an earlier one fails. Rails per "
        "channel: voltage_min_v/voltage_max_v and current_min_a/current_max_a (both of a pair "
        "needed to change that value), may_switch_on, may_switch_off (also needed for 0 V or "
        "0 A); switching on also needs the channel's held targets inside the rails. Switching "
        "on, or raising V or I while on, needs the PID zone it feeds in auto at a numeric "
        "setpoint inside its rails and band, with a live PV source. Requires the supply "
        "connected, live channel status, the PV interlock not tripped; at most 6 supply "
        "commands a minute. The "
        "supply caps the current limit at 33.6 W / V, so current_limit_a may read below the "
        "request — normal. Switching off lets LN2 cool the cell. get_overview shows which heater "
        "each channel feeds."),
    "set_ln2_valve": (
        "Open or close LN2 valve",
        "Open or close an LN2 fill valve: cryostat (XV3), primary_xe (XV2), ballast (XV1). "
        "Group: ln2. Rails: may_operate; opening also needs max_open_minutes — the service "
        "closes a valve the AI opened after that long (and suspends ln2 until a person resumes "
        "it). Opening requires: "
        "auto-close on (the PLC's fill timeout only runs with it), a fresh level reading "
        "(cryostat: the USB level probe; ballast / primary_xe: the level and the GHS ESP32 "
        "heartbeat), the valve closed. Closing first switches auto-open off when it is on "
        "(the ladder would reopen a low vessel). At most one command per valve every 10 s. "
        "Confirmed when the valve state reads open / closed on two consecutive messages; if the "
        "ladder closes it straight after an open, the result says so."),
    "set_ln2_auto": (
        "Set LN2 auto flags",
        "Switch a fill valve's PLC auto-open and/or auto-close flags (give at least one). "
        "Group: ln2. Rails: may_operate; auto_open true needs may_set_auto_open, auto_close "
        "false needs may_disarm_auto_close. auto_open true needs auto-close armed (already, or "
        "in this call) and a fresh level reading; auto_close false only while the valve is "
        "closed and auto-open is off (already, or in this call). Sent in the safe order — "
        "auto-close on, auto-open off, auto-open on, auto-close "
        "off — each confirmed on two consecutive messages before the next. The XV3 (cryostat) "
        "ladder can clear auto-open by itself after a timed-out fill."),
    "set_pneumatic_valve": (
        "Open or close gas valve",
        "Open or close a pneumatic gas valve: ballast, pump or bottle (valve terms; ballast and "
        "bottle are normally open, pump normally closed). Group: pneumatic — and the PLC's "
        "own pneumatic valve gate on the Control page must be enabled too. Rails: may_open / "
        "may_close per valve; opening is refused while a forbid_open_together partner is open "
        "(or its state is unknown, or an AI open of it was not confirmed in the last 2 min); "
        "min_interval_s between commands to one valve. Confirmed when "
        "the valve state reads as asked on two consecutive messages; a refusal by the PLC's gate "
        "is detected and reported. Ballast + bottle open is the xenon's walk-away-safe buffer — "
        "do not close them unless Lucas asked for exactly that."),
    "set_turbo_mode": (
        "Set turbo pump mode",
        "Start, stop or hand back a turbo pump: pump ghs (gas handling system + science "
        "chamber) or outer (outer vacuum); mode on = start it and hold it running, off = stop "
        "it and hold it stopped, local = hand it back to its stand (nothing is plugged into "
        "its X1 start input, so it then stops about 10 s later). Sent as "
        "xsphere/commands/turbo/<pump>/mode. Group: turbo — and \"turbo control\" must be "
        "enabled on the Control page too (a person's lock the AI can never change). Rails per "
        "pump: may_start (on), may_stop (off), may_set_mode (local), min_interval_s between "
        "commands to one pump. Requires a live status with the pump connected and pinned to its "
        "serial; already in that mode: nothing sent. Confirmed when the driver's status shows "
        "the mode on two consecutive messages; for on / off a warning if the pump does not "
        "report the bus (USB) in control (its TURBOLAB lead plugged in). It checks neither the "
        "backing pump nor a pressure: only start a pump when a person asked for it."),
    "add_note": (
        "Add logbook note",
        "Write a note into the AI logbook (the audit log shown on the Control page card). No "
        "group needed, no hardware effect; at most 6 notes a minute, so put one task's account "
        "into one note. Use it to tell Lucas what you were asked to do, what you did and where "
        "you stopped."),
}

_READ_ANN = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
             "openWorldHint": False}


def _write_ann(destructive: bool = True, idempotent: bool = True) -> dict:
    return {"readOnlyHint": False, "destructiveHint": destructive,
            "idempotentHint": idempotent, "openWorldHint": False}


ANNOTATIONS: Dict[str, dict] = {
    "get_overview": _READ_ANN, "list_states": _READ_ANN, "get_states": _READ_ANN,
    "get_ai_control": _READ_ANN, "query_history": _READ_ANN, "get_guide": _READ_ANN,
    "set_heater_setpoints": _write_ann(), "set_heater_gradient": _write_ann(),
    "start_heater_ramp": _write_ann(idempotent=False),
    "stop_heater_ramp": _write_ann(destructive=False),
    "set_heater_auto": _write_ann(), "set_pv_source": _write_ann(),
    "set_heater_supply": _write_ann(), "set_ln2_valve": _write_ann(),
    "set_ln2_auto": _write_ann(), "set_pneumatic_valve": _write_ann(),
    "set_turbo_mode": _write_ann(),
    "add_note": _write_ann(destructive=False, idempotent=False),
}

READ_TOOLS = ("get_overview", "list_states", "get_states", "get_ai_control", "query_history",
              "get_guide")
WRITE_TOOLS = tuple(WRITE_SCHEMAS)
_BIG = ("get_overview", "get_states", "query_history")


def _history_schema_and_text() -> Tuple[dict, str]:
    try:
        from .history import QUERY_HISTORY_DESCRIPTION, QUERY_HISTORY_SCHEMA
        return copy.deepcopy(QUERY_HISTORY_SCHEMA), QUERY_HISTORY_DESCRIPTION
    except Exception:                               # noqa: BLE001 — degrade, never crash
        log.warning("aicontrol.history not importable; query_history will report unavailable")
        return (copy.deepcopy(QUERY_HISTORY_FALLBACK_SCHEMA),
                "Fetch recorded InfluxDB history of up to 8 states (UTC). Read-only. "
                "Unavailable on this service: the history module did not load.")


class ToolRegistry:
    """name → (definition, handler).  Handlers return ``(is_error, result)``."""

    def __init__(self, actions, reads):
        self._handlers: Dict[str, Callable[[dict], Tuple[bool, Any]]] = {}
        self._defs: Dict[str, dict] = {}
        hist_schema, hist_text = _history_schema_and_text()
        handlers = dict(reads.handlers())
        handlers.update(actions.handlers())
        for name in READ_TOOLS + WRITE_TOOLS:
            title, text = TOOL_TEXT[name]
            if name == "query_history":
                schema, text = hist_schema, hist_text
            elif name in WRITE_SCHEMAS:
                schema = copy.deepcopy(WRITE_SCHEMAS[name])
            else:
                schema = copy.deepcopy(READ_SCHEMAS[name])
            d = {"name": name, "title": title, "description": text, "inputSchema": schema,
                 "annotations": dict(ANNOTATIONS[name])}
            if name in _BIG:
                d["_meta"] = dict(_BIG_RESULT)
            self._defs[name] = d
            self._handlers[name] = handlers[name]

    # what mcp.handle needs ---------------------------------------------------

    def mcp_tools(self) -> List[dict]:
        return [copy.deepcopy(d) for d in self._defs.values()]

    def has(self, name: str) -> bool:
        return isinstance(name, str) and name in self._defs

    def call(self, name: str, args: dict) -> Tuple[bool, object]:
        """Run a tool; never raises.  Unknown tool → (True, error object)."""
        handler = self._handlers.get(name) if isinstance(name, str) else None
        if handler is None:
            return True, {"ok": False, "tool": name, "error": f"unknown tool: {name}"}
        try:
            return handler({} if args is None else args)
        except Exception as e:                       # noqa: BLE001
            log.exception("Tool %s raised", name)
            return True, {"ok": False, "tool": name, "error": f"internal error: {e}",
                          "internal": True}

    # for app.py ------------------------------------------------------------

    def definition(self, name: str) -> Optional[dict]:
        d = self._defs.get(name)
        return copy.deepcopy(d) if d else None

    def is_write(self, name: str) -> bool:
        return name in WRITE_SCHEMAS

    def names(self) -> List[str]:
        return list(self._defs)
