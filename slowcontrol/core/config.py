"""
Configuration loader.

Reads config.yaml and exposes typed dataclasses to the rest of the service.
All network addresses, poll intervals, thresholds, and PID defaults live here
so that no magic numbers are scattered through driver/controller code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, Optional

import yaml


# ---------------------------------------------------------------------------
# Sub-configs
# ---------------------------------------------------------------------------

@dataclass
class MqttConfig:
    host: str = "localhost"
    port: int = 1883
    client_id: str = "xsphere-slowcontrol"
    keepalive: int = 60


@dataclass
class InfluxConfig:
    """Only used if the service writes directly to InfluxDB (e.g. derived
    quantities not on any MQTT topic). Primary ingestion goes through
    Telegraf, so this is optional."""
    url: str = "http://localhost:8086"
    token: str = ""
    org: str = "xsphere"
    bucket: str = "xsphere"
    enabled: bool = False


@dataclass
class PlcConfig:
    host: str = "192.168.8.1"       # update to actual PLC IP (DHCP from router)
    port: int = 502                  # Modbus TCP default
    unit_id: int = 1
    poll_interval: float = 1.0      # seconds between register reads
    timeout: float = 3.0            # Modbus connection timeout
    # Safety interlocks on the LabJack → PLC PV mirror (see
    # PlcDriver._write_labjack_to_plc).
    #
    # Defaults below are the *initial* values seeded into PlcDriver on first
    # boot. The driver persists the user's runtime adjustments to
    # slowcontrol/pv_interlock.json — that file takes precedence over these
    # defaults on subsequent boots, so a bakeout limit set via the web GUI
    # survives a restart.
    pv_stale_s:           float = 10.0     # no LJ MQTT update in this many s ⇒ trip
    # Trip if any LJ RTD reads outside the band [pv_min_k, pv_max_k]. Catches
    # both over-temp (PID windup, runaway heat) AND sensor faults that show
    # up as wild values (e.g. broken RTD reading -100000 K). Defaults give
    # room from LN₂ (77 K) up to a hair above room temp (310 K ≈ 37 °C).
    # Raise pv_max_k via the GUI when intentionally baking.
    pv_min_k:             float = 77.0
    pv_max_k:             float = 310.0
    pv_safe_surrogate_k:  float = 500.0    # written to the LJ mirrors DF210-212 when tripped (and to pv_raw only if pv_interlock_writes_pv)
    sp_safe_surrogate_k:  float = 3.0      # written to SP when tripped (must be below any plausible PV — error stays large negative ⇒ output → 0)
    # Legacy third leg of the trip: also write pv_safe_surrogate_k into each
    # PID's PV (DF111/136/161).  Off since 2026-10-25: that 500 K → real-PV
    # step is what winds the PLC PIDs' integrators below 0 % and leaves a
    # heater off with PV < SP (docs/pid-windup.md).
    pv_interlock_writes_pv: bool = False
    # Heater stuck off by integrator windup (see PlcDriver "PID integrator
    # windup"): in Auto, PV more than pid_stuck_off_delta_k below SP, output
    # ≤ pid_stuck_off_output_pct and the Bias below the output floor, for
    # pid_stuck_off_s (and at least two PID samples + 5 s).
    pid_stuck_off_delta_k:    float = 1.0
    pid_stuck_off_output_pct: float = 0.5
    pid_stuck_off_s:          float = 20.0
    # What to do about it: "off" (nothing), "alert" (log + retained alert),
    # "toggle" (alert + one Manual → Auto toggle, which sets Bias = output).
    pid_stuck_off_remedy:     str = "toggle"
    pid_rescue_holdoff_s:     float = 600.0   # at most one toggle per zone per this
    # Clamp each PID's Bias (DFn+04) into its output limits every poll while
    # the loop is in Auto.  Off until the acceptance test in
    # docs/pid-windup.md shows the PLC takes a Bias write in Auto.
    pid_integrator_guard:     bool = False
    # State continuity (docs/plc-continuity.md).  No LabJack reading in this
    # long after a start is not yet a PV-interlock fault: tripping at once put
    # SP = 3 K on every heater at every restart.
    pv_startup_grace_s:       float = 30.0
    # After the PLC comes back without its DS memory, also put the gas valves
    # (DS151-153) back as they were on record.
    restore_pneumatic:        bool = True
    # For the ladder's watchdog rungs (registers DS4490-4497, DF490-494):
    # the heartbeat unchanged this long = the Pi is silent;
    pi_watchdog_s:            float = 60.0
    # then the heaters: "off", or "plc_rtd" (regulate on the PLC's own RTDs —
    # once they read right);
    pi_loss_heaters:          str = "off"
    # and the RTD4 backstop fill of the cryostat (XV3): "off", "pi_silent"
    # (only while the Pi is silent) or "always" — open above
    # ln2_backstop_open_above_k on the LN2-vessel base RTD, close below
    # ln2_backstop_close_below_k or after ln2_backstop_max_open_s, at most one
    # fill per ln2_backstop_min_gap_s.
    ln2_backstop:                str = "always"
    ln2_backstop_open_above_k:   float = 135.0
    ln2_backstop_close_below_k:  float = 110.0
    ln2_backstop_max_open_s:     float = 600.0
    ln2_backstop_min_gap_s:      float = 1200.0


@dataclass
class OmegaConfig:
    """Omega RDXL6SD-USB temperature logger (Modbus RTU over USB-serial).

    The device has 4 type-K thermocouple inputs + 2 PT100 RTD inputs in
    the lab's wiring (device channels 1-4 = TC, 5-6 = RTD by default, but
    the `channels` list below is authoritative — only listed channels are
    published, so you can omit ones that aren't wired yet)."""
    # Verified protocol (RDXL6SD-USB Modbus manual + working ref logger):
    # 57600 baud, 8N2, input registers FC=4, 6 × Int32 at fixed addresses
    # (see OmegaDriver). Raw / 10 = temperature in the meter's currently-
    # configured unit (°C or °F), read live from 0x106E.
    enabled: bool = False
    port: str = "/dev/ttyUSB0"
    baud_rate: int = 57600
    stop_bits: int = 2
    modbus_address: int = 1
    poll_interval_s: float = 5.0
    timeout_s: float = 2.0
    # Each entry: {ch: 1-6, kind: "tc" | "rtd", label: str}.
    # Operator-friendly subpath numbering (tc/1..4, rtd/1..2) is assigned in
    # order encountered here, so keep entries sorted by ch.
    channels: list = field(default_factory=list)


