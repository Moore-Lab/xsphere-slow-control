"""
Instrument On/Off: the DAQ's signed grant, and signing a person in with their
DAQ account (xsphere-daq ``docs/instrument.md``, "The slow-control side: the
contract").

**The grant.**  The DAQ panel publishes one signed document,
``GET <daq>/instrument/api/grant``::

    {"v": 1, "issuer": "xsphere-daq", "seq": 7, "issued_ts": 1797753600.0,
     "issued_utc": "...", "valid_s": 60.0, "on": true, "since_utc": "...",
     "by": "Test Person", "slow": {"heaters": true, "ln2": true, ...},
     "daq": {...}, "sig": "<hex>"}

    sig = HMAC-SHA256(key = the shared secret file's text, stripped, as ASCII
                      (not hex-decoded),
                      msg = json.dumps(grant without "sig", sort_keys=True,
                                       separators=(",", ":"), ensure_ascii=True))

:class:`GrantState` polls it (every ``grant_poll_s``) and trusts a grant only
when the signature is good (constant-time compare), its fields have their exact
JSON types, ``0 < valid_s <= MAX_VALID_S``, ``|pi_clock - issued_ts| <=
valid_s``, and its ``seq`` is not lower than the last accepted one (at an equal
``seq`` an older ``issued_ts`` is a replay and is ignored).  The floor is kept
in memory: after a restart, the first trusted grant sets it again, and a
replay is still bounded by ``valid_s`` around the grant's own issue time.

A group G is granted while a grant was trusted within its ``valid_s``, ``on``
is true and ``slow[G] is True``; a group the grant does not name is off.
:mod:`aicontrol.arms` turns that, plus its own suspensions, into "in force".
Up to ``grant_grace_s`` without a trusted grant only refuses writes and pauses
ramps; past it, AI control is torn down (ramps stop).  Nothing here ever moves
hardware.

**Signing a person in** (:func:`verify_handoff`).  The Control page sends the
browser to ``<daq>/instrument/handoff?to=<return URL>``; the DAQ signs the
person in and redirects to ``<return URL>?xsphere_token=<b64url(claims)>.
<b64url(mac)>`` with ``mac = HMAC-SHA256(secret, claims_bytes)`` and claims
``{"v": 1, "typ": "person", "sub", "name", "aud": "xsphere-slow-control",
"iat", "exp": iat + 120, "nonce"}``.  The MAC is checked over the received
bytes; then the claims, ``aud``, the time and an unused nonce.  The Pi never
sees a password.  :class:`Sessions` then holds a cookie session of its own.

**The secret** (:class:`SecretFile`) is read as the DAQ reads it (UTF-8 with
an optional BOM, stripped, at least 32 ASCII characters) and re-read when the
file changes.  On POSIX a file the group or others can read is refused, as
ssh refuses such a key.  Neither the secret nor its path is ever put in the
status, an audit entry or a tool result; only the start-up log names the path.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import math
import os
import re
import secrets
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .arms import GROUP_LABELS, GROUPS, default_mono, log_text, utc_iso

log = logging.getLogger(__name__)

ISSUER = "xsphere-daq"
HANDOFF_AUD = "xsphere-slow-control"
#: The cookie that carries a DAQ sign-in on the Pi.
SESSION_COOKIE = "xsphere_ai_session"

#: A grant whose valid_s is above this is refused: a signed grant must not be
#: able to stay trusted for long after the DAQ stopped vouching for it.
MAX_VALID_S = 300.0
GRANT_MAX_BYTES = 64 * 1024
GRANT_TIMEOUT_S = 5.0
MIN_SECRET_CHARS = 32
#: The same problem with the grant goes into the audit at most this often.
PROBLEM_AUDIT_EVERY_S = 600.0
PROBLEM_LOG_EVERY_S = 60.0

HANDOFF_MAX_LIFETIME_S = 300.0      # the DAQ issues 120 s
HANDOFF_FUTURE_SKEW_S = 60.0        # an iat further ahead than this is refused
HANDOFF_MAX_CHARS = 8192
MAX_NONCES = 10000
MAX_SESSIONS = 64

#: The AI groups as the DAQ's Instrument page shows them
#: (GET /api/v1/instrument/groups): key → (label, what it lets the AI do).
GROUP_INFO: Dict[str, Tuple[str, str]] = {
    "heaters": (GROUP_LABELS["heaters"],
                "PID setpoints and ramps, the PID's PV sensor, and the NGE heater supply "
                "(volts, amps, on/off), inside the Pi's rails"),
    "ln2": (GROUP_LABELS["ln2"],
            "open and close the LN2 fill valves (XV3 cryostat, XV2 primary Xe, XV1 ballast) "
            "and set their auto-open / auto-close, inside the Pi's rails"),
    "pneumatic": (GROUP_LABELS["pneumatic"],
                  "open and close the ballast, pump and bottle gas valves, inside the Pi's "
                  "rails; also needs the pneumatic enable on the Pi's Control page"),
    "turbo": (GROUP_LABELS["turbo"],
              "start, stop or hand back to its stand the GHS and outer turbo pumps, inside the "
              "Pi's rails; also needs turbo control enabled on the Pi's Control page"),
}
assert tuple(GROUP_INFO) == GROUPS


def group_label(group: str) -> str:
    return GROUP_INFO.get(group, (group, ""))[0]


def groups_document() -> dict:
    """``{"groups": [{"key", "label", "what"}, ...]}`` — every AI group."""
    return {"groups": [{"key": g, "label": GROUP_INFO[g][0], "what": GROUP_INFO[g][1]}
                       for g in GROUPS]}


# ──────────────────────────────────────────────────────────────────────────
# Signatures
# ──────────────────────────────────────────────────────────────────────────

def canonical(obj: Any) -> bytes:
    """The bytes the DAQ signs: sorted keys, no spaces, ASCII only."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def grant_signature(body: dict, secret: bytes) -> str:
    """Hex HMAC-SHA256 of a grant without its ``sig`` (what the DAQ sends)."""
    return hmac.new(secret, canonical(body), hashlib.sha256).hexdigest()


