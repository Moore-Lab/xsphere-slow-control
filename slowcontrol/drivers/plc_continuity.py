"""
PLC state continuity — a restart of the Pi, of the slow-control service or of
the PLC must not change what the cryostat is doing.

PlcDriver (drivers/plc.py) uses three pieces from here; docs/plc-continuity.md
tells the whole story and specifies the ladder rungs that go with them.

  The journal    slowcontrol/plc_state.json.  The operator's intent that only
                 the service holds (each PID's setpoint and PV expressions),
                 and a copy of the PLC settings that matter: PID gains, output
                 limits, mode command and sample time, the LN2 autofill
                 switches and the gas valves.  Rewritten whenever one of them
                 changes, read back on every start.

  The markers    one spare register per PLC memory class — DS4491, DF490,
                 C1990 — holding a value the service wrote.  Still there after
                 the PLC restarts: that memory kept its values, and the PLC's
                 settings are adopted.  Zero: it lost them, and the journal
                 fills them back in — only the ones that read zero, so a value
                 the PLC came back with (a new program's initial value, say)
                 is never overwritten.

  The heartbeat  DS4490, bumped every poll, and the settings the ladder's
                 watchdog rungs act on when it stops: what the heaters do and
                 whether the RTD4 backstop may fill the cryostat.

Everything here is plain data and decisions; all Modbus traffic stays in
PlcDriver.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Registers.  All in memory that read zero and is used nowhere on 2026-12-19
# (DS4480-4500, DF480-500, C1980-2000 were checked); keep them free.
# ---------------------------------------------------------------------------

# DS — 16-bit, read as one block DS4490..DS4497
DS_HEARTBEAT      = 4490   # Pi → ladder: 1..HEARTBEAT_MAX, +1 every poll
DS_MARKER         = 4491   # DS memory marker, MARKER_DS
DS_PI_LOSS_HEATER = 4492   # Pi → ladder: heaters when the Pi is silent (HEATER_MODES)
DS_WATCHDOG_S     = 4493   # Pi → ladder: heartbeat unchanged this long = Pi silent (s)
DS_BACKSTOP_MODE  = 4494   # Pi → ladder: when the RTD4 backstop may fill (BACKSTOP_MODES)
DS_LADDER_VERSION = 4495   # ladder → Pi: version of the watchdog rungs (0 = not installed)
DS_WATCHDOG_TRIPS = 4496   # ladder → Pi: Pi-silent episodes counted
DS_BACKSTOP_FILLS = 4497   # ladder → Pi: backstop fills counted
DS_FIRST, DS_COUNT = 4490, 8

# DF — 32-bit float, read as one block DF490..DF494
DF_MARKER           = 490  # DF memory marker, MARKER_DF
DF_BACKSTOP_OPEN_C  = 491  # open XV3 when RTD4 (DF1) rises above this (°C)
DF_BACKSTOP_CLOSE_C = 492  # … and close it when RTD4 falls below this (°C)
DF_BACKSTOP_MAX_S   = 493  # … or once it has been open this long (s)
DF_BACKSTOP_GAP_S   = 494  # at most one backstop fill per this many s
DF_FIRST, DF_COUNT = 490, 5

# C — control relays, read as one block C1990..C1991
C_MARKER    = 1990         # C memory marker, ON
C_PI_SILENT = 1991         # ladder → Pi: the watchdog has the Pi as silent now
C_FIRST, C_COUNT = 1990, 2

MARKER_DS = 23063          # 0x5A17
MARKER_DF = 1221.5         # exactly representable as a float
HEARTBEAT_MAX = 30000

HEATER_MODES   = {"off": 0, "plc_rtd": 1}
BACKSTOP_MODES = {"off": 0, "pi_silent": 1, "always": 2}

JOURNAL_VERSION = 1


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def marker_state(value: Any, magic: Any, written: bool) -> str:
    """One memory class's verdict from its marker register.

    "intact"   the marker holds what the service wrote: the PLC kept this memory
    "lost"     it does not, though the service has written it before
    "unset"    it does not, and the service never has (first contact)
    "unknown"  the register could not be read
    """
    if value is None:
        return "unknown"
    if isinstance(magic, bool):
        same = bool(value) is magic
    elif isinstance(magic, float):
        same = isinstance(value, (int, float)) and math.isfinite(value) and abs(value - magic) < 1e-3
    else:
        same = value == magic
    if same:
        return "intact"
    return "lost" if written else "unset"


def fills(current: Any, saved: Any) -> bool:
    """The restore rule: put back a value the PLC lost, never overwrite one it
    holds.  True when the PLC reads zero and the journal has a non-zero value."""
    if current is None or saved is None or isinstance(saved, bool):
        return False
    try:
        saved_f = float(saved)
    except (TypeError, ValueError):
        return False
    return math.isfinite(saved_f) and saved_f != 0.0 and current == 0


def constant_of(expr: str) -> Optional[float]:
    """The value of a setpoint expression that is just a number (what a plain
    setpoint command stores), else None."""
    try:
        v = float(str(expr).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _empty() -> Dict[str, Any]:
    return {
        "version": JOURNAL_VERSION,
        "saved_utc": None,
        # True once the markers have been written to this PLC: from then on a
        # zero marker means lost memory, not first contact.
        "markers_written": False,
        # zone → {setpoint_expr, pv_expr, mode_cmd, kp, ki, kd, co_lo, co_hi, sample_ms}
        "pid": {},
        # vessel → {auto_open, auto_close}
        "valve": {},
        # name → the DS151-153 register value (relay terms, as the PLC holds it)
        "pneumatic": {},
        # the ladder's counters, last seen
        "ladder": {},
        # {utc, lost, restored} — the last time the PLC came back without memory
        "last_restore": None,
    }


class Journal:
    """slowcontrol/plc_state.json: load, hold, save (atomically and durably)."""

    def __init__(self, path: str):
        self.path = path
        self.data: Dict[str, Any] = _empty()
        self.loaded = "not yet"         # "loaded" | "absent" | "unreadable: …"
        self.save_error: Optional[str] = None

    # -- reading -------------------------------------------------------------
    def load(self) -> None:
        try:
            with open(self.path) as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            self.loaded = "absent"
            return
        except (OSError, ValueError) as exc:
            self.loaded = f"unreadable: {exc}"
            log.error("[plc] %s is unreadable (%s) — starting without it; the PLC's "
                      "own state is adopted", self.path, exc)
            return
        if not isinstance(raw, dict) or raw.get("version") != JOURNAL_VERSION:
            self.loaded = f"unreadable: not a version-{JOURNAL_VERSION} journal"
            log.error("[plc] %s is not a version-%d journal — starting without it",
                      self.path, JOURNAL_VERSION)
            return
        data = _empty()
        for key in ("saved_utc", "markers_written", "last_restore"):
            if key in raw:
                data[key] = raw[key]
        for key in ("pid", "valve", "pneumatic", "ladder"):
            if isinstance(raw.get(key), dict):
                data[key] = {str(k): (dict(v) if isinstance(v, dict) else v)
                             for k, v in raw[key].items()}
        data["markers_written"] = bool(data["markers_written"])
        self.data = data
        self.loaded = "loaded"

    def pid(self, zone: str) -> Dict[str, Any]:
        return self.data["pid"].setdefault(zone, {})

    def valve(self, vessel: str) -> Dict[str, Any]:
        return self.data["valve"].setdefault(vessel, {})

    # -- writing -------------------------------------------------------------
    def set(self, section: Dict[str, Any], key: str, value: Any) -> bool:
        """section[key] = value; True if that changed anything."""
        if section.get(key, _MISSING) == value:
            return False
        section[key] = value
        return True

    def save(self) -> bool:
        self.data["saved_utc"] = utc_now()
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            _fsync_dir(os.path.dirname(os.path.abspath(self.path)))
        except OSError as exc:
            if self.save_error is None:
                log.error("[plc] cannot write %s: %s — a restart now would lose the "
                          "latest setpoints", self.path, exc)
            self.save_error = str(exc)
            return False
        if self.save_error is not None:
            log.info("[plc] %s is being written again", self.path)
        self.save_error = None
        return True


_MISSING = object()


def _fsync_dir(path: str) -> None:
    """Make a rename durable (Linux); a no-op where directories cannot be opened."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