@dataclass
class NgeConfig:
    """R&S NGE100-series bench supply feeding the three heaters (NGE channel
    n → heater n; the PLC still PWMs each heater through its SSR).  USB-TMC,
    plugged into the Pi.  See slowcontrol/drivers/nge.py."""
    enabled: bool = False
    # The kernel usbtmc device node (the udev rule in
    # slowcontrol/99-xsphere-nge.rules names it /dev/nge100), or "sim" for the
    # built-in simulator.
    resource: str = "/dev/nge100"
    # If set, refuse to drive an NGE with any other serial number.
    serial: str = ""
    timeout_s: float = 2.0
    poll_interval_s: float = 1.0
    # Initial hold setting; the operator's later choice persists to
    # slowcontrol/nge_state.json together with the held outputs / setpoints.
    hold: bool = True
    # Take away the supply's own reasons to switch a channel off in normal
    # heater operation: over-power protection off, electronic fuse off, OVP
    # left armed at its maximum.
    disable_auto_off: bool = True
    # A held state older than this is not re-imposed when the service next
    # reaches the supply; the supply's present state is adopted instead.
    resume_max_age_s: float = 86400.0
    # What the Control page's "defaults" button sends.
    default_voltage_v: float = 24.0
    default_current_a: float = 1.5
    # Ceilings on what a command may ask for.
    max_voltage_v: float = 32.0
    max_current_a: float = 3.0


@dataclass
class TurbovacPumpConfig:
    # Shown on the Control page and in the log.
    label: str = ""
    # The pump's own serial number (parameter 355, on its nameplate), which is
    # how a USB port is matched to this entry.  "" = not pinned: the entry
    # takes the one TURBOVAC on USB that no other entry has pinned.
    serial: str = ""
    # False: a pump held on / off by the service lets go 10 s after the
    # service stops talking to it (its watchdog, parameter 182, as delivered).
    # True: while it is held, the service sets that watchdog to 0, and the
    # pump keeps its last command — running or stopped — with the Pi down, the
    # service stopped or the USB cable out; released, it gets its 10 s back.
    # Only for a pump the service actually commands: one on its TURBOLAB's
    # RS 485 lead is commanded by the TURBOLAB, whatever this says.  Needs
    # `allow_control`.
    keep_command: bool = False