def _is_num(x: Any) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(float(x))
    except OverflowError:
        return False


def _is_int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


_HEX64_RE = re.compile(r"[0-9a-f]{64}")


class GrantError(ValueError):
    """A grant that is not trusted.  ``kind``: malformed | forged | stale |
    old_seq | replay | secret | fetch."""

    def __init__(self, kind: str, text: str):
        super().__init__(text)
        self.kind = kind
        self.text = text


def check_grant(doc: Any, secret: bytes, *, now: float,
                floor: Optional[Tuple[int, float]] = None) -> dict:
    """The trusted grant (a copy without ``sig``), or :class:`GrantError`.

    ``floor`` is ``(seq, issued_ts)`` of the last accepted grant.  The
    signature is checked before anything else is read from the document.
    """
    if not isinstance(doc, dict):
        raise GrantError("malformed", "the grant is not a JSON object")
    sig = doc.get("sig")
    if not isinstance(sig, str) or not _HEX64_RE.fullmatch(sig):
        raise GrantError("malformed", "the grant has no well-formed signature")
    body = {k: v for k, v in doc.items() if k != "sig"}
    try:
        want = grant_signature(body, secret)
    except (TypeError, ValueError) as e:
        raise GrantError("malformed", f"the grant cannot be serialised: {e}") from None
    if not hmac.compare_digest(want.encode("ascii"), sig.encode("ascii")):
        raise GrantError("forged", "the grant's signature does not match the shared secret "
                                   "(forged, or the Pi's secret is not the DAQ's)")
    # Signed by the DAQ: now its shape.
    problems = []
    if not _is_int(body.get("v")) or body.get("v") != 1:
        problems.append(f"v must be 1 (got {body.get('v')!r})")
    if body.get("issuer") != ISSUER:
        problems.append(f"issuer must be {ISSUER!r}")
    seq = body.get("seq")
    if not _is_int(seq) or seq < 0:
        problems.append("seq must be a non-negative integer")
    issued = body.get("issued_ts")
    if not _is_num(issued):
        problems.append("issued_ts must be a number")
    valid = body.get("valid_s")
    if not _is_num(valid) or not 0 < float(valid) <= MAX_VALID_S:
        problems.append(f"valid_s must be a number above 0 and at most {MAX_VALID_S:g} s "
                        f"(got {valid!r})")
    if not isinstance(body.get("on"), bool):
        problems.append("on must be true or false")
    slow = body.get("slow")
    if not isinstance(slow, dict) or not all(isinstance(k, str) and isinstance(v, bool)
                                             for k, v in slow.items()):
        problems.append("slow must map group names to true / false")
    for k in ("by", "since_utc", "issued_utc"):
        if body.get(k) is not None and not isinstance(body.get(k), str):
            problems.append(f"{k} must be a string or null")
    if problems:
        raise GrantError("malformed", "the grant is signed but malformed: " + "; ".join(problems))
    skew = float(now) - float(issued)
    if abs(skew) > float(valid):
        raise GrantError("stale", f"the grant was issued {skew:+.0f} s from the Pi's clock "
                                  f"(allowed ±{float(valid):g} s) — "
                                  + ("the DAQ's clock and the Pi's disagree, or this is an old "
                                     "copy" if skew > 0 else "the DAQ's clock is ahead of the "
                                                             "Pi's"))
    if floor is not None:
        fseq, fissued = floor
        if seq < fseq:
            raise GrantError("old_seq", f"the grant's seq {seq} is lower than the last accepted "
                                        f"{fseq} (an old grant replayed?)")
        if seq == fseq and float(issued) < fissued:
            raise GrantError("replay", f"the grant has the accepted seq {seq} but was issued "
                                       f"before the one accepted (a replayed copy)")
    out = dict(body)
    out["slow"] = dict(slow)
    return out


