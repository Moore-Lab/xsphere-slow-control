"""
Who may write what: arms or the DAQ's grant, automatic suspensions, the
supervisor, LN2 open timers and heater ramps.

**Two modes** (``XSPHERE_AICONTROL_INSTRUMENT_MODE``):

* ``grant`` (the default since 2026-12-20): a group is granted while the DAQ's
  signed grant (aicontrol/instrument.py) was trusted within its ``valid_s``,
  says ``on`` and has the group's box ticked.  There are no arm buttons; the
  Control page's arm command is refused, and its disarm becomes a suspension a
  person must undo.  No trusted grant for less than ``grant_grace_s`` refuses
  writes and *pauses* heater ramps; past it, or when a trusted grant says off
  or unticked, AI control is torn down (ramps stop).
* ``arms`` (the fallback): four groups armed by a human on the Control page
  (MQTT ``<cmd_prefix>/arm``), each arm lasting ``general.arm_hours``.  Every
  group starts disarmed at every service start and no arm is ever written to
  disk, like the PLC's pneumatic and turbo gates.

The groups are heaters, ln2, pneumatic and turbo.  :meth:`ArmState.is_armed`
("in force") is a plain read with no lock, so the action pipeline can re-check
it immediately before every single publish and a change arriving on another
thread is never queued behind a write waiting for its confirmation.

**Suspensions** (both modes; Lucas, 2026-12-19: "restore after short
outages").  Every automatic disarm *suspends* the groups that were granted or
armed: writes are refused and running ramps stop, as a disarm always did.  A
suspension undoes itself once everything the group depends on has been healthy
for :data:`RESTORE_SETTLE_S` — if that began within ``restore_window_s`` of
the suspension.  Past the window it *latches*: a person must act — **resume**
on the Control page (signed in with a DAQ account), untick and re-tick the box
on the DAQ (or turn the instrument off and on), or in arms mode re-arm.  Some
causes latch at once: the LN2 auto-close firing, and a person's "stop AI
control" on the Control page.  In grant mode a service that was down longer
than the window (``alive_ts`` in ``continuity.json``) starts with every group
latched.  Suspensions are persisted in ``continuity.json`` so a crash loop
cannot clear one.

**Supervisor.**  Suspends by itself — it never grants — whenever the
conditions a group was granted under no longer hold:

* all groups: this service reconnects to the broker (a command sent while we
  were away would otherwise be lost: there is no persistent session);
  slowcontrol restarts (heartbeat ``uptime_s`` went down, or
  ``service_alive`` came back) — a restart clears the PID expressions and the
  PV interlock drops every setpoint to 3 K; the snapshot is older than 30 s;
* heaters: the PV interlock trips (``tripped`` false → true on a live
  message), or ``xsphere/status/interlocks`` turns not-ok (for the GHS
  ESP32's two level rules only after the level-stale grace, below) — that
  includes ``pid_saturated/<zone>``;
* ln2: the LN2 auto-close fired (latched at once);
* arms mode only: an arm expires (a plain disarm, as before).

Each automatic suspension is audited (kind ``auto_disarm``), counted and shown
as the group's ``last_disarm``; restores (``restore``) and latches (``latch``)
are audited too.

**Level-stale grace.**  The GHS Wi-Fi ESP32 drops off for tens of seconds to
minutes several times a day, and interlocks.py raises ``level_stale/ballast``
and ``level_stale/primary_xe`` after 60 s without its levels.  Those rules
guard the ballast and primary Xe fills, not the heaters.  With
``level_stale_grace_s`` > 0 (``XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S``,
default ``config.DEFAULT_LEVEL_STALE_GRACE_S``; 0 disarms at once as before),
a not-ok made only of those rules (:data:`GRACE_RULES`) *holds* the heaters
instead: the group stays, every AI heater write is refused (and a running ramp
stops), and the heaters are suspended only if the rules are still active when
the grace runs out.  Interlocks ok again ends the hold; any other rule
suspends at once, as it always has.  The hold is audited (kind
``heater_hold``) while the heaters are in force.

**LN2 open timers.**  When the AI opens a fill valve, the open time and a
deadline ``max_open_minutes`` later are persisted in ``runtime.json`` (before
the open is published).  At the deadline, if a live status shows the valve
still open (state or desired 1), the supervisor turns ``auto_open`` off and
closes the valve — the service's own safety action, done even while ln2 is
not in force — audits it and suspends ln2 (latched).  It never acts on an
unknown state (no live status: it waits, and audits once if that lasts a
minute).  A "closed" status clears the timer only once the AI's open has been
seen, or at the deadline: the open may still be queued in slowcontrol.  The
PLC ladder's fill timer only runs with auto-close armed and the Python
autovalve is disabled, so this is the backstop for a valve the AI opened.
Timers are reloaded at start, so a restarted service still closes.  Deadlines,
arm expiry and suspensions run on the monotonic clock, so a step of the system
clock cannot stretch them.

**Heater ramps.**  :class:`Ramps` holds in-memory ramp entries and runs a
thread that every 10 s asks the action layer (``Actions.ramp_step``) to move
each zone one step.  The step goes through the same validated setpoint path as
``set_heater_setpoints``; any refusal stops the ramp, and so do the heaters
leaving "in force" (other than a short grant gap, which pauses it), an
external change of the setpoint, reaching the target, a ``stop_heater_ramp``
call or a direct AI setpoint for that zone.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .zones import VESSELS

log = logging.getLogger(__name__)

GROUPS = ("heaters", "ln2", "pneumatic", "turbo")
#: Sentence subjects for refusals ("Heaters are not armed …").
GROUP_NAMES = {"heaters": "Heaters", "ln2": "LN2 valves", "pneumatic": "Pneumatic valves",
               "turbo": "Turbo pumps"}
#: The labels of the boxes on the DAQ's Instrument page.
GROUP_LABELS = {"heaters": "Heaters", "ln2": "LN2 valves", "pneumatic": "Pneumatic gas valves",
                "turbo": "Turbo pumps"}
CONTROL_PAGE = "http://xbox-pi:8088/control"
DEFAULT_INSTRUMENT_PAGE = "http://192.168.8.198:8000/instrument/"
MODES = ("grant", "arms")

HEARTBEAT_TOPIC = "xsphere/status/service/heartbeat"
PV_INTERLOCK_TOPIC = "xsphere/status/pv_interlock"
INTERLOCKS_TOPIC = "xsphere/status/interlocks"
#: The interlock rules a level-stale grace may hold rather than disarm on: the
#: two LN2 levels only the GHS ESP32 publishes.  The AI's LN2 opens of those
#: vessels already refuse a stale level or ESP32 heartbeat on their own
#: (Actions._require_level_fresh).  level_stale/cryostat comes from the PLC
#: driver and is not in here.
GRACE_RULES = frozenset({"level_stale/ballast", "level_stale/primary_xe"})

#: Snapshot older than this suspends everything.
SNAPSHOT_DISARM_AGE_S = 30.0
#: No snapshot at all suspends only after the service has been up this long
#: (the retained one normally arrives within a second of connecting).
STARTUP_SNAPSHOT_GRACE_S = 30.0
#: A valve status is "live" when delivered (not as a retained replay) this recently.
LIVE_STATUS_S = 3.0
#: Re-send the auto-close while a valve stays open past its deadline.
AUTO_CLOSE_RETRY_S = 10.0
#: A timer past its deadline with no live valve status for this long gets
#: one audit entry (the service never acts on an unknown valve state).
UNKNOWN_STATUS_NOTE_S = 60.0
#: AI-provided text is cut to this many characters in the service log (the
#: audit keeps all of it).
LOG_TEXT_MAX = 200
#: A suspension undoes itself only after everything has been healthy this long.
RESTORE_SETTLE_S = 10.0
#: Health for a restore: the snapshot at most this old …
HEALTHY_SNAPSHOT_S = 5.0
#: … and slowcontrol's interlocks summary (every 15 s) delivered this recently.
HEALTHY_INTERLOCKS_S = 45.0
#: How often the service notes in continuity.json that it is alive.
ALIVE_EVERY_S = 30.0
#: Reasons kept per suspension.
MAX_REASONS = 6


def utc_iso(ts: Optional[float]) -> Optional[str]:
    """Epoch seconds → ``2026-10-22T05:00:00Z`` (None stays None)."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_text(text: Any, limit: int = LOG_TEXT_MAX) -> str:
    """Text for one service-log line: line breaks shown as ``\\n`` (a raw
    newline would start a second journal entry), cut to ``limit`` characters."""
    s = str(text).replace("\r", "\\r").replace("\n", "\\n")
    return s if len(s) <= limit else s[:limit - 1] + "…"