@dataclass
class TurbovacConfig:
    """Leybold TURBOVAC i / iX turbo pumps over each pump's USB port: read,
    and — only if `allow_control` — started and stopped.  See
    slowcontrol/drivers/turbovac.py."""
    enabled: bool = False
    # False: the driver can only read, and listens to no command.  True: a
    # pump can be held on or off from the Control page
    # (xsphere/commands/turbo/<name>/mode).
    allow_control: bool = False
    # A pump the service was holding on or off is held again when the service
    # gets it back (its own restart, a USB glitch) — if it was out of touch
    # for no longer than this.  After longer, the pump has gone back to its
    # stand by itself (it does that after 10 s) and is left there.  A
    # `keep_command` pump that still reports the bus in control when it is
    # found again has kept the command all along, and is held again however
    # long it was.
    resume_max_s: float = 120.0
    poll_interval_s: float = 2.0
    # Per telegram.  The pump answers in milliseconds; this only bounds how
    # long a poll waits on one that has stopped answering.
    timeout_s: float = 0.5
    # How often the counters, the setpoint and the error memory are re-read.
    # (They are also re-read whenever a pump raises or clears an error or
    # warning.)
    slow_interval_s: float = 60.0
    # name → pump.  The names are part of the MQTT topics
    # (xsphere/sensors/turbo/<name>) and of the state ids in state.yaml.
    pumps: Dict[str, TurbovacPumpConfig] = field(default_factory=dict)


@dataclass
class LevelProbeConfig:
    """Cryostat LN level probe (MPR121 ESP32), read over its USB serial port.
    See slowcontrol/drivers/levelprobe.py."""
    enabled: bool = False
    # "auto": listen to every USB-serial adapter whose chip is `usb_id` and
    # take the one that prints the probe's lines — no port to keep up to date.
    # Or a device path, to use that port without looking.
    port: str = "auto"
    usb_id: str = "1a86:7523"       # CH340, the chip on the probe's ESP32 board
    # How long an adapter may stay silent before the search moves on (the
    # probe prints a line every ~3.5 s).
    identify_s: float = 10.0
    baud_rate: int = 9600
    timeout_s: float = 1.0
    # Names the MQTT topic (xsphere/sensors/level_probe/<vessel>) and picks the
    # PLC register the voltage is written to (REG_LEVEL_PROBE_WRITE in plc.py).
    vessel: str = "cryostat"
    # voltage = pwm / pwm_max * v_ref — what the ESP32's PWM pin averages to.
    pwm_max: int = 255
    v_ref: float = 3.3
    # No line from the sensor for this long ⇒ the reading is stale: the status
    # topic says so, and the PLC driver stops refreshing the PLC register.
    stale_s: float = 15.0


@dataclass
class ScaleConfig:
    """Platform scale under the LN₂ supply dewar (Global Industrial indicator,
    RS-232 through a PL2303 USB cable).  See slowcontrol/drivers/scale.py."""
    enabled: bool = False
    # "auto": ask each USB-serial adapter whose chip is `usb_id` for a weight
    # and take the one that answers like the scale.  Or a device path.
    port: str = "auto"
    usb_id: str = "067b:23a3"       # Prolific PL2303, the scale's USB-serial cable
    baud_rate: int = 9600
    # The unit the indicator is set to.  Its frames carry none, so this is how
    # the numbers are known to be kg or lb: "kg" or "lb".
    unit: str = "kg"
    # Names the MQTT topics: xsphere/{sensors,status,commands}/scale/<name>.
    name: str = "ln_dewar"
    poll_interval_s: float = 1.0    # one request a second
    timeout_s: float = 0.5          # the indicator answers in ~0.2 s
    identify_s: float = 5.0         # an adapter silent this long is not (or not yet) the scale
    stale_s: float = 10.0           # no answer this long ⇒ not connected
    # The DB gets one point per window: the median of its stable readings,
    # and only if there were at least min_samples of them.
    window_s: float = 60.0
    min_samples: int = 10
    # A tare above this is refused as a typo (kg, whichever unit it is entered in).
    max_tare_kg: float = 1000.0


@dataclass
class VesselAutofillConfig:
    level_high: float = 2.5         # close valve above this (0-10 scale)
    level_low: float = 0.5          # open valve below this (0-10 scale)
    fill_timeout_s: int = 600       # safety timeout for fill cycle


