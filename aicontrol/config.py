"""
Settings for the AI control service, read from the environment.

Production values come from the systemd unit (``XSPHERE_AICONTROL_INSTANCE=
production``).  Everything else is a *test* instance, and a test instance is
deliberately fenced off from the live experiment:

* its MQTT client id is ``xsphere-aicontrol-test-<host>-<pid>`` — a duplicate
  of the production id would make the broker kick the production service off;
* its own status / command topics live under ``xsphere/test/...``, so a test
  run on the DAQ PC can never overwrite what the Control page shows or obey the
  real arm buttons;
* it refuses to start unless the broker is on localhost (tests normally inject
  an in-process transport and use no broker at all) — on the Pi, localhost IS
  the live broker, so run test instances on the DAQ PC;
* its state (rails, audit, LN2 timers) defaults to ``aicontrol/test-state/``
  and it refuses production's ``aicontrol/`` directory, so a test copy can
  never run production's LN2 timers or write its rails or audit.

The InfluxDB token is read from the repo's ``.env`` (``INFLUX_TOKEN``) unless
``XSPHERE_AICONTROL_INFLUX_TOKEN`` overrides it.  Only *where* the token came
from is ever logged or shown, never its value.

**Instrument On/Off** (aicontrol/instrument.py).  With
``XSPHERE_AICONTROL_INSTRUMENT_MODE=grant`` (the default) the DAQ's signed
grant decides which groups the AI may use; ``arms`` goes back to the Control
page's arm buttons.  The DAQ's address (``XSPHERE_AICONTROL_DAQ_URL``) gives
the grant URL, the Instrument page and the sign-in hand-off.  The shared secret
is a file (``XSPHERE_AICONTROL_INSTRUMENT_SECRET``) that only the service user
may read; its path is logged at start, its contents never.
"""

from __future__ import annotations

import logging
import os
import re
import socket
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, Mapping, Optional

log = logging.getLogger(__name__)

#: Repo root (the directory holding slowcontrol/, webcontrol/, aicontrol/).
REPO_ROOT = Path(__file__).resolve().parent.parent

PRODUCTION = "production"

DEFAULT_ALLOWED_HOSTS = "xbox-pi,xbox-pi.local,192.168.8.116,localhost,127.0.0.1"
DEFAULT_INFLUX_URL = "http://localhost:8087"
DEFAULT_INFLUX_ORG = "xbox-server"
DEFAULT_INFLUX_BUCKET = "xsphere"

#: The level-stale grace when ``XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S`` is unset
#: (s).  interlocks.py raises the rules 60-75 s into a GHS ESP32 dropout, so a
#: dropout of up to about 3 min keeps the heaters armed, and a dead ESP32 still
#: disarms them 3-3.3 min after it went quiet.  0 restores the immediate disarm.
DEFAULT_LEVEL_STALE_GRACE_S = 120.0

#: The longest level-stale grace the environment may ask for (s).  The heaters
#: are then still disarmed after interlocks.py's 60 s + this, at most ~11 min
#: after the GHS ESP32 went quiet.
MAX_LEVEL_STALE_GRACE_S = 600.0

#: Instrument On/Off.  "grant": the DAQ's signed grant decides what the AI may
#: use; "arms": the Control page's arm buttons, as before 2026-12-20.
INSTRUMENT_MODES = ("grant", "arms")
DEFAULT_INSTRUMENT_MODE = "grant"
#: The DAQ panel (DHCP: one setting moves the grant URL, the Instrument page
#: link and the sign-in hand-off together).
DEFAULT_DAQ_URL = "http://192.168.8.198:8000"
#: Where production looks for the shared secret: the service user's
#: ~/.xsphere, as on the DAQ PC.  Never inside the repo.
DEFAULT_SECRET_NAME = Path(".xsphere") / "instrument.secret"
DEFAULT_GRANT_POLL_S = 10.0
#: No trusted grant for this long tears AI control down (ramps stop); shorter
#: gaps only refuse writes and pause ramps.
DEFAULT_GRANT_GRACE_S = 180.0
#: An automatic suspension (broker blip, slowcontrol restart, stale snapshot,
#: interlock) undoes itself if everything is healthy again within this long;
#: after it a person must act.  0 = never by itself.
DEFAULT_RESTORE_WINDOW_S = 300.0
#: How long a DAQ sign-in on the Pi lasts.
DEFAULT_SESSION_HOURS = 12.0

#: Broker hosts a test instance may use.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ConfigError(ValueError):
    """The environment asks for something the service must not do."""