# ──────────────────────────────────────────────────────────────────────────
# The shared secret
# ──────────────────────────────────────────────────────────────────────────

class SecretFile:
    """The shared secret, re-read when the file changes.  :meth:`get` returns
    ``(secret_bytes, None)`` or ``(None, problem)``; the problem never names
    the path or shows the contents."""

    def __init__(self, path, *, check_mode: Optional[bool] = None,
                 problem_level: int = logging.ERROR):
        self.path = Path(path)
        self._problem_level = problem_level
        self._check_mode = (os.name == "posix") if check_mode is None else check_mode
        self._lock = threading.Lock()
        self._key: Optional[Tuple[int, int, int]] = None
        self._value: Tuple[Optional[bytes], Optional[str]] = (None, "not read yet")
        self._logged: Optional[str] = None

    def get(self) -> Tuple[Optional[bytes], Optional[str]]:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return self._set(None, None, "the shared secret file is not installed on the Pi")
        except OSError as e:
            return self._set(None, None, f"the shared secret file cannot be read ({e.strerror})")
        key = (st.st_mtime_ns, st.st_size, st.st_mode)
        with self._lock:
            if key == self._key:
                return self._value
        if self._check_mode and stat.S_IMODE(st.st_mode) & 0o077:
            return self._set(key, None, "the shared secret file can be read by other users "
                                        "(it must be chmod 600, owned by the service user)")
        try:
            with open(self.path, encoding="utf-8-sig") as f:
                text = f.read(4096).strip()
        except (OSError, UnicodeDecodeError) as e:
            return self._set(key, None, f"the shared secret file cannot be read "
                                        f"({type(e).__name__})")
        if not text.isascii() or any(c.isspace() for c in text):
            return self._set(key, None, "the shared secret is not one line of ASCII")
        if len(text) < MIN_SECRET_CHARS:
            return self._set(key, None, f"the shared secret is too short (needs at least "
                                        f"{MIN_SECRET_CHARS} characters)")
        return self._set(key, text.encode("ascii"), None)

    def status(self) -> str:
        """"ok" or the problem (for the status; never the path or the value)."""
        secret, problem = self.get()
        return "ok" if secret is not None else str(problem)

    def _set(self, key, value: Optional[bytes], problem: Optional[str]):
        with self._lock:
            self._key = key
            self._value = (value, problem)
        msg = "ok" if value is not None else problem
        if msg != self._logged:
            self._logged = msg
            if value is not None:
                log.info("Instrument shared secret loaded from %s", self.path)
            else:
                log.log(self._problem_level, "Instrument shared secret (%s): %s", self.path,
                        problem)
        return value, problem