@dataclass
class AutovalveConfig:
    enabled: bool = True
    vessels: Dict[str, VesselAutofillConfig] = field(default_factory=lambda: {
        "cryostat":   VesselAutofillConfig(level_high=2.5, level_low=0.25,
                                           fill_timeout_s=920),
        "primary_xe": VesselAutofillConfig(level_high=2.5, level_low=0.5,
                                           fill_timeout_s=600),
        "ballast":    VesselAutofillConfig(level_high=2.5, level_low=0.5,
                                           fill_timeout_s=600),
    })


@dataclass
class GradientConfig:
    """Maps PID zone names to their preferred and fallback RTD sources."""
    enabled: bool = True
    # Preferred RTD label → PLC register name (see plc.py REGISTER map)
    zone_preferred: Dict[str, str] = field(default_factory=lambda: {
        "top":    "rtd_cube_top",
        "bottom": "rtd_cube_bottom",
        "nozzle": "rtd_cube_nozzle",
    })
    zone_fallback: Dict[str, str] = field(default_factory=lambda: {
        "top":    "rtd_clamp_top",
        "bottom": "rtd_clamp_bottom",
        "nozzle": "rtd_cube_nozzle",
    })


@dataclass
class ServiceConfig:
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    influx: InfluxConfig = field(default_factory=InfluxConfig)
    plc: PlcConfig = field(default_factory=PlcConfig)
    omega: OmegaConfig = field(default_factory=OmegaConfig)
    nge: NgeConfig = field(default_factory=NgeConfig)
    turbovac: TurbovacConfig = field(default_factory=TurbovacConfig)
    level_probe: LevelProbeConfig = field(default_factory=LevelProbeConfig)
    scale: ScaleConfig = field(default_factory=ScaleConfig)
    autovalve: AutovalveConfig = field(default_factory=AutovalveConfig)
    gradient: GradientConfig = field(default_factory=GradientConfig)
    # Raw `labjack:` block from the YAML, passed through to the LabJack T7
    # controller (see LJ-python-controller / LabjackT7Config.from_dict).
    # None ⇒ the controller uses its built-in defaults (no channels).
    labjack: Optional[dict] = None
    heartbeat_interval: float = 10.0    # seconds between heartbeat publishes
    # Self-watchdog: if the MQTT client hasn't successfully published in this
    # many seconds, the service exits non-zero so systemd restarts it with a
    # fresh paho client. 0 disables. Failure mode this guards against: paho
    # stuck post-network-blip, publishes returning rc=15 (queue full).
    watchdog_timeout_s: float = 60.0
    # Per-driver poll-thread watchdog. A driver whose thread is alive but
    # hasn't completed a poll() in this many seconds is treated as stuck;
    # the service exits so systemd restarts every thread cleanly. 0 disables.
    # Failure mode: blocked Modbus call post-power-outage where heartbeats
    # from other threads kept the MQTT watchdog satisfied (observed 2026-06-23).
    driver_poll_watchdog_s: float = 60.0
    log_level: str = "INFO"


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def _word(value) -> str:
    """A one-word setting (off / on / always …).  YAML 1.1 reads a bare off /
    no as False and on / yes as True, so put those back as the words."""
    if value is False:
        return "off"
    if value is True:
        return "on"
    return str(value).strip().lower()