def host_without_port(value: str) -> str:
    """``"xbox-pi:8089"`` → ``"xbox-pi"``, ``"[::1]:8089"`` → ``"::1"``.

    Lower-cased, trailing dot dropped.  Used for both the allowed-hosts list
    and the Host / Origin headers, so ports never matter when comparing.
    """
    v = (value or "").strip().lower()
    if v.startswith("["):                       # [v6]  or  [v6]:port
        end = v.find("]")
        v = v[1:end] if end > 0 else v[1:]
    elif v.count(":") == 1:                     # name:port  (bare v6 has ≥2)
        v = v.split(":", 1)[0]
    return v.rstrip(".")


def parse_allowed_hosts(text: str) -> FrozenSet[str]:
    """Comma-separated host list → frozenset of bare lower-case hostnames."""
    return frozenset(h for h in (host_without_port(p) for p in (text or "").split(","))
                     if h)


def load_env_file(path) -> Dict[str, str]:
    """Read a ``KEY=value`` file (the repo's ``.env``).

    Blank lines and ``#`` comments are skipped, an optional ``export`` prefix
    is accepted, and a value may be wrapped in single or double quotes.  An
    unquoted value ends at `` #`` (an inline comment).  A missing or unreadable
    file gives ``{}`` — the service then simply has no history token.
    """
    out: Dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return out
    except OSError as e:
        log.warning("Could not read env file %s: %s", path, e)
        return out
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            hash_at = value.find(" #")
            if hash_at >= 0:
                value = value[:hash_at].rstrip()
        out[key] = value
    return out


def _port(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        port = int(str(raw).strip())
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a port number") from None
    if not 0 < port < 65536:
        raise ConfigError(f"{name}={raw!r} is out of range")
    return port


def _seconds(env: Mapping[str, str], name: str, default: float, lo: float, hi: float) -> float:
    raw = (env.get(name) or "").strip()
    return check_seconds(raw if raw else default, name, lo, hi)


def check_grace_s(value, name: str = "level_stale_grace_s") -> float:
    """A level-stale grace in seconds: a finite number from 0 to
    :data:`MAX_LEVEL_STALE_GRACE_S` (0 = disarm at once, as before)."""
    try:
        grace = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name}={value!r} is not a number of seconds") from None
    if isinstance(value, bool) or not 0.0 <= grace <= MAX_LEVEL_STALE_GRACE_S:
        raise ConfigError(f"{name}={value!r} must be from 0 to "
                          f"{MAX_LEVEL_STALE_GRACE_S:g} s")
    return grace


def check_seconds(value, name: str, lo: float, hi: float) -> float:
    """A finite number of seconds from ``lo`` to ``hi`` (bools refused)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name}={value!r} is not a number of seconds") from None
    if isinstance(value, bool) or not lo <= v <= hi:
        raise ConfigError(f"{name}={value!r} must be from {lo:g} to {hi:g}")
    return v


def check_mode(value, name: str = "instrument_mode") -> str:
    v = str(value or "").strip().lower()
    if v not in INSTRUMENT_MODES:
        raise ConfigError(f"{name}={value!r} must be one of {', '.join(INSTRUMENT_MODES)}")
    return v


def check_daq_url(value, name: str = "daq_url") -> str:
    """``http://host[:port]`` with no path, query or credentials; no trailing slash."""
    from urllib.parse import urlsplit
    text = str(value or "").strip().rstrip("/")
    try:
        u = urlsplit(text)
        port = u.port
    except ValueError:
        raise ConfigError(f"{name}={value!r} is not a URL") from None
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password \
            or u.path or u.query or u.fragment:
        raise ConfigError(f"{name}={value!r} must be http://host[:port] (no path)")
    del port
    return text


def _same_path(a: Path, b: Path) -> bool:
    """Whether two paths name the same directory (case-insensitive on Windows)."""
    def norm(p: Path) -> str:
        try:
            p = p.resolve()
        except OSError:
            p = p.absolute()
        return os.path.normcase(str(p))
    return norm(a) == norm(b)


def _client_id_token(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text) or "host"


