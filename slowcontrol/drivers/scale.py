"""
LN₂ supply dewar scale — a Global Industrial platform scale, read over RS-232.

The scale's indicator has an RS-232 port, on the Pi through a Prolific PL2303
USB-serial cable (067b:23a3).  It sends nothing by itself: the host asks with
a single ``W`` (no terminator) and the indicator answers within ~0.2 s with
one of two frames, 9600 8N1:

    STX "0213.4" CR        a stable weight, in the unit the indicator is set to
    STX "?" <status> CR    no weight to give; <status> is a bit field

That is the Toledo / "8217" POS-scale protocol, not the "W<CR>" protocol in
the manuals Global Industrial publishes for its other indicators (those
answer "W<CR>" with LF … ETX frames; this one answers anything but a bare
"W" with ``STX ? `` CR``).  Seen on the real scale on 2026-12-21:

    W      →  STX 0213.4 CR    (213.4 on the display, steady)
    W      →  STX ?a CR        status 0x61: bit 0 set — the scale in motion
    W CR, P CR, CR, ENQ, SI …  →  STX ?` CR   status 0x60: nothing set

Bits 5 and 6 of the status byte are always set.  Bit 0 is "in motion" in
every description of the protocol found; bits 1-3 differ between them (over
capacity / at zero / under zero / RAM error) and have not been seen set on
this scale, so they are passed on as the raw byte and not interpreted.

The frames carry no unit: ``scale.unit`` in config.yaml says what the
indicator is set to, and must be changed if someone switches it with the
indicator's unit key.  (If a frame ever does end in "kg" or "lb", that is
used instead and a mismatch with the config is reported.)

Only ``W`` is ever sent.  The indicator also takes single-letter commands
that zero it, tare it, change its unit or switch it off; none of those
letters is in this file.

What is published
─────────────────
The scale is asked once a second.  Each stable answer is a sample; each
minute (on the minute, wall clock) the median of that minute's stable
samples is published — so somebody standing on the platform for part of a
minute moves nothing — together with the operator's tare and the LN₂ mass,
gross − tare, each in kg and lb:

    xsphere/sensors/scale/{name}   {"gross_kg", "gross_lb", "tare_kg", "tare_lb",
                                    "ln_kg", "ln_lb", "samples", "unstable", …}

That once-a-minute message is the only thing Telegraf stores.  A minute with
fewer than ``scale.min_samples`` stable answers (somebody on the scale most
of the minute, the dewar being rolled on) carries no gross / LN mass, only
the tare and the counts.  A minute in which the scale never answered
publishes nothing.

    xsphere/status/scale/{name}    (retained, every poll) link state, the live
                                   reading, the tare and how it was entered,
                                   the last tare command's result, the last
                                   minute's numbers

The tare
────────
The dewar's own tare weight, printed on it in kg or lb.  The procedure is: zero
the scale with nothing on it (at the indicator), roll the dewar on, enter the
dewar's tare.  It is set with

    xsphere/commands/scale/{name}/tare   {"value": 117.5, "unit": "kg"}   (or "lb")

from the Control page, or through the web panel's /api/cmd from anywhere else
(the DAQ).  The unit is required — the whole point is that dewars are
labelled in either.  It is kept in slowcontrol/scale_state.json, so a restart
keeps it, and stays until the next one is entered.

Which USB port
──────────────
None is configured (``scale.port: auto``).  The driver asks each PL2303 adapter
on the Pi (``scale.usb_id``) for a weight and stays with the one that answers
with a scale frame.  An adapter that answers something else is left alone
until it is re-plugged; one that stays silent (the indicator switched off) is
tried again later.  CH340 boards (level probe, gas cart) and the turbo pumps'
ttyACM ports are never opened.  Ports are opened with an exclusive lock, like
the level probe's, so tools/serial_capture.py cannot share one.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import statistics
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from slowcontrol.core.mqtt import command_topic
from slowcontrol.drivers import usbserial
from slowcontrol.drivers.base import SensorDriver

log = logging.getLogger(__name__)

KG_PER_LB = 0.45359237          # exact, by definition
UNITS = ("kg", "lb")
_UNIT_ALIASES = {"kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg",
                 "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb"}

REQUEST = b"W"                  # the only thing ever written to the scale
STX, CR = b"\x02", b"\r"
MOTION_BIT = 0x01

_WEIGHT_RE = re.compile(r"^\s*([-+]?)\s*(\d+(?:\.\d*)?|\.\d+)\s*([A-Za-z]{2,3})?\s*$")

SEARCH_INTERVAL_S = 2.0         # between looks for the scale while it has not been found
REOPEN_INTERVAL_S = 5.0         # between attempts to open a configured port that is not there
RETRY_S = 30.0                  # before a silent or busy adapter is asked again
MAX_STRANGE = 3                 # this many answers that are not scale frames ⇒ something else
_FOREVER = float("inf")


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

class Frame:
    """One answer from the indicator."""

    __slots__ = ("weight", "unit", "status")

    def __init__(self, weight: Optional[float] = None, unit: str = "",
                 status: Optional[int] = None):
        self.weight = weight        # a stable weight, in `unit` or the configured one
        self.unit = unit            # "" unless the frame named one
        self.status = status        # the status byte of a "?" frame

    @property
    def motion(self) -> bool:
        return self.status is not None and bool(self.status & MOTION_BIT)

    def __repr__(self) -> str:
        if self.weight is not None:
            return f"Frame({self.weight}{self.unit})"
        return f"Frame(?{self.status:#04x})" if self.status is not None else "Frame()"


def parse_frame(raw: bytes) -> Optional[Frame]:
    """A Frame from the bytes of one answer, STX … CR included, or None if
    they are not one (noise, a torn frame, some other device)."""
    start = raw.rfind(STX)
    if start < 0 or not raw.endswith(CR):
        return None
    body = raw[start + 1:-1]
    if body.startswith(b"?"):
        if len(body) != 2:
            return None
        return Frame(status=body[1])
    try:
        text = body.decode("ascii")
    except UnicodeDecodeError:
        return None
    m = _WEIGHT_RE.match(text)
    if m is None:
        return None
    unit = ""
    if m.group(3):
        unit = _UNIT_ALIASES.get(m.group(3).lower(), "")
        if not unit:
            return None
    value = float(m.group(2))
    return Frame(weight=-value if m.group(1) == "-" else value, unit=unit)


def to_kg(value: float, unit: str) -> float:
    return value * KG_PER_LB if unit == "lb" else value


def to_lb(value: float, unit: str) -> float:
    return value / KG_PER_LB if unit == "kg" else value


def normalise_unit(unit) -> str:
    """'kg' or 'lb' for anything that plainly means one of them, else ''."""
    return _UNIT_ALIASES.get(str(unit).strip().lower(), "") if unit is not None else ""


def _utc(epoch: Optional[float] = None) -> str:
    t = datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _r(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(x, 3)


def _open_serial(port: str, baud: int, timeout_s: float):
    import serial       # deferred so the tests need no pyserial
    return serial.Serial(port, baud, timeout=timeout_s, exclusive=True)


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

class ScaleDriver(SensorDriver):
    NAME = "scale"

    def __init__(self, config, mqtt,
                 open_link: Optional[Callable[[str], object]] = None,
                 list_ports: Optional[Callable[[], List[str]]] = None,
                 plugged_in_at: Callable[[str], int] = usbserial.plugged_in_at,
                 describe: Callable[[str], str] = usbserial.describe,
                 state_path: Optional[str] = None):
        super().__init__(config, mqtt)
        self._cfg = config.scale
        self._name = self._cfg.name
        self._unit = normalise_unit(self._cfg.unit)
        self._auto = self._cfg.port.strip().lower() == "auto"
        self._open_link = open_link or (
            lambda port: _open_serial(port, self._cfg.baud_rate, self._cfg.timeout_s))
        self._list_ports = list_ports or (lambda: usbserial.adapters(self._cfg.usb_id))
        self._plugged_in_at = plugged_in_at
        self._describe = describe
        self._state_path = state_path or os.path.normpath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "scale_state.json"))

        # The link (poll thread only)
        self._link = None
        self._port = ""
        self._identified = False
        self._opened_ts = 0.0
        self._strange = 0
        self._last_good = ""
        self._passed_over: Dict[str, Tuple[int, float]] = {}
        self._next_open_ts = 0.0
        self._last_answer_ts: Optional[float] = None    # monotonic
        self._error = "" if self._unit else (
            f"scale.unit is {self._cfg.unit!r} in config.yaml — it must be kg or lb; "
            "no weights are published until it is")
        self._logged_error = ""
        self._unit_note = ""

        # The live reading
        self._reading: Optional[float] = None           # stable weight, indicator unit
        self._status_byte: Optional[int] = None

        # The minute being collected (wall-clock window index), and the last one
        self._win: Optional[int] = None
        self._samples: List[float] = []
        self._unstable = 0
        self._last_minute: Optional[dict] = None

        # The tare — set from the MQTT thread, read from the poll thread
        self._lock = threading.Lock()
        self._tare_value: Optional[float] = None        # as entered
        self._tare_unit = ""                            # … in this unit
        self._tare_utc = ""
        self._last_tare: Optional[dict] = None          # the last command's result
        self._load_state()

    @property
    def poll_interval(self) -> float:
        return self._cfg.poll_interval_s

    # ------------------------------------------------------------------
    # SensorDriver interface
    # ------------------------------------------------------------------

    def connect(self) -> None:
        # Never raises: a scale that is unplugged or off at start-up is picked
        # up by poll() when it appears, instead of disabling the driver.
        self._mqtt.subscribe(command_topic("scale", self._name, "tare"), self._on_tare)
        self._publish_status()

    def disconnect(self) -> None:
        self._close()
        self._error = "service stopped"
        self._reading = None
        self._publish_status()

    def poll(self) -> None:
        # Close the minute first, so a reading taken just after the minute
        # turns counts in the new one.
        self._roll_window(time.time())
        if self._unit:                  # else the config error stands and nothing is opened
            if self._link is None and time.monotonic() >= self._next_open_ts:
                self._try_open()
            if self._link is not None:
                self._ask()
        self._publish_status()

    # ------------------------------------------------------------------
    # Finding and opening the port
    # ------------------------------------------------------------------

    def _try_open(self) -> None:
        now = time.monotonic()
        if not self._auto:
            self._open(self._cfg.port, now, identified=True)
            return
        present = self._list_ports()
        for port in list(self._passed_over):            # re-plugged or gone: forget
            if port not in present or self._plugged_in_at(port) != self._passed_over[port][0]:
                del self._passed_over[port]
        todo = sorted((p for p in present
                       if p not in self._passed_over or now >= self._passed_over[p][1]),
                      key=lambda p: p != self._last_good)
        for port in todo:
            if self._open(port, now, identified=False):
                return
        self._next_open_ts = now + SEARCH_INTERVAL_S
        if not present:
            self._set_error(f"no USB-serial adapter ({self._cfg.usb_id}) is plugged in")
        elif not todo:
            self._set_error(f"no scale answered on the {len(present)} USB-serial adapter(s) "
                            f"({self._cfg.usb_id}) — is the indicator switched on? still looking")

    def _open(self, port: str, now: float, identified: bool) -> bool:
        try:
            link = self._open_link(port)
        except Exception as exc:
            if self._auto:
                self._passed_over[port] = (self._plugged_in_at(port), now + RETRY_S)
                log.debug("[scale] cannot open %s: %s", port, exc)
            else:
                self._set_error(str(exc), f"cannot open {port}")
                self._next_open_ts = now + REOPEN_INTERVAL_S
            return False
        self._link, self._port = link, port
        self._opened_ts = now
        self._strange = 0
        self._identified = identified
        if identified:
            self._clear_error()
            log.info("[scale] reading %s at %d baud", port, self._cfg.baud_rate)
        else:
            self._error = f"looking for the scale — asking {self._describe(port)}"
        return True

    def _pass_over(self, why: str, retry_at: float) -> None:
        port = self._port
        level = logging.DEBUG if port in self._passed_over else logging.INFO
        log.log(level, "[scale] %s is not the scale: %s", self._describe(port), why)
        self._passed_over[port] = (self._plugged_in_at(port), retry_at)
        self._close()
        self._next_open_ts = 0.0                        # straight on to the next candidate

    def _close(self) -> None:
        if self._link is not None:
            try:
                self._link.close()
            except Exception:
                pass
        self._link = None
        self._port = ""
        self._identified = False
        self._reading = None
        self._status_byte = None

    def _lost(self, exc: Exception) -> None:
        log.warning("[scale] lost %s: %s", self._describe(self._port), exc)
        self._close()
        self._set_error(f"link failed: {exc}")
        self._next_open_ts = time.monotonic() + (
            SEARCH_INTERVAL_S if self._auto else REOPEN_INTERVAL_S)

    def _set_error(self, text: str, log_as: str = "") -> None:
        if text != self._logged_error:                  # once, not on every retry
            log.warning("[scale] %s", f"{log_as}: {text}" if log_as else text)
            self._logged_error = text
        self._error = text

    def _clear_error(self) -> None:
        self._error = self._logged_error = ""

    # ------------------------------------------------------------------
    # Asking for a weight
    # ------------------------------------------------------------------

    def _exchange(self) -> bytes:
        """Send one request and collect the answer: up to CR, or whatever has
        come when timeout_s runs out."""
        link = self._link
        reset = getattr(link, "reset_input_buffer", None)
        if reset is not None:
            reset()
        link.write(REQUEST)
        deadline = time.monotonic() + self._cfg.timeout_s
        buf = b""
        while not buf.endswith(CR) and len(buf) < 64:
            chunk = link.read(max(1, getattr(link, "in_waiting", 0) or 1))
            if chunk:
                buf += chunk
            elif time.monotonic() >= deadline:
                break
        return buf

    def _ask(self) -> None:
        now = time.monotonic()
        try:
            raw = self._exchange()
        except Exception as exc:                        # unplugged: SerialException / OSError
            self._lost(exc)
            return
        frame = parse_frame(raw) if raw else None

        if frame is None:
            self._reading = None
            if raw:
                self._strange += 1
                log.debug("[scale] not a scale frame: %r", raw[:40])
            if not self._identified:
                if self._strange >= MAX_STRANGE:
                    self._pass_over(f"it answers something else ({raw[:24]!r})", _FOREVER)
                elif now - self._opened_ts > self._cfg.identify_s:
                    self._pass_over("no answer", now + RETRY_S)
            elif (self._last_answer_ts is None
                  or now - self._last_answer_ts > self._cfg.stale_s):
                self._set_error(f"the scale on {self._describe(self._port)} does not answer — "
                                "is the indicator switched on?")
            return

        if not self._identified:
            self._identified = True
            self._last_good = self._port
            log.info("[scale] found the scale on %s", self._describe(self._port))
        self._strange = 0
        self._last_answer_ts = now
        self._clear_error()

        if frame.weight is None:                        # "?" frame: in motion, or no weight
            self._reading = None
            self._status_byte = frame.status
            self._unstable += 1
            return
        if frame.unit and frame.unit != self._unit:
            note = (f"the indicator says {frame.unit} but scale.unit is {self._unit} — "
                    f"using {frame.unit}")
            if note != self._unit_note:
                log.warning("[scale] %s", note)
            self._unit_note = note
            weight = to_lb(frame.weight, frame.unit) if self._unit == "lb" \
                else to_kg(frame.weight, frame.unit)
        else:
            self._unit_note = ""
            weight = frame.weight
        self._reading = weight
        self._status_byte = None
        self._samples.append(weight)

    # ------------------------------------------------------------------
    # The one-minute median
    # ------------------------------------------------------------------

    def _roll_window(self, now_wall: float) -> None:
        win = int(now_wall // self._cfg.window_s)
        if self._win is None:
            self._win = win
            return
        if win == self._win:
            return
        end = (self._win + 1) * self._cfg.window_s
        samples, unstable = self._samples, self._unstable
        self._win, self._samples, self._unstable = win, [], 0
        if not samples and not unstable:
            return                                      # the scale never answered
        self._publish_minute(samples, unstable, end)

    def _publish_minute(self, samples: List[float], unstable: int, end: float) -> None:
        tare_kg, tare_lb = self.tare()
        point: dict = {"samples": len(samples), "unstable": unstable,
                       "window_s": self._cfg.window_s, "window_end_utc": _utc(end)}
        if tare_kg is not None:
            point["tare_kg"], point["tare_lb"] = _r(tare_kg), _r(tare_lb)
        if len(samples) >= self._cfg.min_samples:
            gross = statistics.median(samples)
            gross_kg, gross_lb = to_kg(gross, self._unit), to_lb(gross, self._unit)
            point["gross_kg"], point["gross_lb"] = _r(gross_kg), _r(gross_lb)
            if tare_kg is not None:
                point["ln_kg"], point["ln_lb"] = _r(gross_kg - tare_kg), _r(gross_lb - tare_lb)
        else:
            log.info("[scale] minute to %s: %d stable reading(s) of %d needed — "
                     "no mass recorded", _utc(end), len(samples), self._cfg.min_samples)
        self._last_minute = point
        self._mqtt.publish_sensor("scale", self._name, payload=point)

    # ------------------------------------------------------------------
    # The tare
    # ------------------------------------------------------------------

    def tare(self) -> Tuple[Optional[float], Optional[float]]:
        """(kg, lb) of the tare now set, or (None, None)."""
        with self._lock:
            if self._tare_value is None:
                return None, None
            return (to_kg(self._tare_value, self._tare_unit),
                    to_lb(self._tare_value, self._tare_unit))

    def _on_tare(self, topic: str, payload) -> None:
        """xsphere/commands/scale/{name}/tare  → {"value": X, "unit": "kg" | "lb"}"""
        def refuse(why: str) -> None:
            log.warning("[scale] tare refused: %s (payload %r)", why, payload)
            with self._lock:
                self._last_tare = {"ok": False, "text": why, "utc": _utc()}
            self._publish_status()

        if not isinstance(payload, dict):
            return refuse("expected {\"value\": <number>, \"unit\": \"kg\" or \"lb\"}")
        unit = normalise_unit(payload.get("unit"))
        if not unit:
            return refuse(f"unit must be kg or lb, got {payload.get('unit')!r}")
        raw = payload.get("value")
        if isinstance(raw, bool) or raw is None or raw == "":
            return refuse(f"value must be a number, got {raw!r}")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return refuse(f"value must be a number, got {raw!r}")
        if not math.isfinite(value) or value < 0:
            return refuse(f"value must be a finite number ≥ 0, got {raw!r}")
        if to_kg(value, unit) > self._cfg.max_tare_kg:
            return refuse(f"{value:g} {unit} is more than the {self._cfg.max_tare_kg:g} kg "
                          "allowed (scale.max_tare_kg)")
        with self._lock:
            self._tare_value, self._tare_unit, self._tare_utc = value, unit, _utc()
            self._last_tare = {"ok": True, "text": f"tare set to {value:g} {unit}",
                               "utc": self._tare_utc}
        log.info("[scale] tare set to %g %s (%.3f kg)", value, unit, to_kg(value, unit))
        self._save_state()
        self._publish_status()

    def _load_state(self) -> None:
        try:
            with open(self._state_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            value, unit = raw.get("tare_value"), normalise_unit(raw.get("tare_unit"))
            if value is None:
                return
            value = float(value)
            if not unit or not math.isfinite(value) or value < 0:
                raise ValueError(f"tare {raw.get('tare_value')!r} {raw.get('tare_unit')!r}")
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            log.warning("[scale] cannot use %s (%s) — no tare set", self._state_path, exc)
            return
        self._tare_value, self._tare_unit = value, unit
        self._tare_utc = str(raw.get("tare_set_utc") or "")
        log.info("[scale] tare %g %s (set %s) from %s", value, unit,
                 self._tare_utc or "?", self._state_path)

    def _save_state(self) -> None:
        with self._lock:
            state = {"tare_value": self._tare_value, "tare_unit": self._tare_unit,
                     "tare_set_utc": self._tare_utc}
        tmp = self._state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
                fh.write("\n")
            os.replace(tmp, self._state_path)
        except OSError as exc:
            log.warning("[scale] cannot keep the tare in %s: %s", self._state_path, exc)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def _publish_status(self) -> None:
        now = time.monotonic()
        connected = (self._link is not None and self._identified
                     and self._last_answer_ts is not None
                     and now - self._last_answer_ts <= self._cfg.stale_s)
        reading = self._reading if connected else None
        tare_kg, tare_lb = self.tare()
        with self._lock:
            tare_value, tare_unit, tare_utc = self._tare_value, self._tare_unit, self._tare_utc
            last_tare = self._last_tare
        status = {
            "connected": connected,
            "port": self._describe(self._port) if self._link is not None and self._identified else "",
            "error": self._error,
            "note": self._unit_note,
            "unit": self._unit or str(self._cfg.unit),
            # The live reading — one answer, not the median; null while the
            # scale is in motion or not answering.
            "stable": (reading is not None) if connected else None,
            "reading": reading,
            "reading_kg": _r(to_kg(reading, self._unit)) if reading is not None else None,
            "reading_lb": _r(to_lb(reading, self._unit)) if reading is not None else None,
            "status_byte": self._status_byte if connected else None,
            "motion": bool(connected and self._status_byte is not None
                           and self._status_byte & MOTION_BIT),
            "tare_kg": _r(tare_kg),
            "tare_lb": _r(tare_lb),
            "tare_value": tare_value,
            "tare_unit": tare_unit,
            "tare_set_utc": tare_utc,
            "last_tare": last_tare,
            # The minute being collected, and the last one published.
            "window_s": self._cfg.window_s,
            "min_samples": self._cfg.min_samples,
            "window_samples": len(self._samples),
            "window_unstable": self._unstable,
            "last_minute": self._last_minute,
        }
        self._mqtt.publish_status("scale", self._name, payload=status)