def load(path: str = "config.yaml") -> ServiceConfig:
    """Load configuration from YAML file, falling back to defaults."""
    if not os.path.exists(path):
        return ServiceConfig()

    with open(path) as fh:
        raw = yaml.safe_load(fh) or {}

    cfg = ServiceConfig()

    if "mqtt" in raw:
        m = raw["mqtt"]
        cfg.mqtt = MqttConfig(
            host=m.get("host", cfg.mqtt.host),
            port=m.get("port", cfg.mqtt.port),
            client_id=m.get("client_id", cfg.mqtt.client_id),
            keepalive=m.get("keepalive", cfg.mqtt.keepalive),
        )

    if "influx" in raw:
        i = raw["influx"]
        cfg.influx = InfluxConfig(
            url=i.get("url", cfg.influx.url),
            token=i.get("token", cfg.influx.token),
            org=i.get("org", cfg.influx.org),
            bucket=i.get("bucket", cfg.influx.bucket),
            enabled=i.get("enabled", cfg.influx.enabled),
        )

    if "plc" in raw:
        p = raw["plc"]
        cfg.plc = PlcConfig(
            host=p.get("host", cfg.plc.host),
            port=p.get("port", cfg.plc.port),
            unit_id=p.get("unit_id", cfg.plc.unit_id),
            poll_interval=p.get("poll_interval", cfg.plc.poll_interval),
            timeout=p.get("timeout", cfg.plc.timeout),
            pv_stale_s=float(p.get("pv_stale_s", cfg.plc.pv_stale_s)),
            pv_min_k=float(p.get("pv_min_k", cfg.plc.pv_min_k)),
            pv_max_k=float(p.get("pv_max_k", cfg.plc.pv_max_k)),
            pv_safe_surrogate_k=float(p.get("pv_safe_surrogate_k", cfg.plc.pv_safe_surrogate_k)),
            sp_safe_surrogate_k=float(p.get("sp_safe_surrogate_k", cfg.plc.sp_safe_surrogate_k)),
            pv_interlock_writes_pv=bool(p.get("pv_interlock_writes_pv", cfg.plc.pv_interlock_writes_pv)),
            pid_stuck_off_delta_k=float(p.get("pid_stuck_off_delta_k", cfg.plc.pid_stuck_off_delta_k)),
            pid_stuck_off_output_pct=float(p.get("pid_stuck_off_output_pct", cfg.plc.pid_stuck_off_output_pct)),
            pid_stuck_off_s=float(p.get("pid_stuck_off_s", cfg.plc.pid_stuck_off_s)),
            pid_stuck_off_remedy=str(p.get("pid_stuck_off_remedy", cfg.plc.pid_stuck_off_remedy)).strip().lower(),
            pid_rescue_holdoff_s=float(p.get("pid_rescue_holdoff_s", cfg.plc.pid_rescue_holdoff_s)),
            pid_integrator_guard=bool(p.get("pid_integrator_guard", cfg.plc.pid_integrator_guard)),
            pv_startup_grace_s=float(p.get("pv_startup_grace_s", cfg.plc.pv_startup_grace_s)),
            restore_pneumatic=bool(p.get("restore_pneumatic", cfg.plc.restore_pneumatic)),
            pi_watchdog_s=float(p.get("pi_watchdog_s", cfg.plc.pi_watchdog_s)),
            # YAML reads a bare `off` as False; take it as meant.
            pi_loss_heaters=_word(p.get("pi_loss_heaters", cfg.plc.pi_loss_heaters)),
            ln2_backstop=_word(p.get("ln2_backstop", cfg.plc.ln2_backstop)),
            ln2_backstop_open_above_k=float(p.get("ln2_backstop_open_above_k",
                                                  cfg.plc.ln2_backstop_open_above_k)),
            ln2_backstop_close_below_k=float(p.get("ln2_backstop_close_below_k",
                                                   cfg.plc.ln2_backstop_close_below_k)),
            ln2_backstop_max_open_s=float(p.get("ln2_backstop_max_open_s",
                                                cfg.plc.ln2_backstop_max_open_s)),
            ln2_backstop_min_gap_s=float(p.get("ln2_backstop_min_gap_s",
                                               cfg.plc.ln2_backstop_min_gap_s)),
        )

    if "omega" in raw:
        o = raw["omega"]
        cfg.omega = OmegaConfig(
            enabled=bool(o.get("enabled", cfg.omega.enabled)),
            port=str(o.get("port", cfg.omega.port)),
            baud_rate=int(o.get("baud_rate", cfg.omega.baud_rate)),
            stop_bits=int(o.get("stop_bits", cfg.omega.stop_bits)),
            modbus_address=int(o.get("modbus_address", cfg.omega.modbus_address)),
            poll_interval_s=float(o.get("poll_interval_s", cfg.omega.poll_interval_s)),
            timeout_s=float(o.get("timeout_s", cfg.omega.timeout_s)),
            channels=list(o.get("channels", []) or []),
        )

    if "nge" in raw:
        n = raw["nge"] or {}
        cfg.nge = NgeConfig(
            enabled=bool(n.get("enabled", cfg.nge.enabled)),
            resource=str(n.get("resource", cfg.nge.resource)),
            serial=str(n.get("serial", cfg.nge.serial) or ""),
            timeout_s=float(n.get("timeout_s", cfg.nge.timeout_s)),
            poll_interval_s=float(n.get("poll_interval_s", cfg.nge.poll_interval_s)),
            hold=bool(n.get("hold", cfg.nge.hold)),
            disable_auto_off=bool(n.get("disable_auto_off", cfg.nge.disable_auto_off)),
            resume_max_age_s=float(n.get("resume_max_age_s", cfg.nge.resume_max_age_s)),
            default_voltage_v=float(n.get("default_voltage_v", cfg.nge.default_voltage_v)),
            default_current_a=float(n.get("default_current_a", cfg.nge.default_current_a)),
            max_voltage_v=float(n.get("max_voltage_v", cfg.nge.max_voltage_v)),
            max_current_a=float(n.get("max_current_a", cfg.nge.max_current_a)),
        )

    if "turbovac" in raw:
        t = raw["turbovac"] or {}
        pumps = {}
        for name, pc in (t.get("pumps") or {}).items():
            pc = pc or {}
            pumps[str(name)] = TurbovacPumpConfig(
                label=str(pc.get("label") or ""),
                # str(): an unquoted serial number in the YAML arrives as an int
                serial=str(pc.get("serial") or "").strip(),
                # `is True`, as for allow_control: only a literal YAML true
                keep_command=pc.get("keep_command", False) is True,
            )
        cfg.turbovac = TurbovacConfig(
            enabled=bool(t.get("enabled", cfg.turbovac.enabled)),
            # `is True`: only a literal YAML true switches pump control on.
            allow_control=t.get("allow_control", cfg.turbovac.allow_control) is True,
            resume_max_s=float(t.get("resume_max_s", cfg.turbovac.resume_max_s)),
            poll_interval_s=float(t.get("poll_interval_s", cfg.turbovac.poll_interval_s)),
            timeout_s=float(t.get("timeout_s", cfg.turbovac.timeout_s)),
            slow_interval_s=float(t.get("slow_interval_s", cfg.turbovac.slow_interval_s)),
            pumps=pumps,
        )

    if "level_probe" in raw:
        lp = raw["level_probe"] or {}
        cfg.level_probe = LevelProbeConfig(
            enabled=bool(lp.get("enabled", cfg.level_probe.enabled)),
            port=str(lp.get("port", cfg.level_probe.port)),
            usb_id=str(lp.get("usb_id", cfg.level_probe.usb_id)),
            identify_s=float(lp.get("identify_s", cfg.level_probe.identify_s)),
            baud_rate=int(lp.get("baud_rate", cfg.level_probe.baud_rate)),
            timeout_s=float(lp.get("timeout_s", cfg.level_probe.timeout_s)),
            vessel=str(lp.get("vessel", cfg.level_probe.vessel)),
            pwm_max=int(lp.get("pwm_max", cfg.level_probe.pwm_max)),
            v_ref=float(lp.get("v_ref", cfg.level_probe.v_ref)),
            stale_s=float(lp.get("stale_s", cfg.level_probe.stale_s)),
        )

    if "scale" in raw:
        sc = raw["scale"] or {}
        d = cfg.scale
        cfg.scale = ScaleConfig(
            enabled=bool(sc.get("enabled", d.enabled)),
            port=str(sc.get("port", d.port)),
            usb_id=str(sc.get("usb_id", d.usb_id)),
            baud_rate=int(sc.get("baud_rate", d.baud_rate)),
            unit=str(sc.get("unit", d.unit)),
            name=str(sc.get("name", d.name)),
            poll_interval_s=float(sc.get("poll_interval_s", d.poll_interval_s)),
            timeout_s=float(sc.get("timeout_s", d.timeout_s)),
            identify_s=float(sc.get("identify_s", d.identify_s)),
            stale_s=float(sc.get("stale_s", d.stale_s)),
            window_s=float(sc.get("window_s", d.window_s)),
            min_samples=int(sc.get("min_samples", d.min_samples)),
            max_tare_kg=float(sc.get("max_tare_kg", d.max_tare_kg)),
        )

    if "autovalve" in raw:
        av = raw["autovalve"]
        vessels = {}
        for name, vc in av.get("vessels", {}).items():
            vessels[name] = VesselAutofillConfig(
                level_high=vc.get("level_high", 2.5),
                level_low=vc.get("level_low", 0.5),
                fill_timeout_s=vc.get("fill_timeout_s", 600),
            )
        cfg.autovalve = AutovalveConfig(
            enabled=av.get("enabled", True),
            vessels=vessels or cfg.autovalve.vessels,
        )

    if "labjack" in raw:
        cfg.labjack = raw["labjack"]

    cfg.heartbeat_interval = raw.get("heartbeat_interval", cfg.heartbeat_interval)
    cfg.watchdog_timeout_s = float(raw.get("watchdog_timeout_s", cfg.watchdog_timeout_s))
    cfg.driver_poll_watchdog_s = float(raw.get("driver_poll_watchdog_s", cfg.driver_poll_watchdog_s))
    cfg.log_level = raw.get("log_level", cfg.log_level)

    return cfg