# ──────────────────────────────────────────────────────────────────────────
# GrantState
# ──────────────────────────────────────────────────────────────────────────

class GrantState:
    """The last trusted grant, kept fresh by polling the DAQ.

    The read methods (:meth:`fresh`, :meth:`allows`, :meth:`wanted`) take no
    lock: the current grant is one reference replaced whole.
    """

    def __init__(self, secret: SecretFile, url: str, *,
                 fetch: Optional[Callable[[], bytes]] = None,
                 clock: Callable[[], float] = time.time,
                 mono: Optional[Callable[[], float]] = None,
                 poll_s: float = 10.0, grace_s: float = 180.0, audit=None,
                 user_agent: str = "xsphere-aicontrol"):
        self.secret = secret
        self.url = url
        self._fetch = fetch if fetch is not None else self._http_fetch
        self._clock = clock
        self._mono = mono if mono is not None else default_mono(clock)
        self.poll_s = float(poll_s)
        self.grace_s = float(grace_s)
        self._audit = audit
        self._ua = user_agent
        self._lock = threading.Lock()
        # {"grant": dict, "accepted_mono": float, "accepted_ts": float}
        self._cur: Optional[dict] = None
        self._floor: Optional[Tuple[int, float]] = None
        self.last_problem: Optional[dict] = None      # {"kind", "text", "utc"}
        self._problem_audited: Dict[str, float] = {}
        self._problem_logged: Dict[str, float] = {}
        self._gap_noted = False
        self._torn_noted = False
        self._accept_listeners: List[Callable[[Optional[dict], dict], None]] = []
        self._change_listeners: List[Callable[[], None]] = []
        self.counts = {"polls": 0, "accepted": 0, "rejected": 0}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # listeners -------------------------------------------------------------

    def on_accept(self, fn: Callable[[Optional[dict], dict], None]) -> None:
        """``fn(previous_grant_or_None, new_grant)`` after every trusted grant."""
        self._accept_listeners.append(fn)

    def on_change(self, fn: Callable[[], None]) -> None:
        """``fn()`` whenever what the grant allows may have changed (a grant
        accepted, the grant going stale, the grace running out)."""
        self._change_listeners.append(fn)

    def _changed(self) -> None:
        for fn in list(self._change_listeners):
            try:
                fn()
            except Exception:
                log.exception("Error in grant change listener")

    # reading (no locks) -------------------------------------------------------

    def current(self) -> Optional[dict]:
        cur = self._cur
        return dict(cur["grant"]) if cur else None

    def age_mono(self) -> Optional[float]:
        """Seconds since the last trusted grant was accepted (None: none yet)."""
        cur = self._cur
        return None if cur is None else self._mono() - cur["accepted_mono"]

    def fresh(self) -> bool:
        cur = self._cur
        return cur is not None and self._mono() - cur["accepted_mono"] <= float(
            cur["grant"]["valid_s"])

    def allows(self, group: str) -> bool:
        """A fresh trusted grant says ON with ``group`` ticked."""
        cur = self._cur
        if cur is None:
            return False
        g = cur["grant"]
        return (self._mono() - cur["accepted_mono"] <= float(g["valid_s"])
                and g["on"] is True and g["slow"].get(group) is True)

    def wanted(self, group: str) -> bool:
        """The last trusted grant says ON with ``group`` ticked, and the grace
        has not run out (a gap shorter than the grace only pauses)."""
        cur = self._cur
        if cur is None:
            return False
        g = cur["grant"]
        return (self._mono() - cur["accepted_mono"] <= self.grace_s
                and g["on"] is True and g["slow"].get(group) is True)

    def grant_age_s(self) -> Optional[float]:
        """Pi clock − ``issued_ts`` of the last trusted grant."""
        cur = self._cur
        return None if cur is None else self._clock() - float(cur["grant"]["issued_ts"])

    def teardown_at_utc(self) -> Optional[str]:
        cur = self._cur
        if cur is None:
            return None
        return utc_iso(cur["accepted_ts"] + self.grace_s)

    def view(self) -> dict:
        """The grant as the status shows it (never the secret or its path)."""
        cur = self._cur
        g = cur["grant"] if cur else None
        age_mono = self.age_mono()
        return {
            "secret": self.secret.status(),
            "url": self.url,
            "seq": g["seq"] if g else None,
            "on": g["on"] if g else None,
            "by": g.get("by") if g else None,
            "since_utc": g.get("since_utc") if g else None,
            "issued_utc": utc_iso(float(g["issued_ts"])) if g else None,
            "valid_s": float(g["valid_s"]) if g else None,
            "slow": dict(g["slow"]) if g else None,
            "grant_age_s": round(self.grant_age_s(), 1) if g else None,
            "received_s_ago": round(age_mono, 1) if age_mono is not None else None,
            "fresh": self.fresh(),
            "teardown_at_utc": (self.teardown_at_utc()
                                if g and not self.fresh() and age_mono <= self.grace_s else None),
            "torn_down": bool(g) and age_mono > self.grace_s,
            "last_problem": dict(self.last_problem) if self.last_problem else None,
            "counts": dict(self.counts),
        }

    # polling -----------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="aicontrol-grant", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while True:
            try:
                self.poll_once()
                self.check()
            except Exception:
                log.exception("Grant poll failed")
            if self._stop.wait(self.poll_s):
                return

    def _http_fetch(self) -> bytes:
        req = urllib.request.Request(self.url, headers={"Accept": "application/json",
                                                        "User-Agent": self._ua})
        # The DAQ is on the LAN: never through a proxy from the environment.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=GRANT_TIMEOUT_S) as r:
            data = r.read(GRANT_MAX_BYTES + 1)
        if len(data) > GRANT_MAX_BYTES:
            raise ValueError(f"the answer is larger than {GRANT_MAX_BYTES} bytes")
        return data

    def poll_once(self) -> bool:
        """Fetch and check one grant; True when it was trusted."""
        self.counts["polls"] += 1
        secret, problem = self.secret.get()
        if secret is None:
            self._reject(GrantError("secret", f"the Pi cannot check the DAQ's grant: {problem}"))
            return False
        try:
            raw = self._fetch()
        except urllib.error.HTTPError as e:
            self._reject(GrantError("fetch", f"the DAQ answered HTTP {e.code} for the grant "
                                             f"({self.url})"))
            return False
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as e:
            why = getattr(e, "reason", None) or e
            self._reject(GrantError("fetch", f"could not fetch the grant from {self.url}: "
                                             f"{log_text(why, 160)}"))
            return False
        try:
            from .bus import loads_strict
            doc = loads_strict(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except (ValueError, UnicodeDecodeError, RecursionError) as e:
            self._reject(GrantError("malformed", f"the grant is not valid JSON: "
                                                 f"{log_text(e, 120)}"))
            return False
        try:
            g = check_grant(doc, secret, now=self._clock(), floor=self._floor)
        except GrantError as e:
            self._reject(e)
            return False
        self._accept(g)
        return True

    def _accept(self, g: dict) -> None:
        now, mono = self._clock(), self._mono()
        with self._lock:
            prev_cur = self._cur
            self._cur = {"grant": g, "accepted_mono": mono, "accepted_ts": now}
            self._floor = (g["seq"], float(g["issued_ts"]))
            was_gap = self._gap_noted
            self._gap_noted = self._torn_noted = False
            self.last_problem = None
            self.counts["accepted"] += 1
        prev = prev_cur["grant"] if prev_cur else None
        self._note_transition(prev, g, was_gap,
                              mono - prev_cur["accepted_mono"] if prev_cur else None)
        for fn in list(self._accept_listeners):
            try:
                fn(prev, g)
            except Exception:
                log.exception("Error in grant accept listener")
        self._changed()

    @staticmethod
    def _ticked(g: dict) -> List[str]:
        return [k for k in sorted(g["slow"]) if g["slow"][k] is True]

    def describe(self, g: dict) -> str:
        if g["on"]:
            who = f" by {log_text(g.get('by'), 80)}" if g.get("by") else ""
            since = f" since {g.get('since_utc')}" if g.get("since_utc") else ""
            ticked = ", ".join(self._ticked(g)) or "nothing"
            return f"instrument ON{since}{who}; slow-control boxes ticked: {ticked}"
        return "instrument OFF"

    def _note_transition(self, prev: Optional[dict], g: dict, was_gap: bool,
                         gap_s: Optional[float]) -> None:
        texts = []
        if prev is None:
            texts.append(f"first trusted grant from the DAQ since this start (seq {g['seq']}): "
                         f"{self.describe(g)}")
        else:
            if was_gap and gap_s is not None:
                texts.append(f"a trusted grant from the DAQ again, after {gap_s:.0f} s without "
                             f"one (seq {g['seq']}): {self.describe(g)}")
            if prev["on"] != g["on"]:
                texts.append(f"the DAQ turned the instrument {'ON' if g['on'] else 'OFF'} "
                             f"(seq {g['seq']}): {self.describe(g)}")
            elif prev["slow"] != g["slow"]:
                was, now = set(self._ticked(prev)), set(self._ticked(g))
                diff = [f"+{k}" for k in sorted(now - was)] + [f"−{k}" for k in sorted(was - now)]
                texts.append(f"slow-control boxes changed on the DAQ (seq {g['seq']}): "
                             f"{' '.join(diff) or 'names changed'}; {self.describe(g)}")
        for t in texts:
            log.warning("Instrument: %s", t)
            if self._audit is not None:
                self._audit.record("instrument", t, seq=g["seq"])

    def _reject(self, e: GrantError) -> None:
        now, mono = self._clock(), self._mono()
        with self._lock:
            self.counts["rejected"] += 1
            self.last_problem = {"kind": e.kind, "text": e.text, "utc": utc_iso(now)}
            last_log = self._problem_logged.get(e.kind)
            do_log = last_log is None or mono - last_log >= PROBLEM_LOG_EVERY_S
            if do_log:
                self._problem_logged[e.kind] = mono
            last_audit = self._problem_audited.get(e.kind)
            do_audit = last_audit is None or mono - last_audit >= PROBLEM_AUDIT_EVERY_S
            if do_audit:
                self._problem_audited[e.kind] = mono
        if do_log:
            (log.error if e.kind in ("forged", "old_seq", "replay") else log.warning)(
                "Grant not trusted (%s): %s", e.kind, e.text)
        if do_audit and self._audit is not None:
            self._audit.record("instrument", f"grant not trusted ({e.kind}): {e.text}",
                               problem=e.kind)

    def check(self) -> None:
        """Time-based transitions: the grant going stale, the grace running out."""
        cur = self._cur
        if cur is None:
            return
        g = cur["grant"]
        age = self._mono() - cur["accepted_mono"]
        matters = g["on"] is True and any(v is True for v in g["slow"].values())
        # The poll thread and the supervisor both call this: each edge once.
        with self._lock:
            if self._cur is not cur:
                return
            gap_edge = age > float(g["valid_s"]) and not self._gap_noted
            torn_edge = age > self.grace_s and not self._torn_noted
            self._gap_noted = self._gap_noted or gap_edge
            self._torn_noted = self._torn_noted or torn_edge
        changed = gap_edge or torn_edge
        if gap_edge:
            if matters:
                p = self.last_problem
                text = (f"no fresh grant from the DAQ for {age:.0f} s (valid "
                        f"{float(g['valid_s']):g} s): AI writes are refused and running heater "
                        f"ramps paused; AI control is torn down at "
                        f"{utc_iso(cur['accepted_ts'] + self.grace_s)} if none arrives"
                        + (f". Last problem: {p['text']}" if p else ""))
                log.warning("Instrument: %s", text)
                if self._audit is not None:
                    self._audit.record("instrument", text)
        if torn_edge:
            if matters:
                text = (f"no trusted grant from the DAQ for {self.grace_s:g} s: AI control torn "
                        f"down (running ramps stopped; nothing moved). It comes back when a "
                        f"trusted grant says ON with the box ticked")
                log.warning("Instrument: %s", text)
                if self._audit is not None:
                    self._audit.record("instrument", text)
        if changed:
            self._changed()


# ──────────────────────────────────────────────────────────────────────────
# Signing a person in
# ──────────────────────────────────────────────────────────────────────────

class HandoffError(ValueError):
    """A hand-off token that is not accepted.  ``kind``: malformed | bad_mac |
    claims | aud | expired | replayed | secret."""

    def __init__(self, kind: str, text: str):
        super().__init__(text)
        self.kind = kind
        self.text = text


_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")
_BAD_CHARS_RE = re.compile("[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def b64url_decode(part: str) -> bytes:
    """Unpadded base64url → bytes (padding added back); strict alphabet."""
    if not part or not _B64URL_RE.fullmatch(part) or len(part) % 4 == 1:
        raise HandoffError("malformed", "the sign-in token is not base64url")
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def clean_name(text: Any, limit: int = 80) -> str:
    """A person's name for the audit and the page: one line, no control or
    direction characters, at most ``limit`` characters."""
    s = _BAD_CHARS_RE.sub("", str(text)).strip()
    return s[:limit]


class NonceStore:
    """Nonces of hand-off tokens already used, kept until they expire.  When
    full of unexpired nonces it refuses new ones (never forgets one early)."""

    def __init__(self, *, limit: int = MAX_NONCES):
        self._lock = threading.Lock()
        self._seen: Dict[str, float] = {}
        self._limit = limit

    def use(self, nonce: str, expires_ts: float, now: float) -> bool:
        """True the first time ``nonce`` is used; False when it was used before
        (or the store is full)."""
        with self._lock:
            for n in [n for n, exp in self._seen.items() if exp < now - 60.0]:
                del self._seen[n]
            if nonce in self._seen or len(self._seen) >= self._limit:
                return False
            self._seen[nonce] = float(expires_ts)
            return True


def verify_handoff(token: Any, secret: bytes, *, now: float, nonces: NonceStore,
                   aud: str = HANDOFF_AUD) -> dict:
    """The claims of a good hand-off token, or :class:`HandoffError`.

    The MAC is checked first (over the bytes as received), then the claims,
    ``aud``, the time, and last the nonce, which is used up only by a token
    that passed everything else."""
    if not isinstance(token, str) or not token or len(token) > HANDOFF_MAX_CHARS:
        raise HandoffError("malformed", "no sign-in token, or one too long")
    parts = token.split(".")
    if len(parts) != 2:
        raise HandoffError("malformed", "the sign-in token must have two parts")
    claims_bytes, mac = b64url_decode(parts[0]), b64url_decode(parts[1])
    want = hmac.new(secret, claims_bytes, hashlib.sha256).digest()
    if len(mac) != len(want) or not hmac.compare_digest(want, mac):
        raise HandoffError("bad_mac", "the sign-in token's signature does not match the shared "
                                      "secret")
    try:
        from .bus import loads_strict
        c = loads_strict(claims_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HandoffError("claims", "the sign-in token's claims are not JSON") from None
    if not isinstance(c, dict):
        raise HandoffError("claims", "the sign-in token's claims are not an object")
    problems = []
    if not _is_int(c.get("v")) or c.get("v") != 1:
        problems.append("v must be 1")
    if c.get("typ") != "person":
        problems.append('typ must be "person"')
    sub = c.get("sub")
    if not isinstance(sub, str) or not 0 < len(sub) <= 128:
        problems.append("sub must be a non-empty string")
    name = clean_name(c.get("name")) if isinstance(c.get("name"), str) else ""
    if not name:
        problems.append("name must be a non-empty string")
    nonce = c.get("nonce")
    if not isinstance(nonce, str) or not 0 < len(nonce) <= 128:
        problems.append("nonce must be a non-empty string")
    iat, exp = c.get("iat"), c.get("exp")
    if not _is_num(iat) or not _is_num(exp):
        problems.append("iat and exp must be numbers")
    if problems:
        raise HandoffError("claims", "the sign-in token's claims are wrong: " + "; ".join(problems))
    if c.get("aud") != aud:
        raise HandoffError("aud", f"the sign-in token is for {log_text(c.get('aud'), 60)!r}, not "
                                  f"{aud!r}")
    iat, exp = float(iat), float(exp)
    if not 0 < exp - iat <= HANDOFF_MAX_LIFETIME_S:
        raise HandoffError("claims", "the sign-in token's lifetime is not plausible")
    if iat > now + HANDOFF_FUTURE_SKEW_S:
        raise HandoffError("expired", "the sign-in token was issued in the future (the DAQ's "
                                      "clock and the Pi's disagree)")
    if exp <= now:
        raise HandoffError("expired", f"the sign-in token expired {now - exp:.0f} s ago — sign "
                                      f"in again")
    if not nonces.use(nonce, exp, now):
        raise HandoffError("replayed", "this sign-in token has already been used — sign in again")
    return {"sub": sub, "name": name, "iat": iat, "exp": exp, "nonce": nonce}


class Sessions:
    """DAQ sign-ins on the Pi: cookie → person, for ``hours``.  Only a hash of
    each cookie is kept; nothing is written to disk (a restart signs everyone
    out)."""

    def __init__(self, hours: float, *, clock: Callable[[], float] = time.time,
                 mono: Optional[Callable[[], float]] = None, limit: int = MAX_SESSIONS):
        self.hours = float(hours)
        self._clock = clock
        self._mono = mono if mono is not None else default_mono(clock)
        self._lock = threading.Lock()
        self._by_hash: Dict[str, dict] = {}
        self._limit = limit

    @staticmethod
    def _hash(cookie: str) -> str:
        return hashlib.sha256(cookie.encode("utf-8", "surrogatepass")).hexdigest()

    def create(self, claims: dict) -> Tuple[str, dict]:
        cookie = secrets.token_urlsafe(32)
        now, mono = self._clock(), self._mono()
        info = {"name": claims["name"], "sub": claims["sub"], "since_utc": utc_iso(now),
                "expires_utc": utc_iso(now + self.hours * 3600.0),
                "_expires_mono": mono + self.hours * 3600.0, "_since": mono}
        with self._lock:
            self._prune_locked(mono)
            while len(self._by_hash) >= self._limit:
                oldest = min(self._by_hash, key=lambda h: self._by_hash[h]["_since"])
                del self._by_hash[oldest]
            self._by_hash[self._hash(cookie)] = info
        return cookie, self._public(info)

    def get(self, cookie: Optional[str]) -> Optional[dict]:
        if not cookie or len(cookie) > 200:
            return None
        with self._lock:
            info = self._by_hash.get(self._hash(cookie))
            if info is None:
                return None
            if self._mono() >= info["_expires_mono"]:
                del self._by_hash[self._hash(cookie)]
                return None
            return self._public(info)

    def revoke(self, cookie: Optional[str]) -> Optional[dict]:
        if not cookie:
            return None
        with self._lock:
            info = self._by_hash.pop(self._hash(cookie), None)
        return self._public(info) if info else None

    def active(self) -> List[dict]:
        with self._lock:
            self._prune_locked(self._mono())
            return [self._public(i) for i in self._by_hash.values()]

    def _prune_locked(self, mono: float) -> None:
        for h in [h for h, i in self._by_hash.items() if mono >= i["_expires_mono"]]:
            del self._by_hash[h]

    @staticmethod
    def _public(info: dict) -> dict:
        return {k: v for k, v in info.items() if not k.startswith("_")}