def default_mono(clock: Callable[[], float]) -> Callable[[], float]:
    """The clock deadlines are kept on: ``time.monotonic`` beside the real
    wall clock (a step of the system clock must neither stretch an arm nor
    delay an LN2 close), the injected clock itself when a test fakes time."""
    return time.monotonic if clock is time.time else clock


def _is_number(x: Any) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(float(x))
    except OverflowError:
        return False


def _dur(seconds: float) -> str:
    s = max(0.0, float(seconds))
    if s < 120:
        return f"{s:.0f} s"
    if s < 7200:
        return f"{s / 60:.0f} min"
    return f"{s / 3600:.1f} h"


# ──────────────────────────────────────────────────────────────────────────
# ArmState
# ──────────────────────────────────────────────────────────────────────────

class ArmState:
    """Who may write what right now: the arms or the DAQ's grant, minus the
    suspensions.  Arms are never persisted (all off at start); suspensions
    are, in ``continuity.json``.

    ``is_armed(g)`` means "in force": an AI write to ``g`` may go ahead as far
    as permission goes (the rails and the preconditions still apply).
    """

    def __init__(self, rails, audit=None, *, clock: Callable[[], float] = time.time,
                 mono: Optional[Callable[[], float]] = None, mode: str = "arms",
                 grant=None, restore_window_s: float = 0.0,
                 continuity_path=None, instrument_page: str = DEFAULT_INSTRUMENT_PAGE):
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        if mode == "grant" and grant is None:
            raise ValueError("grant mode needs a GrantState")
        self._rails = rails
        self._audit = audit
        self._clock = clock
        self._mono = mono if mono is not None else default_mono(clock)
        self.mode = mode
        self._grant = grant
        self.restore_window_s = float(restore_window_s)
        self.continuity_path = Path(continuity_path) if continuity_path else None
        self.instrument_page = instrument_page
        self._lock = threading.RLock()           # bookkeeping only, never held while waiting
        # Read without the lock by is_armed(): single dict lookups are atomic.
        # Expiry is kept on the monotonic clock (arms are never persisted);
        # the wall-clock time is for display only.
        self._flags: Dict[str, bool] = {g: False for g in GROUPS}
        self._expires: Dict[str, Optional[float]] = {g: None for g in GROUPS}
        self._info: Dict[str, dict] = {g: {"since_utc": None, "expires_utc": None, "by": None,
                                           "last_disarm": None} for g in GROUPS}
        # group → {since_mono, since_ts, since_utc, reasons, restorable, latched,
        #          healthy_since, latched_utc} while suspended, else None.
        self._susp: Dict[str, Optional[dict]] = {g: None for g in GROUPS}
        # The last state refresh() saw: "in_force" | "paused" | "off".
        self._state: Dict[str, str] = {g: "off" for g in GROUPS}
        self._in_force_since: Dict[str, Optional[str]] = {g: None for g in GROUPS}
        self._listeners: List[Callable[[str, bool, Optional[str]], None]] = []
        self._change_listeners: List[Callable[[], None]] = []
        self.auto_disarms = 0
        self._last_alive_write: Optional[float] = None

    @property
    def grant(self):
        return self._grant

    @property
    def grant_mode(self) -> bool:
        return self.mode == "grant"

    # reading -------------------------------------------------------------

    def _base(self, group: str) -> bool:
        """Granted (grant mode) or armed and not expired (arms mode)."""
        if self.mode == "grant":
            return self._grant.allows(group)
        if not self._flags.get(group, False):
            return False
        exp = self._expires.get(group)
        return exp is None or self._mono() < exp

    def wanted(self, group: str) -> bool:
        """A person currently means ``group`` to be usable: armed, or granted
        by the last trusted grant with the grace not run out."""
        if self.mode == "grant":
            return self._grant.wanted(group)
        return self._base(group)

    def is_armed(self, group: str) -> bool:
        """True while ``group`` is in force.  No locks."""
        return group in self._susp and self._susp[group] is None and self._base(group)

    def paused(self, group: str) -> bool:
        """Grant mode, a gap shorter than the grace: the last trusted grant
        allows ``group`` but is no longer fresh.  Writes are refused; running
        ramps wait instead of stopping."""
        return (self.mode == "grant" and self._susp.get(group) is None
                and self._grant.wanted(group) and not self._grant.allows(group))

    def armed_groups(self) -> List[str]:
        return [g for g in GROUPS if self.is_armed(g)]

    @property
    def arm_hours(self) -> Optional[float]:
        """How long a new arm lasts (``general.arm_hours`` of the rails in force)."""
        return self._rails.arm_hours

    def expired_groups(self) -> List[str]:
        """Arms mode: groups still flagged armed whose expiry time has passed."""
        now = self._mono()
        return [g for g in GROUPS
                if self._flags[g] and self._expires[g] is not None and now >= self._expires[g]]

    def last_disarm(self, group: str) -> Optional[dict]:
        with self._lock:
            ld = self._info[group]["last_disarm"]
            return dict(ld) if ld else None

    def suspension(self, group: str) -> Optional[dict]:
        """``{since_utc, reasons, latched, restore_by_utc}`` while suspended, else None."""
        with self._lock:
            s = self._susp.get(group)
            if s is None:
                return None
            return {"since_utc": s["since_utc"], "reasons": list(s["reasons"]),
                    "latched": s["latched"], "latched_utc": s.get("latched_utc"),
                    "restore_by_utc": (None if s["latched"] else
                                       utc_iso(s["since_ts"] + self.restore_window_s))}

    def suspended_groups(self) -> List[str]:
        return [g for g in GROUPS if self._susp.get(g) is not None]

    def snapshot(self) -> Dict[str, dict]:
        """Per group: ``{armed (= in force), in_force, paused, since_utc,
        expires_utc, by, last_disarm, suspended, why}`` for the status."""
        out = {}
        with self._lock:
            info = copy.deepcopy(self._info)
            since = dict(self._in_force_since)
        cur = self._grant.current() if self._grant is not None else None
        for g in GROUPS:
            armed = self.is_armed(g)
            if self.mode == "grant":
                by = cur.get("by") if armed and cur else None
                since_utc, expires = (since[g] if armed else None), None
            else:
                by = info[g]["by"] if armed else None
                since_utc = info[g]["since_utc"] if armed else None
                expires = info[g]["expires_utc"] if armed else None
            out[g] = {"armed": armed, "in_force": armed, "paused": self.paused(g),
                      "since_utc": since_utc, "expires_utc": expires, "by": by,
                      "last_disarm": info[g]["last_disarm"],
                      "suspended": self.suspension(g), "why": self.why(g)}
        return out

    # explaining ------------------------------------------------------------

    def _suspension_text(self, group: str, s: dict) -> str:
        reasons = "; ".join(s["reasons"]) or "no reason recorded"
        if s["latched"]:
            how = (f"re-arm it on the Control page ({CONTROL_PAGE})" if self.mode == "arms" else
                   f"a person must resume it on the Control page ({CONTROL_PAGE}, signed in with "
                   f"a DAQ account) or untick and re-tick “{GROUP_LABELS[group]}” on the DAQ")
            return f"suspended since {s['since_utc']} ({reasons}) — {how}"
        return (f"suspended since {s['since_utc']} ({reasons}) — it comes back by itself if "
                f"everything is healthy again by "
                f"{utc_iso(s['since_ts'] + self.restore_window_s)}")

    def why(self, group: str) -> Optional[str]:
        """Why ``group`` is not in force (None when it is)."""
        if self.is_armed(group):
            return None
        s = self._susp.get(group)
        if s is not None:
            return self._suspension_text(group, s)
        if self.mode == "arms":
            if self._flags.get(group) and group in self.expired_groups():
                return "the arm expired"
            return "not armed on the Control page"
        gs = self._grant
        cur = gs.current()
        if cur is None:
            p = gs.last_problem
            return ("no trusted grant from the DAQ yet"
                    + (f": {p['text']}" if p else " (its first poll has not answered)"))
        if not gs.fresh():
            age = gs.age_mono() or 0.0
            p = gs.last_problem
            text = (f"no fresh grant from the DAQ: the last trusted one arrived {_dur(age)} ago "
                    f"(valid {float(cur['valid_s']):g} s)")
            if p:
                text += f"; {p['text']}"
            if gs.wanted(group):
                text += f"; running ramps are paused and stop at {gs.teardown_at_utc()}"
            return text
        if cur["on"] is not True:
            return "the instrument is OFF on the DAQ"
        if cur["slow"].get(group) is not True:
            return f"“{GROUP_LABELS[group]}” is not ticked on the DAQ's Instrument page"
        return "not in force"                    # not reached: allows() held

    def overall_why(self) -> str:
        """One sentence for everything not in force; a reason every group
        shares (instrument off, no fresh grant) is said once."""
        missing = [(g, self.why(g)) for g in GROUPS]
        missing = [(g, w) for g, w in missing if w]
        if not missing:
            return "every group is in force"
        paused = "; running ramps are paused and stop at "
        if len(missing) == len(GROUPS) and len({w.split(paused)[0] for _g, w in missing}) == 1:
            return max((w for _g, w in missing), key=len)
        return "; ".join(f"{g}: {w}" for g, w in missing)

    def not_armed_text(self, group: str) -> str:
        """The refusal sentence for a write to a group that is not in force."""
        name = GROUP_NAMES.get(group, group)
        label = GROUP_LABELS.get(group, group)
        s = self._susp.get(group)
        if self.mode == "arms":
            if s is not None:
                return (f"{name}: AI control is {self._suspension_text(group, s)}.")
            text = (f"{name} are not armed for AI control. Ask Lucas to arm them on the Control "
                    f"page ({CONTROL_PAGE}).")
            ld = self.last_disarm(group)
            if ld and ld.get("reason"):
                text += f" Last disarmed {ld.get('utc')}: {ld['reason']}."
            return text
        why = self.why(group) or "not in force"
        cur = self._grant.current()
        if s is not None:
            action = ("" if not s["latched"] else
                      " Ask a person to do that; do not retry before.")
        elif cur is None or not self._grant.fresh():
            action = (" Nothing you can do changes this: tell a person that the DAQ's signed "
                      "grant is not reaching the Pi.")
        elif cur["on"] is not True:
            action = (f" Ask a person to turn the instrument ON on the DAQ's Instrument page "
                      f"({self.instrument_page}); only someone signed in there can.")
        else:
            action = (f" Ask a person to tick “{label}” on the DAQ's Instrument page "
                      f"({self.instrument_page}).")
        return f"{name}: AI control is not in force — {why}.{action}"

    def instrument_view(self) -> dict:
        """The ``instrument`` object of the status, ``GET /api/v1/instrument``
        and the AI's reads."""
        gv = self._grant.view() if self._grant is not None else None
        in_force = {g: self.is_armed(g) for g in GROUPS}
        groups = {g: {"in_force": in_force[g], "paused": self.paused(g), "why": self.why(g),
                      "suspended": self.suspension(g)} for g in GROUPS}
        if self.mode == "grant":
            available = bool(gv) and gv["secret"] == "ok"
            why = self.overall_why()
        else:
            available = True
            why = ("aicontrol is in arms mode (the fallback): the Control page's arm buttons "
                   "decide, not the DAQ's boxes; " + self.overall_why())
        return {
            "available": available,
            "mode": self.mode,
            "on": gv["on"] if gv else None,
            "grant_age_s": gv["grant_age_s"] if gv else None,
            "seq": gv["seq"] if gv else None,
            "by": gv["by"] if gv else None,
            "since_utc": gv["since_utc"] if gv else None,
            "in_force": in_force,
            "why": why,
            "groups": groups,
            "fresh": gv["fresh"] if gv else None,
            "valid_s": gv["valid_s"] if gv else None,
            "teardown_at_utc": gv["teardown_at_utc"] if gv else None,
            "last_problem": gv["last_problem"] if gv else None,
            "secret": gv["secret"] if gv else None,
            "grace_s": self._grant.grace_s if self._grant is not None else None,
            "restore_window_s": self.restore_window_s,
            "instrument_page": self.instrument_page,
        }

    # listeners -----------------------------------------------------------

    def add_listener(self, fn: Callable[[str, bool, Optional[str]], None]) -> None:
        """``fn(group, in_force, reason)`` when a group comes into force
        (True) or is torn down (False: ramps stop).  A short grant gap is not
        a tear-down: it only pauses.  Any thread."""
        self._listeners.append(fn)

    def add_change_listener(self, fn: Callable[[], None]) -> None:
        """``fn()`` after anything that may change what the status shows."""
        self._change_listeners.append(fn)

    def _notify(self, group: str, armed: bool, reason: Optional[str]) -> None:
        for fn in list(self._listeners):
            try:
                fn(group, armed, reason)
            except Exception:
                log.exception("Error in arm listener")

    def _notify_change(self) -> None:
        for fn in list(self._change_listeners):
            try:
                fn()
            except Exception:
                log.exception("Error in arm change listener")

    def refresh(self, reason: Optional[str] = None) -> None:
        """Work out each group's state and tell the listeners what changed.
        Called after every change here and by the supervisor every tick
        (grant freshness and arm expiry change with time alone)."""
        changes = []
        now_utc = utc_iso(self._clock())
        with self._lock:
            for g in GROUPS:
                st = "in_force" if self.is_armed(g) else ("paused" if self.paused(g) else "off")
                prev = self._state[g]
                if st != prev:
                    self._state[g] = st
                    if st == "in_force" and prev == "off":
                        self._in_force_since[g] = now_utc
                    elif st == "off":
                        self._in_force_since[g] = None
                    changes.append((g, prev, st))
        for g, prev, st in changes:
            if st == "in_force":
                if prev == "paused":
                    log.info("AI control: %s in force again (a fresh grant)", g)
                else:
                    log.warning("AI control: %s in force", g)
                self._notify(g, True, None)
            elif st == "off" and prev in ("in_force", "paused"):
                why = reason or self.why(g) or "not in force"
                log.warning("AI control: %s no longer in force — %s", g, log_text(why, 300))
                self._notify(g, False, why)
            elif st == "paused":
                log.warning("AI control: %s paused — %s", g, log_text(self.why(g), 300))
        self._notify_change()

    # changing: arms mode ---------------------------------------------------

    def arm(self, group: str, by: str = "unknown") -> bool:
        """Arms mode: arm ``group`` (clears its suspension).  Refused in grant
        mode, where the DAQ's boxes decide.  True when armed."""
        if group not in GROUPS:
            raise ValueError(f"unknown group {group!r}")
        if self.mode == "grant":
            detail = (f"arm of {group} by {by} ignored: aicontrol is in grant mode — the DAQ's "
                      f"Instrument page ({self.instrument_page}) decides what the AI may use")
            log.warning("AI control: %s", detail)
            if self._audit is not None:
                self._audit.record("arm", detail, by=by)
            return False
        hours = self._rails.arm_hours
        now = self._clock()
        expires = now + float(hours) * 3600.0 if hours is not None else None
        expires_mono = self._mono() + float(hours) * 3600.0 if hours is not None else None
        with self._lock:
            again = self._flags[group] and self.is_armed(group)
            self._expires[group] = expires_mono     # expiry before the flag
            self._info[group].update(since_utc=utc_iso(now), expires_utc=utc_iso(expires), by=by)
            had = self._susp[group]
            self._susp[group] = None
            self._flags[group] = True
        until = f"expires {utc_iso(expires)} ({hours:g} h)" if expires else "no time limit"
        detail = (f"{group} {'re-armed' if again else 'armed'} by {by} — {until}"
                  + (" (its suspension cleared)" if had else ""))
        log.warning("AI control: %s", detail)
        if self._audit is not None:
            self._audit.record("arm", detail, by=by)
        if had:
            self._save_continuity()
        self.refresh()
        return True

    def expire(self, group: str) -> None:
        """Arms mode: an arm ran out — a plain disarm, as before."""
        with self._lock:
            was = self._flags[group]
            self._flags[group] = False
            self._expires[group] = None
            cleared = self._susp[group] is not None
            self._susp[group] = None                # nothing armed: nothing to suspend
            if was:
                self._info[group]["last_disarm"] = {"reason": "the arm expired",
                                                    "utc": utc_iso(self._clock())}
                self.auto_disarms += 1
        if was:
            detail = f"{group} disarmed — the arm expired"
            log.warning("AI control: %s", detail)
            if self._audit is not None:
                self._audit.record("auto_disarm", detail)
            self.refresh("the arm expired")
        if cleared:
            self._save_continuity()

    # changing: both modes ---------------------------------------------------

    def disarm(self, group: str, reason: str, *, by: Optional[str] = None,
               auto: bool = False, restorable: bool = True) -> bool:
        """Take ``group`` away; True when it had been armed / granted.

        ``auto``: the supervisor's own — a suspension that undoes itself
        within the restore window when ``restorable``.  A person's disarm
        clears the arm in arms mode; in grant mode it is a latched suspension
        (the "stop AI control" button)."""
        return bool(self._disarm([group], reason, by=by, auto=auto, restorable=restorable))

    def disarm_all(self, reason: str, *, by: Optional[str] = None, auto: bool = False,
                   restorable: bool = True) -> List[str]:
        """Take every group away; returns the groups that had been armed / granted."""
        return self._disarm(list(GROUPS), reason, by=by, auto=auto, restorable=restorable)

    def _disarm(self, groups: List[str], reason: str, *, by: Optional[str], auto: bool,
                restorable: bool) -> List[str]:
        if not auto and self.mode == "arms":
            return self._human_disarm(groups, reason, by=by)
        return self._suspend(groups, reason, restorable=restorable and auto, by=by,
                             kind="auto_disarm" if auto else "disarm", count=auto)

    def _human_disarm(self, groups: List[str], reason: str, *, by: Optional[str]) -> List[str]:
        now_utc = utc_iso(self._clock())
        changed, cleared = [], []
        with self._lock:
            for g in groups:
                if g not in GROUPS:
                    continue
                was = self._flags[g]
                self._flags[g] = False              # flag first, then the rest
                self._expires[g] = None
                if self._susp[g] is not None:
                    self._susp[g] = None
                    cleared.append(g)
                if was:
                    changed.append(g)
                    self._info[g]["last_disarm"] = {"reason": reason, "utc": now_utc}
        if changed:
            detail = f"{', '.join(changed)} disarmed — {reason}"
            log.warning("AI control: %s", detail)
            if self._audit is not None:
                self._audit.record("disarm", detail, by=by)
        else:
            log.info("AI control: disarm (%s) of %s — nothing was armed", reason, ", ".join(groups))
        if cleared:
            self._save_continuity()
        self.refresh(reason)
        return changed

    def _suspend(self, groups: List[str], reason: str, *, restorable: bool,
                 by: Optional[str] = None, kind: str = "auto_disarm", force: bool = False,
                 count: bool = True) -> List[str]:
        now, mono = self._clock(), self._mono()
        latch = (not restorable) or self.restore_window_s <= 0
        new, hardened = [], []
        with self._lock:
            for g in groups:
                if g not in GROUPS:
                    continue
                if not force and not self.wanted(g):
                    continue                         # nothing granted: nothing to take away
                s = self._susp[g]
                if s is None:
                    self._susp[g] = {"since_mono": mono, "since_ts": now,
                                     "since_utc": utc_iso(now), "reasons": [reason],
                                     "restorable": not latch, "latched": latch,
                                     "latched_utc": utc_iso(now) if latch else None,
                                     "healthy_since": None}
                    new.append(g)
                else:
                    if reason not in s["reasons"]:
                        s["reasons"] = (s["reasons"] + [reason])[-MAX_REASONS:]
                    if latch and not s["latched"]:
                        s["latched"], s["restorable"] = True, False
                        s["latched_utc"] = utc_iso(now)
                        hardened.append(g)
                self._info[g]["last_disarm"] = {"reason": reason, "utc": utc_iso(now)}
            if new and count:
                self.auto_disarms += 1
        if not new and not hardened:
            log.info("AI control: %s (%s) — nothing granted to suspend", log_text(reason, 300),
                     ", ".join(groups))
            return []
        if latch:
            how = ("re-arm to undo it" if self.mode == "arms" else
                   "a person must resume it on the Control page (signed in with a DAQ account) "
                   "or untick and re-tick it on the DAQ")
        else:
            how = (f"it comes back by itself if everything is healthy again by "
                   f"{utc_iso(now + self.restore_window_s)}")
        detail = f"{', '.join(new + hardened)} suspended — {reason}; {how}"
        log.warning("AI control: %s", log_text(detail, 500))
        if self._audit is not None:
            self._audit.record(kind, detail, by=by)
        self._save_continuity()
        self.refresh(reason)
        return new

    def resume(self, groups: Optional[List[str]], by: str) -> List[str]:
        """A signed-in person clears suspensions (None: every group)."""
        wanted = list(GROUPS) if groups is None else [g for g in groups if g in GROUPS]
        cleared = []
        with self._lock:
            for g in wanted:
                if self._susp[g] is not None:
                    self._susp[g] = None
                    cleared.append(g)
        if cleared:
            detail = f"{', '.join(cleared)} resumed by {by}"
            log.warning("AI control: %s", detail)
            if self._audit is not None:
                self._audit.record("resume", detail, by=by)
            self._save_continuity()
        self.refresh()
        return cleared

    def on_grant(self, prev: Optional[dict], new: dict) -> None:
        """A trusted grant arrived: a group it no longer grants loses its
        suspension (ticking it again is a person's new decision)."""
        cleared = []
        with self._lock:
            for g in GROUPS:
                if self._susp[g] is not None and (new["on"] is not True
                                                  or new["slow"].get(g) is not True):
                    self._susp[g] = None
                    cleared.append(g)
        if cleared:
            detail = (f"suspension of {', '.join(cleared)} cleared: the DAQ no longer grants "
                      f"{'them' if len(cleared) > 1 else 'it'} (seq {new['seq']}); granting "
                      f"again is a person's new decision")
            log.warning("AI control: %s", detail)
            if self._audit is not None:
                self._audit.record("resume", detail, by="the DAQ's grant")
            self._save_continuity()
        self.refresh()

    def tick_suspensions(self, healthy: Callable[[str], bool]) -> None:
        """Restore or latch the suspensions that are waiting (supervisor tick)."""
        with self._lock:
            waiting = [g for g in GROUPS
                       if self._susp[g] is not None and not self._susp[g]["latched"]]
        if not waiting:
            return
        health = {}
        for g in waiting:
            try:
                health[g] = bool(healthy(g))
            except Exception:
                log.exception("Health check for %s failed", g)
                health[g] = False
        mono, now = self._mono(), self._clock()
        window = self.restore_window_s
        restored, latched = [], []
        with self._lock:
            for g in waiting:
                s = self._susp[g]
                if s is None or s["latched"]:
                    continue
                if health[g]:
                    if s["healthy_since"] is None:
                        s["healthy_since"] = mono
                    if (s["healthy_since"] - s["since_mono"] <= window
                            and mono - s["healthy_since"] >= RESTORE_SETTLE_S):
                        self._susp[g] = None
                        restored.append((g, s))
                        continue
                else:
                    s["healthy_since"] = None
                began = s["healthy_since"]
                if mono - s["since_mono"] > window and (began is None
                                                         or began - s["since_mono"] > window):
                    s["latched"], s["restorable"] = True, False
                    s["latched_utc"] = utc_iso(now)
                    latched.append((g, s))
        for g, s in restored:
            detail = (f"{g} restored by itself after {_dur(mono - s['since_mono'])}: everything "
                      f"it depends on has been healthy for {RESTORE_SETTLE_S:g} s (it was "
                      f"suspended for: {'; '.join(s['reasons'])})")
            log.warning("AI control: %s", log_text(detail, 500))
            if self._audit is not None:
                self._audit.record("restore", detail)
        for g, s in latched:
            how = ("re-arm it on the Control page" if self.mode == "arms" else
                   "a person must now resume it on the Control page (signed in with a DAQ "
                   "account) or untick and re-tick it on the DAQ")
            detail = (f"{g}: not healthy again within the {window:g} s restore window (suspended "
                      f"since {s['since_utc']} for: {'; '.join(s['reasons'])}) — {how}")
            log.warning("AI control: %s", log_text(detail, 500))
            if self._audit is not None:
                self._audit.record("latch", detail)
        if restored or latched:
            self._save_continuity()
            self.refresh()

    # continuity.json ---------------------------------------------------------

    def load_continuity(self) -> None:
        """At start (grant mode): reload the suspensions, and latch every group
        when the service was down longer than the restore window (or there is
        no record of when it last ran).  Arms mode starts disarmed anyway."""
        if self.mode != "grant" or self.continuity_path is None:
            return
        now, mono = self._clock(), self._mono()
        doc: dict = {}
        try:
            doc = json.loads(self.continuity_path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            doc = {}
        except (OSError, ValueError) as e:
            log.error("continuity.json unreadable (%s) — every group starts suspended", e)
            doc = {"_broken": str(e)}
        loaded = []
        susp = doc.get("suspensions") if isinstance(doc.get("suspensions"), dict) else {}
        with self._lock:
            for g, s in susp.items():
                if g not in GROUPS or not isinstance(s, dict) or not _is_number(s.get("since_ts")):
                    continue
                reasons = [str(r) for r in s.get("reasons", []) if isinstance(r, str)][-MAX_REASONS:]
                latched = s.get("latched") is not False or self.restore_window_s <= 0
                since_ts = float(s["since_ts"])
                self._susp[g] = {"since_mono": mono - max(0.0, now - since_ts),
                                 "since_ts": since_ts, "since_utc": utc_iso(since_ts),
                                 "reasons": reasons or ["(no reason recorded)"],
                                 "restorable": not latched, "latched": latched,
                                 "latched_utc": s.get("latched_utc") if latched else None,
                                 "healthy_since": None}
                loaded.append(g)
        if loaded:
            log.warning("Suspensions reloaded from continuity.json: %s", ", ".join(loaded))
        alive = doc.get("alive_ts")
        if "_broken" in doc:
            reason = f"aicontrol started and its continuity.json was unreadable ({doc['_broken']})"
        elif self.restore_window_s <= 0:
            reason = "aicontrol (re)started and the restore window is 0 (never by itself)"
        elif not _is_number(alive):
            reason = ("aicontrol started with no record of when it last ran (first start with "
                      "Instrument On/Off)")
        elif now - float(alive) > self.restore_window_s:
            reason = (f"aicontrol was not running for {_dur(now - float(alive))} (since "
                      f"{utc_iso(float(alive))}), longer than the {self.restore_window_s:g} s "
                      f"restore window")
        else:
            reason = None
        if reason:
            self._suspend(list(GROUPS), reason, restorable=False, kind="latch", force=True,
                          count=False)
        else:
            self._save_continuity()

    def touch_alive(self, force: bool = False) -> None:
        """Note in continuity.json that the service is alive (every
        :data:`ALIVE_EVERY_S`; ``force`` at shutdown)."""
        mono = self._mono()
        if not force and self._last_alive_write is not None \
                and mono - self._last_alive_write < ALIVE_EVERY_S:
            return
        self._save_continuity()

    def _save_continuity(self) -> None:
        if self.continuity_path is None:
            return
        now = self._clock()
        with self._lock:
            susp = {g: {"since_ts": s["since_ts"], "reasons": list(s["reasons"]),
                        "latched": s["latched"], "latched_utc": s.get("latched_utc")}
                    for g, s in self._susp.items() if s is not None}
            self._last_alive_write = self._mono()
        doc = {"alive_ts": now, "alive_utc": utc_iso(now), "mode": self.mode,
               "suspensions": susp}
        tmp = self.continuity_path.with_name(self.continuity_path.name + ".tmp")
        try:
            self.continuity_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(doc, indent=2, allow_nan=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.continuity_path)
        except OSError as e:
            log.error("Could not save %s: %s", self.continuity_path, e)

    # the human's MQTT command ---------------------------------------------

    def handle_command(self, payload: Any) -> None:
        """The human's MQTT ``<cmd_prefix>/arm`` message:
        ``{"group": "heaters"|"ln2"|"pneumatic"|"turbo"|"all", "armed": true|false, "by"?: str}``.

        ``armed`` must be a JSON bool (0 / 1 / "true" are refused, as the
        drivers' own gates do); ``"all"`` can only be disarmed.  In grant mode
        an arm is refused (the DAQ decides) and a disarm suspends until a
        person resumes ("stop AI control")."""
        if not isinstance(payload, dict):
            log.warning("Ignoring arm command: not a JSON object")
            return
        raw_by = payload.get("by")
        by = raw_by.strip()[:80] if isinstance(raw_by, str) and raw_by.strip() else "unknown"
        group, armed = payload.get("group"), payload.get("armed")
        unknown = sorted(str(k) for k in payload if k not in ("group", "armed", "by"))
        problem = None
        if unknown:
            problem = f"unknown key {unknown[0]!r}"
        elif not isinstance(group, str) or group not in GROUPS + ("all",):
            problem = "group must be heaters, ln2, pneumatic, turbo or all"
        elif not isinstance(armed, bool):
            problem = "armed must be true or false (a JSON bool)"
        elif group == "all" and armed:
            problem = '"all" can only be disarmed'
        if problem:
            log.warning("Ignoring arm command %r from %s: %s", payload, by, problem)
            if self._audit is not None:
                self._audit.record("arm", f"arm command ignored: {problem}", by=by,
                                   args=payload)
            return
        if armed:
            self.arm(group, by)
            return
        reason = (f"stopped by {by} on the Control page" if self.mode == "grant"
                  else f"disarmed by {by}")
        if group == "all":
            self.disarm_all(reason, by=by)
        else:
            self.disarm(group, reason, by=by)


# ──────────────────────────────────────────────────────────────────────────
# LN2 open timers (runtime.json)
# ──────────────────────────────────────────────────────────────────────────

class Ln2Timers:
    """``{vessel: {opened_ts, deadline_ts, opened_utc, deadline_utc, max_open_minutes,
    seen_open}}`` persisted atomically in ``runtime.json`` so a restarted
    service still closes.

    ``seen_open`` turns true once a status after the AI's open showed the
    valve open (or commanded open).  Until then a "closed" status proves
    nothing — the open may still be queued in slowcontrol — so it does not
    clear the timer before the deadline.  Each entry also carries an
    in-memory ``deadline_mono`` on the monotonic clock: a backward step of
    the wall clock cannot delay the close (wall time is only what survives a
    restart)."""

    def __init__(self, path, *, clock: Callable[[], float] = time.time,
                 mono: Optional[Callable[[], float]] = None,
                 on_change: Optional[Callable[[], None]] = None):
        self.path = Path(path)
        self._clock = clock
        self.mono = mono if mono is not None else default_mono(clock)
        self._lock = threading.Lock()
        self._timers: Dict[str, dict] = {}
        self._on_change = on_change
        self.error: Optional[str] = None

    def set_on_change(self, fn: Optional[Callable[[], None]]) -> None:
        self._on_change = fn

    def is_due(self, t: dict, now: float) -> bool:
        """True once the deadline has passed on either clock (a forward step
        only closes early — the safe direction)."""
        return now >= t["deadline_ts"] or self.mono() >= t["deadline_mono"]

    def load(self) -> None:
        """Read runtime.json.  A broken file is logged and reported, never fatal."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as e:
            self.error = f"runtime.json unreadable: {e}"
            log.error("%s — LN2 auto-close timers from before the restart are lost", self.error)
            return
        try:
            doc = json.loads(text)
            timers = doc.get("ln2_timers", {}) if isinstance(doc, dict) else None
            if not isinstance(timers, dict):
                raise ValueError("ln2_timers is not an object")
        except ValueError as e:
            self.error = f"runtime.json invalid: {e}"
            log.error("%s — LN2 auto-close timers from before the restart are lost", self.error)
            return
        loaded = {}
        now, mono = self._clock(), self.mono()
        for vessel, t in timers.items():
            if vessel not in VESSELS:
                log.error("runtime.json: ignoring an LN2 timer for unknown vessel %r", vessel)
                continue
            if (isinstance(t, dict) and _is_number(t.get("opened_ts"))
                    and _is_number(t.get("deadline_ts"))):
                deadline = float(t["deadline_ts"])
                loaded[str(vessel)] = {
                    "opened_ts": float(t["opened_ts"]), "deadline_ts": deadline,
                    "opened_utc": utc_iso(float(t["opened_ts"])),
                    "deadline_utc": utc_iso(deadline),
                    "max_open_minutes": t.get("max_open_minutes"),
                    "seen_open": t.get("seen_open") is True,
                    "deadline_mono": mono + max(0.0, deadline - now),
                    "close_attempts": 0, "last_attempt_ts": None, "last_attempt_mono": None}
            else:
                log.error("runtime.json: ignoring malformed LN2 timer for %r: %r", vessel, t)
        with self._lock:
            self._timers = loaded
        if loaded:
            log.warning("LN2 auto-close timers reloaded: %s",
                        ", ".join(f"{v} (deadline {t['deadline_utc']})" for v, t in loaded.items()))

    def set(self, vessel: str, minutes: float, opened_ts: Optional[float] = None) -> dict:
        wall = self._clock()
        now = wall if opened_ts is None else opened_ts
        deadline = now + float(minutes) * 60.0
        entry = {"opened_ts": now, "deadline_ts": deadline, "opened_utc": utc_iso(now),
                 "deadline_utc": utc_iso(deadline), "max_open_minutes": minutes,
                 "seen_open": False, "deadline_mono": self.mono() + (deadline - wall),
                 "close_attempts": 0, "last_attempt_ts": None, "last_attempt_mono": None}
        with self._lock:
            self._timers[vessel] = entry
            self._save_locked()
        self._changed()
        return dict(entry)

    def mark_seen_open(self, vessel: str) -> None:
        """A status after the AI's open showed the valve open: from now on a
        "closed" status means the fill is over (persisted)."""
        with self._lock:
            t = self._timers.get(vessel)
            if t is None or t["seen_open"]:
                return
            t["seen_open"] = True
            self._save_locked()
        log.info("LN2 %s: the AI's open has been seen", vessel)

    def clear(self, vessel: str) -> bool:
        with self._lock:
            had = self._timers.pop(vessel, None) is not None
            if had:
                self._save_locked()
        if had:
            self._changed()
        return had

    def note_attempt(self, vessel: str, ts: float) -> int:
        with self._lock:
            t = self._timers.get(vessel)
            if t is None:
                return 0
            t["close_attempts"] += 1
            t["last_attempt_ts"] = ts
            t["last_attempt_mono"] = self.mono()
            return t["close_attempts"]

    def get(self, vessel: str) -> Optional[dict]:
        with self._lock:
            t = self._timers.get(vessel)
            return dict(t) if t else None

    def all(self) -> Dict[str, dict]:
        with self._lock:
            return {v: dict(t) for v, t in self._timers.items()}

    def status(self) -> Dict[str, dict]:
        """``{vessel: {opened_utc, deadline_utc}}`` for the status payload."""
        with self._lock:
            return {v: {"opened_utc": t["opened_utc"], "deadline_utc": t["deadline_utc"]}
                    for v, t in self._timers.items()}

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                log.exception("Error in LN2 timer change callback")

    def _save_locked(self) -> None:
        keys = ("opened_ts", "deadline_ts", "opened_utc", "deadline_utc", "max_open_minutes",
                "seen_open")
        doc = {"ln2_timers": {v: {k: t[k] for k in keys} for v, t in self._timers.items()}}
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(doc, indent=2, allow_nan=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError as e:
            # The timer still runs in memory; only a restart would lose it.
            log.error("Could not save LN2 timers to %s: %s", self.path, e)


# ──────────────────────────────────────────────────────────────────────────
# Supervisor
# ──────────────────────────────────────────────────────────────────────────

class Supervisor:
    """Suspension triggers, restores, the grant's time-based edges and the LN2
    auto-close, on a 1 s tick + bus observers."""

    def __init__(self, bus, arms: ArmState, audit, zones, timers: Ln2Timers, *,
                 clock: Callable[[], float] = time.time, tick_s: float = 1.0,
                 mono: Optional[Callable[[], float]] = None,
                 level_stale_grace_s: float = 0.0, grant=None):
        self._bus = bus
        self._arms = arms
        self._audit = audit
        self._zones = zones
        self._timers = timers
        self._clock = clock
        self._mono = mono if mono is not None else default_mono(clock)
        self._started_mono = self._mono()
        self._grant = grant
        self._tick_s = tick_s
        self.level_stale_grace_s = float(level_stale_grace_s)
        # The heater hold while a not-ok of GRACE_RULES only waits out the
        # grace: {rules, since_mono, deadline_mono, since_utc, disarm_at_utc}.
        # The lock makes each change happen once (an ok message and the
        # deadline can race); it is never held while disarming.
        self._hold: Optional[dict] = None
        self._hold_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_uptime: Optional[float] = None
        self._pv_tripped: Optional[bool] = None
        self._interlocks_ok: Optional[bool] = None
        self._alive_prev: Optional[bool] = None
        # (vessel, opened_ts) → monotonic time a due timer first had no live
        # valve status; the ones already audited for it.
        self._unknown_since: Dict[Tuple[str, float], float] = {}
        self._unknown_noted: set = set()
        self._unknown_logged: Dict[str, float] = {}
        bus.on_connect_hook(self._on_connect)
        bus.on_status(HEARTBEAT_TOPIC, self._on_heartbeat)
        bus.on_status(PV_INTERLOCK_TOPIC, self._on_pv_interlock)
        bus.on_status(INTERLOCKS_TOPIC, self._on_interlocks)

    # thread --------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="aicontrol-supervisor",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._tick_s):
            try:
                self.tick()
            except Exception:
                log.exception("Supervisor tick failed")

    # bus observers (paho thread: no waiting) --------------------------------

    def _live(self, topic: str) -> bool:
        r = self._bus.raw(topic)
        return bool(r) and not r["retained"]

    def _on_connect(self, is_reconnect: bool) -> None:
        if is_reconnect:
            self._arms.disarm_all("the AI service lost its MQTT broker connection "
                                  "(a disarm sent meanwhile could have been missed)", auto=True)
        # Edge baselines restart from what the broker replays.
        self._last_uptime = None
        self._take_hold()

    def _on_heartbeat(self, topic: str, payload: Any) -> None:
        if not self._live(topic):
            return                      # a retained replay says nothing about now
        up = payload.get("uptime_s") if isinstance(payload, dict) else None
        if not _is_number(up):
            return
        prev, self._last_uptime = self._last_uptime, float(up)
        if prev is not None and float(up) < prev:
            self._arms.disarm_all(f"slowcontrol restarted (heartbeat uptime {prev:.0f} s → "
                                  f"{float(up):.0f} s)", auto=True)

    def _on_pv_interlock(self, topic: str, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        tripped = payload.get("tripped") is True
        prev, self._pv_tripped = self._pv_tripped, tripped
        if tripped and prev is not True and self._live(topic):
            reasons = payload.get("reasons")
            why = "; ".join(f"RTD{k}: {v}" for k, v in reasons.items()) \
                if isinstance(reasons, dict) and reasons else "no reason given"
            self._arms.disarm("heaters", f"the PV interlock tripped ({why})", auto=True)

    def _on_interlocks(self, topic: str, payload: Any) -> None:
        if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
            return
        ok = payload["ok"]
        prev, self._interlocks_ok = self._interlocks_ok, ok
        if not self._live(topic):
            return
        if ok:
            self._end_hold()
            return
        rules = payload.get("rules_active")
        if self._grace_applies(rules):
            if prev is not False and self._hold is None:
                self._start_hold(rules)
            return                      # held, or already handled on the not-ok edge
        # Any other rule: at once, as always — and it ends a hold early.
        if self._take_hold() is not None or prev is not False:
            names = ", ".join(map(str, rules)) if isinstance(rules, list) and rules else "?"
            self._arms.disarm("heaters", f"slowcontrol interlocks turned not-ok ({names})",
                              auto=True)

    # level-stale grace ----------------------------------------------------

    def _grace_applies(self, rules: Any) -> bool:
        """A grace is set and every active rule is one of :data:`GRACE_RULES`."""
        return (self.level_stale_grace_s > 0 and isinstance(rules, list) and bool(rules)
                and all(isinstance(r, str) and r in GRACE_RULES for r in rules))

    def heater_hold(self) -> Optional[dict]:
        """``{rules, since_utc, disarm_at_utc}`` while heater writes are held, else None."""
        hold = self._hold
        if hold is None:
            return None
        return {"rules": list(hold["rules"]), "since_utc": hold["since_utc"],
                "disarm_at_utc": hold["disarm_at_utc"]}

    def _take_hold(self) -> Optional[dict]:
        with self._hold_lock:
            hold, self._hold = self._hold, None
        return hold

    def _start_hold(self, rules: List[str]) -> None:
        now, mono, grace = self._clock(), self._mono(), self.level_stale_grace_s
        hold = {"rules": sorted(rules), "since_mono": mono, "deadline_mono": mono + grace,
                "since_utc": utc_iso(now), "disarm_at_utc": utc_iso(now + grace)}
        with self._hold_lock:
            if self._hold is not None:
                return
            self._hold = hold
        detail = (f"heaters held, not disarmed: slowcontrol interlocks turned not-ok "
                  f"({', '.join(hold['rules'])}), only the GHS ESP32 level feeds. AI heater "
                  f"writes are refused until they clear; the heaters disarm at "
                  f"{hold['disarm_at_utc']} if they have not (level-stale grace {grace:g} s)")
        log.warning("AI control: %s", detail)
        if self._audit is not None and self._arms.is_armed("heaters"):
            self._audit.record("heater_hold", detail)

    def _end_hold(self) -> None:
        hold = self._take_hold()
        if hold is None:
            return
        held_s = self._mono() - hold["since_mono"]
        detail = (f"heaters: slowcontrol interlocks ok again after {held_s:.0f} s "
                  f"({', '.join(hold['rules'])} cleared within the {self.level_stale_grace_s:g} s "
                  f"level-stale grace); AI heater writes are allowed again")
        log.warning("AI control: %s", detail)
        if self._audit is not None and self._arms.is_armed("heaters"):
            self._audit.record("heater_hold", detail)

    def _check_hold(self) -> None:
        with self._hold_lock:
            hold = self._hold
            if hold is None or self._mono() < hold["deadline_mono"]:
                return
            self._hold = None
        self._arms.disarm("heaters", f"slowcontrol interlocks stayed not-ok "
                                     f"({', '.join(hold['rules'])}) past the "
                                     f"{self.level_stale_grace_s:g} s level-stale grace",
                          auto=True)

    # tick ----------------------------------------------------------------

    def tick(self) -> None:
        now = self._clock()
        for g in self._arms.expired_groups():
            self._arms.expire(g)
        if self._grant is not None:
            self._grant.check()
        if self._arms.armed_groups():
            age = self._bus.snapshot_age()
            if age is None:
                if self._mono() - self._started_mono >= STARTUP_SNAPSHOT_GRACE_S:
                    self._arms.disarm_all("no slowcontrol snapshot has been received", auto=True)
            elif age > SNAPSHOT_DISARM_AGE_S:
                self._arms.disarm_all(f"the slowcontrol snapshot is {age:.0f} s old "
                                      f"(> {SNAPSHOT_DISARM_AGE_S:.0f} s)", auto=True)
        self._check_hold()
        self._check_service_alive()
        self._check_timers(now)
        self._arms.tick_suspensions(self.healthy)
        self._arms.refresh()
        self._arms.touch_alive()

    def healthy(self, group: str) -> bool:
        """Everything ``group`` depends on is back: the broker, a fresh
        snapshot with slowcontrol alive, and for the heaters an untripped PV
        interlock, interlocks ok (delivered live) and no level-stale hold.
        A suspension restores itself only after this has held for
        :data:`RESTORE_SETTLE_S`."""
        if not self._bus.connected():
            return False
        age = self._bus.snapshot_age()
        if age is None or age > HEALTHY_SNAPSHOT_S:
            return False
        if self._bus.state_value("service_alive") is not True:
            return False
        if group == "heaters":
            r = self._bus.raw(PV_INTERLOCK_TOPIC)
            if not r or not isinstance(r["payload"], dict) or r["payload"].get("tripped") is not False:
                return False
            il = self._bus.live_payload(INTERLOCKS_TOPIC, HEALTHY_INTERLOCKS_S)
            if not isinstance(il, dict) or il.get("ok") is not True:
                return False
            if self._hold is not None:
                return False
        return True

    def _check_service_alive(self) -> None:
        snap_age = self._bus.snapshot_age()
        if snap_age is None or snap_age > 5.0:
            return
        view = self._bus.state("service_alive")
        if view is None:
            return
        # Re-reading the same snapshot gives the same value, so no false edge.
        alive = view.get("value") is True and view.get("freshness") == "fresh"
        prev, self._alive_prev = self._alive_prev, alive
        if prev is False and alive:
            self._arms.disarm_all("slowcontrol restarted (its heartbeat came back)", auto=True)

    # LN2 auto-close -------------------------------------------------------

    def _check_timers(self, now: float) -> None:
        for vessel, t in self._timers.all().items():
            try:
                self._check_timer(vessel, t, now)
            except Exception:                        # one bad timer must not stop the others
                log.exception("LN2 auto-close check for %s failed", vessel)

    def _check_timer(self, vessel: str, t: dict, now: float) -> None:
        """Act only on positive, live evidence: a valve whose state is unknown
        (no live status yet — the first ticks after a start, or the PLC
        driver down) is never closed, nor its timer cleared."""
        v = self._zones.vessels.get(vessel) if self._zones is not None else None
        topic = v["status_topic"] if v else f"xsphere/status/valve/{vessel}"
        prefix = v["command_prefix"] if v else f"xsphere/commands/valve/{vessel}"
        st = self._bus.live_payload(topic, LIVE_STATUS_S)
        due = self._timers.is_due(t, now)
        key = (vessel, t["opened_ts"])
        if not isinstance(st, dict):
            if due:
                self._status_unknown(vessel, t, key)
            return
        self._unknown_since.pop(key, None)
        is_open = st.get("state") == 1 or st.get("desired") == 1
        if is_open and not t.get("seen_open"):
            self._timers.mark_seen_open(vessel)
            t["seen_open"] = True
        closed = st.get("state") == 0 and st.get("desired") == 0
        # "Closed" ends the timer once the open was seen; before that the open
        # may still be queued in slowcontrol, so only at the deadline.
        if closed and (t.get("seen_open") or due):
            self._timers.clear(vessel)
            if t["close_attempts"]:
                log.warning("LN2 %s: closed after the service's auto-close", vessel)
            elif t.get("seen_open"):
                log.info("LN2 %s: valve shows closed — AI open timer cleared", vessel)
            else:
                log.info("LN2 %s: deadline passed with the valve closed (the AI's open was "
                         "never seen open) — AI open timer cleared", vessel)
            return
        if not due or not is_open:
            return
        last = t.get("last_attempt_mono")
        if last is not None and self._timers.mono() - last < AUTO_CLOSE_RETRY_S:
            return
        self._auto_close(vessel, t, st, prefix, now)

    def _status_unknown(self, vessel: str, t: dict, key: Tuple[str, float]) -> None:
        mono = self._timers.mono()
        first = self._unknown_since.setdefault(key, mono)
        last_log = self._unknown_logged.get(vessel)
        if last_log is None or mono - last_log >= 60.0:
            self._unknown_logged[vessel] = mono
            log.warning("LN2 %s: the AI open timer passed its deadline %s, but there is no live "
                        "valve status — not acting on an unknown state", vessel,
                        t["deadline_utc"])
        if mono - first >= UNKNOWN_STATUS_NOTE_S and key not in self._unknown_noted:
            self._unknown_noted.add(key)
            if self._audit is not None:
                self._audit.record("auto_close", f"LN2 {vessel}: the AI open timer passed its "
                                   f"deadline {t['deadline_utc']}, but there has been no live "
                                   f"valve status for over {UNKNOWN_STATUS_NOTE_S:.0f} s — the "
                                   f"service cannot tell whether the valve is open and has not "
                                   f"acted; check the valve", vessel=vessel)

    def _auto_close(self, vessel: str, t: dict, st: dict, prefix: str, now: float) -> None:
        attempt = self._timers.note_attempt(vessel, now)
        published = []
        # auto_open off first (if on — or missing from the live status of a
        # valve seen open), then the valve: both are the safe direction, so
        # this runs whether ln2 is armed or not.
        if st.get("auto_open") != 0:
            payload = {"enabled": False}
            if self._bus.publish_command(f"{prefix}/auto_open", payload):
                published.append({"topic": f"{prefix}/auto_open", "payload": payload})
        payload = {"state": 0}
        ok = self._bus.publish_command(f"{prefix}/state", payload)
        if ok:
            published.append({"topic": f"{prefix}/state", "payload": payload})
        minutes = t.get("max_open_minutes")
        open_min = (now - t["opened_ts"]) / 60.0
        if attempt == 1:
            detail = (f"LN2 {vessel}: auto-closed after {open_min:.1f} min (the AI opened it "
                      f"{t['opened_utc']}; max_open_minutes {minutes})"
                      + ("" if ok else " — PUBLISH FAILED, retrying"))
            log.warning(detail)
            if self._audit is not None:
                self._audit.record("auto_close", detail, published=published,
                                   vessel=vessel)
            self._arms.disarm("ln2", f"LN2 {vessel} was still open at its "
                                     f"{minutes} min limit and was closed by the service",
                              auto=True, restorable=False)
        else:
            log.warning("LN2 %s: still open %.1f min after the AI opened it — close re-sent "
                        "(attempt %d)%s", vessel, open_min, attempt,
                        "" if ok else ", publish FAILED")
            if attempt in (3, 10) and self._audit is not None:
                self._audit.record("auto_close", f"LN2 {vessel}: still open after "
                                   f"{attempt} close attempts — check the valve",
                                   published=published, vessel=vessel)


# ──────────────────────────────────────────────────────────────────────────
# Heater ramps
# ──────────────────────────────────────────────────────────────────────────

class Ramps:
    """In-memory heater ramps, stepped by a thread through ``stepper``.

    ``stepper(zone, entry) -> (outcome, detail)`` is ``Actions.ramp_step``;
    outcome is ``"stepped"`` (it called :meth:`update`), ``"busy"`` (try again
    next tick), ``"done"`` (target reached) or ``"stop"`` (detail = why).
    """

    def __init__(self, arms: ArmState, audit=None, *, clock: Callable[[], float] = time.time,
                 interval_s: float = 10.0, on_change: Optional[Callable[[], None]] = None):
        self._arms = arms
        self._audit = audit
        self._clock = clock
        self.interval_s = float(interval_s)
        self._lock = threading.Lock()
        self._entries: Dict[str, dict] = {}
        self._next_id = 1
        self._stepper: Optional[Callable[[str, dict], Tuple[str, Any]]] = None
        self._on_change = on_change
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        arms.add_listener(self._on_arm_change)

    def set_stepper(self, fn: Callable[[str, dict], Tuple[str, Any]]) -> None:
        self._stepper = fn

    def set_on_change(self, fn: Optional[Callable[[], None]]) -> None:
        self._on_change = fn

    # thread --------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="aicontrol-ramps", daemon=True)
        self._thread.start()

    def stop_thread(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.tick()
            except Exception:
                log.exception("Ramp tick failed")

    # entries -------------------------------------------------------------

    def start_ramp(self, zone: str, target_k: float, rate_k_per_min: float, reason: str,
                   start_expr: str, current_k: float) -> dict:
        now = self._clock()
        with self._lock:
            entry = {"id": self._next_id, "zone": zone, "target_k": float(target_k),
                     "rate_k_per_min": float(rate_k_per_min), "reason": reason,
                     "started_ts": now, "started_utc": utc_iso(now), "start_expr": start_expr,
                     "start_k": float(current_k), "current_k": float(current_k),
                     "last_written_k": None, "last_step_ts": None, "steps": 0}
            self._next_id += 1
            replaced = self._entries.get(zone)
            self._entries[zone] = entry
        if replaced:
            log.info("Ramp %s replaced by a new one", zone)
        self._changed()
        return dict(entry)

    def is_active(self, zone: str, ramp_id: Optional[int] = None) -> bool:
        with self._lock:
            e = self._entries.get(zone)
            return e is not None and (ramp_id is None or e["id"] == ramp_id)

    def get(self, zone: str) -> Optional[dict]:
        with self._lock:
            e = self._entries.get(zone)
            return dict(e) if e else None

    def update(self, zone: str, ramp_id: int, **fields: Any) -> None:
        with self._lock:
            e = self._entries.get(zone)
            if e is not None and e["id"] == ramp_id:
                e.update(fields)
        self._changed()

    def active_zones(self) -> List[str]:
        with self._lock:
            return list(self._entries)

    def status(self) -> List[dict]:
        """``[{zone, target_k, rate_k_per_min, current_k, started_utc, steps, reason,
        paused}]`` (paused: a short gap in the DAQ's grant, the ramp waits)."""
        with self._lock:
            entries = list(self._entries.values())
        paused = self._arms.paused("heaters")
        return [{"zone": e["zone"], "target_k": e["target_k"],
                 "rate_k_per_min": e["rate_k_per_min"], "current_k": e["current_k"],
                 "started_utc": e["started_utc"], "steps": e["steps"], "reason": e["reason"],
                 "paused": paused}
                for e in entries]

    def stop(self, zones: Optional[List[str]], reason: str, *, audit: bool = True,
             kind: str = "ramp") -> List[str]:
        """Stop the ramps of ``zones`` (None = all); returns the zones stopped."""
        with self._lock:
            wanted = list(self._entries) if zones is None else zones
            names = [z for z in wanted if z in self._entries]
            stopped = {z: self._entries.pop(z) for z in names}
        for z, e in stopped.items():
            detail = (f"ramp {z} → {e['target_k']:g} K stopped at {e['current_k']:g} K after "
                      f"{e['steps']} step(s): {reason}")
            log.warning("%s", log_text(detail, 500))    # the reason may be the AI's words
            if audit and self._audit is not None:
                self._audit.record(kind, detail, zone=z)
        if stopped:
            self._changed()
        return list(stopped)

    def _finish(self, zone: str, ramp_id: int, detail: str) -> None:
        with self._lock:
            e = self._entries.get(zone)
            if e is None or e["id"] != ramp_id:
                return
            self._entries.pop(zone)
        text = f"ramp {zone} reached {e['target_k']:g} K after {e['steps']} step(s)"
        log.info(text)
        if self._audit is not None:
            self._audit.record("ramp", text + (f" ({detail})" if detail else ""), zone=zone)
        self._changed()

    def _on_arm_change(self, group: str, armed: bool, reason: Optional[str]) -> None:
        if group == "heaters" and not armed:
            self.stop(None, f"heaters disarmed ({reason})")

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                log.exception("Error in ramp change callback")

    # stepping ------------------------------------------------------------

    def tick(self) -> None:
        stepper = self._stepper
        if stepper is None:
            return
        for zone in self.active_zones():
            entry = self.get(zone)
            if entry is None:
                continue
            try:
                outcome, detail = stepper(zone, entry)
            except Exception as e:                   # never leave a ramp running blind
                log.exception("Ramp step for %s failed", zone)
                outcome, detail = "stop", f"internal error: {e}"
            if outcome == "stop":
                with self._lock:
                    still = self._entries.get(zone, {}).get("id") == entry["id"]
                if still:
                    self.stop([zone], str(detail))
            elif outcome == "done":
                self._finish(zone, entry["id"], str(detail or ""))