class Settings:
    """Everything the service needs to know about where it runs.

    Construct with :meth:`from_env` in the service; tests may construct it
    directly (the test-instance broker check applies either way).
    """

    def __init__(self, *,
                 instance: str = "test",
                 mqtt_host: str = "localhost",
                 mqtt_port: int = 1883,
                 http_host: str = "0.0.0.0",
                 http_port: int = 8089,
                 state_dir: Optional[Path] = None,
                 repo_root: Optional[Path] = None,
                 allowed_hosts: Iterable[str] = parse_allowed_hosts(DEFAULT_ALLOWED_HOSTS),
                 influx_url: str = DEFAULT_INFLUX_URL,
                 influx_org: str = DEFAULT_INFLUX_ORG,
                 influx_bucket: str = DEFAULT_INFLUX_BUCKET,
                 influx_token: Optional[str] = None,
                 influx_token_source: str = "none",
                 env_file: Optional[Path] = None,
                 level_stale_grace_s: float = DEFAULT_LEVEL_STALE_GRACE_S,
                 instrument_mode: str = DEFAULT_INSTRUMENT_MODE,
                 daq_url: str = DEFAULT_DAQ_URL,
                 secret_path: Optional[Path] = None,
                 grant_poll_s: float = DEFAULT_GRANT_POLL_S,
                 grant_grace_s: float = DEFAULT_GRANT_GRACE_S,
                 restore_window_s: float = DEFAULT_RESTORE_WINDOW_S,
                 session_hours: float = DEFAULT_SESSION_HOURS,
                 control_port: int = 8088):
        self.instance = (instance or "test").strip() or "test"
        self.production = self.instance == PRODUCTION
        self.mqtt_host = mqtt_host
        self.mqtt_port = int(mqtt_port)
        self.http_host = http_host
        self.http_port = int(http_port)
        self.repo_root = Path(repo_root) if repo_root is not None else REPO_ROOT
        # The production state (rails.json, audit.jsonl, runtime.json with the
        # LN2 timers) lives in <repo>/aicontrol; any other instance keeps its
        # own, so a test copy started on the Pi can neither run production's
        # LN2 timers nor write production's rails or audit.
        production_dir = self.repo_root / "aicontrol"
        if state_dir is not None:
            self.state_dir = Path(state_dir)
        elif self.production:
            self.state_dir = production_dir
        else:
            self.state_dir = production_dir / "test-state"
        if not self.production and _same_path(self.state_dir, production_dir):
            raise ConfigError(
                f"test instance refuses state dir {str(self.state_dir)!r}: that is the "
                f"production service's (rails, audit, LN2 timers) — leave "
                f"XSPHERE_AICONTROL_STATE_DIR unset or point it elsewhere")
        self.env_file = env_file
        self.allowed_hosts: FrozenSet[str] = frozenset(
            host_without_port(h) for h in allowed_hosts if host_without_port(h))
        self.influx_url = influx_url.rstrip("/")
        self.influx_org = influx_org
        self.influx_bucket = influx_bucket
        self.influx_token = influx_token or None
        self.influx_token_source = influx_token_source if self.influx_token else "none"
        # How long a not-ok interlock made only of the GHS ESP32's level_stale
        # rules holds heater writes before it disarms the heaters (arms.py,
        # Supervisor).  0 = disarm at once, the behaviour before this setting.
        self.level_stale_grace_s = check_grace_s(level_stale_grace_s)
        # Instrument On/Off (instrument.py).
        self.instrument_mode = check_mode(instrument_mode)
        self.daq_url = check_daq_url(daq_url)
        if secret_path is not None:
            self.secret_path = Path(secret_path)
        elif self.production:
            self.secret_path = Path.home() / DEFAULT_SECRET_NAME
        else:
            # A test instance on the DAQ PC must not pick up the rig's real
            # secret from ~/.xsphere by default.
            self.secret_path = self.state_dir / "instrument.secret"
        self.grant_poll_s = check_seconds(grant_poll_s, "grant_poll_s", 2.0, 60.0)
        self.grant_grace_s = check_seconds(grant_grace_s, "grant_grace_s", 10.0, 3600.0)
        self.restore_window_s = check_seconds(restore_window_s, "restore_window_s", 0.0, 3600.0)
        self.session_hours = check_seconds(session_hours, "session_hours", 0.25, 24.0)
        # The web panel's port (its Control page may call /human/* here).
        self.control_port = int(control_port)

        if self.production:
            self.client_id = "xsphere-aicontrol"
            self.status_topic = "xsphere/status/ai_control"
            self.cmd_prefix = "xsphere/commands/ai_control"
        else:
            self.client_id = (f"xsphere-aicontrol-test-"
                              f"{_client_id_token(socket.gethostname())}-{os.getpid()}")
            self.status_topic = "xsphere/test/ai_control"
            self.cmd_prefix = "xsphere/test/commands/ai_control"
            # A test instance must never join the live broker: it would answer
            # to nothing real (its topics are under xsphere/test/) but it could
            # still publish real command topics with test rails.
            if host_without_port(self.mqtt_host) not in _LOCAL_HOSTS:
                raise ConfigError(
                    f"test instance refuses MQTT host {self.mqtt_host!r}: a "
                    f"non-production instance only talks to a broker on localhost "
                    f"(set XSPHERE_AICONTROL_INSTANCE=production for the real service)")

    @property
    def audit_topic(self) -> str:
        return f"{self.status_topic}/audit"

    # Where things live (one place, so every module agrees).
    @property
    def rails_path(self) -> Path:
        return self.state_dir / "rails.json"

    @property
    def audit_path(self) -> Path:
        return self.state_dir / "audit.jsonl"

    @property
    def runtime_path(self) -> Path:
        return self.state_dir / "runtime.json"

    @property
    def continuity_path(self) -> Path:
        """Suspensions and the last time the service was alive (arms.py)."""
        return self.state_dir / "continuity.json"

    @property
    def grant_url(self) -> str:
        return f"{self.daq_url}/instrument/api/grant"

    @property
    def instrument_page(self) -> str:
        return f"{self.daq_url}/instrument/"

    @property
    def handoff_url(self) -> str:
        return f"{self.daq_url}/instrument/handoff"

    @property
    def state_yaml(self) -> Path:
        return self.repo_root / "slowcontrol" / "state.yaml"

    @property
    def telegraf_conf(self) -> Path:
        return self.repo_root / "telegraf" / "telegraf.conf"

    def host_allowed(self, host_header: Optional[str]) -> bool:
        """True when a Host / Origin hostname (port ignored) is allowed."""
        return bool(host_header) and host_without_port(host_header) in self.allowed_hosts

    def origin_allowed(self, origin: Optional[str]) -> bool:
        """True for an ``Origin`` that is the Control page (:``control_port``)
        or this service's own pages (:``http_port``) on one of the Pi's own
        names.  Other ports on the Pi (Node-RED, Grafana, code-server) are
        not trusted: anyone on the LAN can serve a page from some of them."""
        from urllib.parse import urlsplit
        if not origin:
            return False
        try:
            u = urlsplit(origin.strip())
            port = u.port
        except ValueError:
            return False
        if port is None:
            port = 443 if u.scheme == "https" else 80
        return (u.scheme in ("http", "https") and bool(u.hostname)
                and host_without_port(u.hostname) in self.allowed_hosts
                and port in (self.control_port, self.http_port))

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        instance = (env.get("XSPHERE_AICONTROL_INSTANCE") or "test").strip() or "test"
        repo_root = REPO_ROOT
        state_dir = env.get("XSPHERE_AICONTROL_STATE_DIR") or None   # default: see __init__
        env_file = Path(env.get("XSPHERE_AICONTROL_ENV_FILE") or str(repo_root / ".env"))
        dotenv = load_env_file(env_file)

        override = (env.get("XSPHERE_AICONTROL_INFLUX_TOKEN") or "").strip()
        if override:
            token, source = override, "environment XSPHERE_AICONTROL_INFLUX_TOKEN"
        elif dotenv.get("INFLUX_TOKEN", "").strip():
            token, source = dotenv["INFLUX_TOKEN"].strip(), f"{env_file} INFLUX_TOKEN"
        else:
            token, source = None, "none"

        # The URL deliberately does NOT come from .env: on the Pi that file
        # mirrors the Telegraf values, whose INFLUX_URL is the Docker-internal
        # http://influxdb2:8086 — unreachable from a host service.
        return cls(
            instance=instance,
            mqtt_host=(env.get("XSPHERE_MQTT_HOST") or "localhost").strip(),
            mqtt_port=_port(env, "XSPHERE_MQTT_PORT", 1883),
            http_host=(env.get("XSPHERE_AICONTROL_HOST") or "0.0.0.0").strip(),
            http_port=_port(env, "XSPHERE_AICONTROL_PORT", 8089),
            state_dir=Path(state_dir) if state_dir else None,
            repo_root=repo_root,
            allowed_hosts=parse_allowed_hosts(
                env.get("XSPHERE_AICONTROL_ALLOWED_HOSTS") or DEFAULT_ALLOWED_HOSTS),
            influx_url=(env.get("XSPHERE_AICONTROL_INFLUX_URL") or DEFAULT_INFLUX_URL).strip(),
            influx_org=(env.get("XSPHERE_AICONTROL_INFLUX_ORG")
                        or dotenv.get("INFLUX_ORG") or DEFAULT_INFLUX_ORG).strip(),
            influx_bucket=(env.get("XSPHERE_AICONTROL_INFLUX_BUCKET")
                           or dotenv.get("INFLUX_BUCKET") or DEFAULT_INFLUX_BUCKET).strip(),
            influx_token=token,
            influx_token_source=source,
            env_file=env_file,
            level_stale_grace_s=check_grace_s(
                (env.get("XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S") or "").strip()
                or DEFAULT_LEVEL_STALE_GRACE_S,
                "XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S"),
            instrument_mode=check_mode(
                (env.get("XSPHERE_AICONTROL_INSTRUMENT_MODE") or "").strip()
                or DEFAULT_INSTRUMENT_MODE, "XSPHERE_AICONTROL_INSTRUMENT_MODE"),
            daq_url=check_daq_url(
                (env.get("XSPHERE_AICONTROL_DAQ_URL") or "").strip() or DEFAULT_DAQ_URL,
                "XSPHERE_AICONTROL_DAQ_URL"),
            secret_path=(Path(env["XSPHERE_AICONTROL_INSTRUMENT_SECRET"].strip())
                         if (env.get("XSPHERE_AICONTROL_INSTRUMENT_SECRET") or "").strip()
                         else None),
            grant_poll_s=_seconds(env, "XSPHERE_AICONTROL_GRANT_POLL_S", DEFAULT_GRANT_POLL_S,
                                  2.0, 60.0),
            grant_grace_s=_seconds(env, "XSPHERE_AICONTROL_GRANT_GRACE_S",
                                   DEFAULT_GRANT_GRACE_S, 10.0, 3600.0),
            restore_window_s=_seconds(env, "XSPHERE_AICONTROL_RESTORE_WINDOW_S",
                                      DEFAULT_RESTORE_WINDOW_S, 0.0, 3600.0),
            session_hours=_seconds(env, "XSPHERE_AICONTROL_SESSION_HOURS",
                                   DEFAULT_SESSION_HOURS, 0.25, 24.0),
            control_port=_port(env, "XSPHERE_WEB_PORT", 8088),
        )

    def log_startup(self) -> None:
        """One block of INFO lines naming the instance and every topic."""
        log.info("AI control instance %r (%s)", self.instance,
                 "PRODUCTION" if self.production else "test — not the live service")
        log.info("MQTT %s:%d as %s; status %s (+/audit); human commands %s/{arm,rails}",
                 self.mqtt_host, self.mqtt_port, self.client_id,
                 self.status_topic, self.cmd_prefix)
        log.info("HTTP %s:%d; allowed hosts %s", self.http_host, self.http_port,
                 ", ".join(sorted(self.allowed_hosts)))
        log.info("State dir %s", self.state_dir)
        log.info("InfluxDB %s org %s bucket %s; token from %s", self.influx_url,
                 self.influx_org, self.influx_bucket, self.influx_token_source)
        if self.level_stale_grace_s > 0:
            log.warning("Level-stale grace %g s: a not-ok interlock made only of the GHS ESP32 "
                        "level_stale rules holds heater writes and disarms the heaters only if "
                        "it lasts that long (XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S=0 disarms at "
                        "once)", self.level_stale_grace_s)
        else:
            log.info("Level-stale grace 0 s: any not-ok interlock disarms the heaters at once")
        if self.instrument_mode == "grant":
            log.warning("Instrument mode GRANT: the AI may use a group only while the DAQ's "
                        "signed grant (%s, polled every %g s) says ON with its box ticked; no "
                        "trusted grant for %g s stops running ramps; shared secret file %s",
                        self.grant_url, self.grant_poll_s, self.grant_grace_s, self.secret_path)
        else:
            log.warning("Instrument mode ARMS (fallback): the Control page's arm buttons decide; "
                        "the DAQ's grant (%s) is only shown", self.grant_url)
        log.info("Automatic suspensions undo themselves within %g s of healthy data%s; DAQ "
                 "sign-ins last %g h", self.restore_window_s,
                 " (0: never by themselves)" if self.restore_window_s <= 0 else "",
                 self.session_hours)

    def __repr__(self) -> str:      # never shows the token or the secret
        return (f"Settings(instance={self.instance!r}, mqtt={self.mqtt_host}:{self.mqtt_port}, "
                f"client_id={self.client_id!r}, status_topic={self.status_topic!r}, "
                f"cmd_prefix={self.cmd_prefix!r}, http={self.http_host}:{self.http_port}, "
                f"state_dir={str(self.state_dir)!r}, token_source={self.influx_token_source!r}, "
                f"instrument_mode={self.instrument_mode!r}, daq_url={self.daq_url!r})")
