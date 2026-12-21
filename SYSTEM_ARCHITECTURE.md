# xsphere Slow Control System — Architecture & Development Reference

**Last updated:** 2026-04-12  
**Status:** Architecture planning phase — system is operational; improvements in design

---

## 1. Experiment Overview

The xsphere experiment optically or magnetically traps frozen xenon microspheres in a cryogenic vacuum chamber. Xenon gas is blown through a cooled sintered mesh nozzle, liquefying into droplets that are injected into the trapping chamber. Once trapped, the droplets are frozen by reducing chamber pressure, and the walls are cooled further to minimize radiative heat load on the frozen particle.

A key open challenge is convective airflow ("wind") inside the xenon chamber that disrupts trapping. Controlling vertical and longitudinal temperature gradients across the chamber is the primary tool for suppressing this wind. Systematic exploration of the gradient parameter space — guided by optical wind measurements from cameras — is a central experimental goal driving the slow control development.

---

## 2. Physical System

### 2.1 Cryogenic Assembly

All cryogenic components reside inside an **outer vacuum chamber**:

```
Outer Vacuum Chamber
├── LN2 Vessel
│   ├── Coaxial FDC1004 liquid level sensor
│   ├── RTD: LN2 vessel base (PLC RTD module)
│   ├── Thermocouple (K): vessel top
│   ├── Thermocouple (K): vessel bottom
│   ├── Aluminum block (bottom of vessel)
│   │   ├── Copper braids → Top Clamp
│   │   ├── Copper braids → Bottom Clamp
│   │   └── Copper braids → Nozzle Clamp / Aluminum Disk
│   ├── Top Clamp (around Xe cube top)
│   │   ├── RTD: clamp body, Xe-cube side (Omega)
│   │   ├── Thermocouple (K): vessel side of braid (Omega)
│   │   └── Heater: 36W DC resistive (SSR + PLC PWM) — PID Zone 2
│   └── Bottom Clamp (around Xe cube bottom)
│       ├── RTD: clamp body, Xe-cube side (Omega)
│       ├── Thermocouple (K): vessel side of braid (Omega)
│       └── Heater: 36W DC resistive (SSR + PLC PWM) — PID Zone 1
│
└── Xenon Cube (2.75" CF cube, 5 viewports + 1 nipple)
    ├── RTD: cube top — primary feedback for Zone 2 (PLC RTD module)
    ├── RTD: cube bottom — primary feedback for Zone 1 (PLC RTD module)
    ├── RTD: nozzle region — primary feedback for Zone 3 (PLC RTD module)
    ├── Aluminum Disk (on Xe fill flange, back of cube)
    │   ├── Copper braids → LN2 vessel
    │   └── Heater: 36W DC resistive (SSR + PLC PWM) — PID Zone 3
    └── Nozzle (sintered mesh, cooled to LXe temp)
        └── Connected to gas handling system via convoluted bellows
```

**Gradient control philosophy:**  
- Zone 1 (bottom clamp + bottom cube RTD): controls vertical bottom temperature  
- Zone 2 (top clamp + top cube RTD): controls vertical top temperature  
- (Zone 1 is HTR1 / Y004 / NGE ch 1 / PLC RTD5 / LJ RTD2.  Until 2026-10-15 the software
  called it "top" — the top/bottom names were the wrong way round.)  
- Zone 3 (aluminum disk + nozzle RTD): controls longitudinal / nozzle temperature  
- Vertical gradient ΔT = T_bottom − T_top is the primary wind-suppression parameter  
- Longitudinal gradient controls liquification efficiency at the nozzle

**Preferred feedback:** RTDs embedded in the Xe cube walls (actual Xe temperature), not the clamp RTDs. Either can be used as the PID process variable.

**Typical operating temperatures:** ~165 K (LXe) and below.

**Future sensor upgrade:** Replace K-type thermocouples with differential thermocouple gradiometers — both junctions on the Xe cube faces (e.g., east/west) to directly measure ΔT across the cube rather than absolute temperature at each location.

### 2.2 Temperature Sensor Assignment

| Channel | Sensor Type | Location | Readout |
|---|---|---|---|
| 1 | RTD | Xe cube top | PLC RTD module |
| 2 | RTD | Xe cube bottom | PLC RTD module |
| 3 | RTD | Xe cube nozzle region | PLC RTD module |
| 4 | RTD | LN2 vessel base | PLC RTD module |
| 5 | RTD | Top clamp (Xe-cube side) | Omega RDXL6SD |
| 6 | RTD | Bottom clamp (Xe-cube side) | Omega RDXL6SD |
| 7 | K-type TC | LN2 vessel top | Omega RDXL6SD |
| 8 | K-type TC | LN2 vessel bottom | Omega RDXL6SD |
| 9 | K-type TC | Top clamp (vessel side of braid) | Omega RDXL6SD |
| 10 | K-type TC | Bottom clamp (vessel side of braid) | Omega RDXL6SD |

Omega RDXL6SD-USB: 6 channels, fully utilized (2 RTD + 4 TC).

### 2.3 Heater / Actuator Summary

| Zone | Heater | Power | Drive | PID Feedback (preferred) | PID Feedback (alt) |
|---|---|---|---|---|---|
| 1 (bottom) | Bottom clamp | 36 W DC | DIN SSR + PLC PWM | Xe cube bottom RTD | Bottom clamp RTD |
| 2 (top) | Top clamp | 36 W DC | DIN SSR + PLC PWM | Xe cube top RTD | Top clamp RTD |
| 3 (nozzle) | Aluminum disk | 36 W DC | DIN SSR + PLC PWM | Xe cube nozzle RTD | — |

All PID loops run on the CLICK Plus PLC. PID tuning, setpoints, and process variable source are written via Modbus register values.

**Heater supply.** The DC side of the three SSRs is an R&S NGE103 (3 × 0–32 V / 0–3 A), NGE channel *n* → heater *n* (1 = top, 2 = bottom, 3 = nozzle), on USB-TMC into xbox-pi and looked after by `NgeDriver` (`slowcontrol/drivers/nge.py`). Things that matter when reading the numbers:

- **33.6 W per channel**, less than the 36 W the heaters are rated for. The supply caps the current limit at 33.6 W ÷ V with no error — 1.400 A at 24 V, whatever is requested — so a 16 Ω (36 W at 24 V) heater runs in constant current at about 22.4 V / 1.4 A / 31 W while its SSR is closed.
- **Over-power protection ships enabled at that same 33.6 W** and switches the channel off rather than limiting; the electronic fuse does likewise at the current limit, and OVP at its voltage level. The driver keeps OPP and the fuse off and the OVP level at its 32.5 V maximum (`nge.disable_auto_off`).
- **A channel delivers power when its arm flag (`OUTP:SEL`) and the master switch (`OUTP:GEN`) are both on.** `OUTP ON` on one channel raises the master and with it every other armed channel, so the driver always writes all three arm flags and then the master.
- **After a mains interruption** the supply comes up with every output off and its setpoints reloaded from memory M1. With *hold* on, the driver rewrites the setpoints and switches the held channels back on.

The measurements behind this (firmware 1.40) are in the driver's module docstring; `slowcontrol/drivers/nge_sim.py` reproduces them for offline tests.

### 2.4 LN2 Supply & Distribution

```
Portable LN2 Dewar (on mass scale, RS-232) [future integration]
    └── Manifold
         ├── Solenoid Valve 1 (PLC) → Cryostat LN2 vessel
         ├── Solenoid Valve 2 (PLC) → Primary Xe bottle cryoflask
         └── Solenoid Valve 3 (PLC) → Ballast bottle cryoflask
```

**PLC fill control logic (per vessel):**
- **Manual open/close:** Operator command
- **Auto-close:** Triggers when level sensor reads full (or other conditions)
- **Auto-open:** Triggers when level sensor reads low (also arms auto-close)
- Safety: auto-open always activates auto-close watchdog

---

## 3. Gas Handling System

### 3.1 Xenon Flow Path

```
[Xe Cube]
    └── tube
         └── [Valve A] ── convoluted bellows ── [Valve B]
                                                     └── 4-way CROSS (A)
```

**From Cross A — three paths:**

**Path 1 (downward — gauges & pump):**
```
Cross A
  └── Setra 225 #1 (0–10V, Xe cube pressure)
  └── PenningVAC #1 full-range (0–10V, split: pumping stand + ADS1115)
  └── 2.75" CF Tee
       ├── PenningVAC full-range gauge
       └── Bellows hand valve
            └── [RGA: SRS 200, serial → DAQ computer] + [Leybold turbo pumping stand]
  └── Valve → [Gas Purifier] → Valve ──┐
                                        │ (join at tee)
```

**Path 2 (bypass — around purifier):**
```
Cross A
  └── Bypass Valve ────────────────────┘ (join at tee behind purifier)
                                        │
                                   Valve → CROSS (B)
```

**Cross B — supply bottles:**
```
Cross B
  ├── Setra 225 #2 (0–10V, primary bottle pressure)
  ├── Valve → [Primary Xe Bottle, 1L, ~3 bar]
  │              (surrounded by cryoflask with LN2 level sensor)
  └── Valve → Setra 225 #3 (0–10V) → [Secondary Xe Bottle, 4L, 50 bar]
                                        (regulator on bottle, manual cryohose for recovery)
```

**Path 3 (ballast — from Cross A):**
```
Cross A
  └── Hand Valve → Needle Valve → [Ballast Bottle, 1L, normally empty]
                                    (cryoflask with LN2 level sensor)
```

### 3.2 Safe Operating Condition

After transferring xenon to the Xe cube in liquid form: open valves to primary bottle and ballast. The combined volume (1L primary at ~3 bar + 1L ballast) provides sufficient buffer that if cooling is lost and xenon vaporizes, system pressure remains below burst disk rating. This is the walk-away-safe configuration — no automated recovery system required at current xenon inventory.

**Future upgrade path:** If a gas regulator is added between primary bottle and fill path (enabling continuous-flow fill of significantly more liquid), automated recovery via pneumatic valves would be required. This is not currently planned but is tracked as a possible upgrade.

### 3.3 Gas Handling Sensors (ESP32)

All analog sensors → ADS1115 (two I2C ADCs) on GHS ESP32:

| Sensor | Type | Signal | Notes |
|---|---|---|---|
| Setra 225 #1 | Pressure (manometer) | 0–10V → ADS1115 | Xe cube pressure |
| Setra 225 #2 | Pressure (manometer) | 0–10V → ADS1115 | Primary Xe bottle |
| Setra 225 #3 | Pressure (manometer) | 0–10V → ADS1115 | Backup Xe bottle |
| PenningVAC #1 | Full-range vacuum | 0–10V → ADS1115 | GHS vacuum (split to stand) |
| PenningVAC #2 | Full-range vacuum | 0–10V → ADS1115 | Outer vacuum (split to stand) |
| BMP3XX | Barometer + temp | I2C | Ambient on GHS panel |
| DHT11 | Humidity + temp | GPIO | Ambient on GHS panel |

ESP32 publishes JSON payloads via MQTT to Mosquitto broker on xbox-pi.

### 3.4 Liquid Level Sensors (FDC1004)

Three coaxial capacitance probes, each connected to a dedicated FDC1004 IC on an ESP32:

| Vessel | Purpose |
|---|---|
| Cryostat LN2 vessel | Monitor + trigger autofill (solenoid valve 1) |
| Primary Xe bottle cryoflask | Monitor LN2 level for cryo-recovery |
| Ballast bottle cryoflask | Monitor LN2 level for cryo-recovery |

### 3.5 Pumping

- **GHS pump:** Leybold turbo-based pumping stand (manual gate valve between turbo and system). It pumps the gas handling system, science chamber included. The turbo is a TURBOVAC 90 i (cat. no. 810041V1000, pump serial 31003077799): 1200 Hz = 72,000 rpm at full speed, 24 V DC drive.
- **Outer vacuum pump:** Same model Leybold stand (manual gate valve). Its turbo is a second TURBOVAC 90 i, pump serial 31003045053.
- **Monitoring and start / stop:** each turbo's frequency converter has a USB port (CDC serial, USS protocol, 19200 8E1) that goes to xbox-pi, where `TurbovacDriver` (`slowcontrol/drivers/turbovac.py`) reads it every 2 s: rotor frequency and setpoint, motor current, supply voltage, drive power, motor / bearing / converter temperature, operating state, warnings, operating hours and the pump's error memory. With `turbovac.allow_control` it also starts and stops a pump from the Control page. Things that matter when reading the numbers or pressing the buttons:
  - **Three control words, one write.** Every telegram the driver can build but one is a parameter read carrying one of three control words: `0x0000` (leave the pump to whatever else commands it), `0x0401` (bus has control — run) and `0x0400` (bus has control — stop). The one write is parameter 182 set to 0 or to its factory 100 (below). No speed setpoint, no error reset, no outputs, nothing saved in the pump. A pump's *mode* is `local` ("release" on the page), `on` or `off`; while it is `on` or `off` every telegram to it, the reads included, carries that word. Mode commands are acted on only while the driver's gate is open (`enable control` on the Control page; shut at every service start; xsphere/status/turbo_control).
  - **Who commands a pump:** its RS 485 bus, then USB, then its X1 start input (pins 7-8 closed = run, open = stop). Both stands are Leybold **TURBOLAB Core**s, whose controller is the RS 485 master: while its 9-pin lead is in, the Core's START key runs the pump and USB can only read (seen 2026-10-12: the pumps took no notice of a correct start telegram, captured on the wire). The outer pump's lead has been out since then and the GHS pump's since 2026-10-14, so the slow control starts and stops both; with nothing on X1, "released" means stopped. The Core then no longer switches that pump's backing pump.
  - **Holding is not locking — unless the pump keeps the command.** A converter that stops hearing bit 10 hands control back to the next source down after parameter 182 (10 s as delivered; fallback word 179 = 0), and a power cycle clears the control bits. So a pump held OFF from the Control page starts again if the Pi goes quiet and what is below says run. With `keep_command` (both pumps), the service sets parameter 182 to 0 while the pump is held — "a change of the control right is inhibited" — so the pump keeps its last command with the Pi down; releasing it puts 100 back first. After a service restart a hold is taken up again if the pump was out of touch for less than `turbovac.resume_max_s` (120 s; `slowcontrol/turbovac_state.json`) or still reports the bus in control, and never on a pump with a different serial number.
  - **A pump is recognised by its own serial number** (parameter 355 = the nameplate; `turbovac.pumps` in `config.yaml`). Both converters report the same USB serial number and `/dev/ttyACM*` follows plug-in order, so nothing on the USB side tells them apart.
  - **The converter's USB side is powered by the pump's 24 V supply — and, with that cut, by the rotor running down** (the motor acts as a generator). A pump whose supply is cut reads "decelerating" on USB for a while and then "not connected".
  - **"Normal operation"** means at or above 90 % of the setpoint frequency (parameter 25). The pump's own limits: bearing warning 55 °C / error 61 °C, motor warning 80 °C / error 100 °C, converter warning 60 °C / error 65 °C.
- **RGA:** SRS 200, serial connection to DAQ computer — out of scope for slow control

---

## 4. Network & Compute

### 4.1 Machine Inventory

| Hostname | Hardware | Role | IP |
|---|---|---|---|
| xbox-pi | Raspberry Pi | Server: MQTT, InfluxDB, Node-RED, Portainer | 192.168.8.116 |
| xbox-DAQ | Desktop | Primary DAQ, PLC programming interface, RGA | (static) |
| xbox-PLC | CLICK Plus PLC | Automation, PID, valve control | (static) |
| xbox-radio | GL-SFT1200 router | Local network hub, SSID "xbox-radio" | 192.168.8.1 |

**Local network:** 192.168.8.x, WiFi SSID "xbox-radio"  
**Remote access:** Yale VPN + SSH tunnel through router  
**Port forwarding (2500–2534):** MQTT (1883), Node-RED, InfluxDB, Portainer, SSH

### 4.2 Software Stack (Current)

Running on xbox-pi via **IOTstack** (Docker Compose):

| Service | Container | Purpose |
|---|---|---|
| Mosquitto | `mosquitto` | MQTT broker, port 1883 |
| InfluxDB 2.x | `influxdb` | Time-series database |
| Node-RED | `nodered` | Flow programming, dashboard, data parsing |
| Portainer | `portainer` | Container management UI |

Additional systemd services on xbox-pi (outside Docker):
- `RDXL6SD-mqtt.service` — Omega temperature logger (Python, pymodbus serial → MQTT)

### 4.3 PLC

- **Model:** CLICK Plus (C2-series)
- **Built-in:** Ethernet port with native Modbus TCP support
- **Modules:** Node-RED module (installed), Modbus module (installed, not in active use)
- **Programming:** Ladder logic on DAQ computer via CLICK programming software
- **Key functions:** 3× PID loops (heaters), 3× solenoid valve control (LN2 manifold), RTD module readout

---

## 5. Current Data Pipeline

All device data currently flows through the same pattern:

```
[Device] → MQTT (publish) → Mosquitto (xbox-pi) → Node-RED (RPi) → InfluxDB 2.x
```

Specific flows:
- **PLC:** PLC Node-RED module → MQTT → RPi Node-RED parse → InfluxDB
- **Omega:** Python service (`RDXL6SD-mqtt.service`) → MQTT `RDXL6SD/temps` → RPi Node-RED parse → InfluxDB
- **GHS ESP32:** ESP32 firmware → MQTT → RPi Node-RED parse → InfluxDB
- **Level sensors:** ESP32 firmware → MQTT → RPi Node-RED parse → InfluxDB

**Current monitoring:** InfluxDB browser UI  
**Current control:** PLC interface on DAQ computer + RPi Node-RED inject nodes  
**Current dashboard:** Minimal Node-RED dashboard (3 solenoid valve buttons only)

---

## 6. Proposed Architecture

### 6.1 Overview

```
┌──────────────────────────────────────────────────────────────────┐
│                    HARDWARE / FIRMWARE LAYER                      │
│                                                                    │
│  CLICK Plus PLC          ESP32 (GHS)         ESP32s (Level)       │
│  - Ladder logic          - ADS1115           - FDC1004 ×3         │
│  - 3× PID (heaters)      - DHT11, BMP3XX     - Coaxial probes     │
│  - 3× solenoid valves    - 5 pressure gauges                      │
│  - 4× RTD readout        → MQTT                                   │
│  → Modbus TCP + MQTT                                              │
│                                                                    │
│  Omega RDXL6SD-USB                                                │
│  - 4 K-type TC + 2 RTD                                           │
│  → Python service → MQTT                                          │
└────────────────────────────────┬─────────────────────────────────┘
                                 │ MQTT
                    ┌────────────▼──────────────┐
                    │   Mosquitto MQTT Broker    │
                    │   xbox-pi :1883            │
                    └──┬─────────────┬──────────┘
                       │             │
          ┌────────────▼───┐   ┌─────▼──────────────────────────┐
          │   Telegraf     │   │   Python Slow Control Service   │
          │   MQTT→InfluxDB│   │   (xbox-pi, systemd service)   │
          └────────┬───────┘   │                                │
                   │           │  Drivers                       │
          ┌────────▼───────┐   │  - PLC (Modbus TCP, direct)    │
          │  InfluxDB 2.x  │   │  - Omega (already running)     │
          └────────┬───────┘   │  - Scale RS-232 (future)       │
                   │           │  - Turbo pumps (USB, on/off)   │
          ┌────────▼───────┐   │                                │
          │    Grafana     │   │  Controllers                   │
          │  (monitoring)  │   │  - PID wrapper + gradient mgr  │
          └────────────────┘   │  - Autovalve state machine      │
                               │  - Interlocks / safety         │
                               │                                │
                               │  Plugins                       │
                               │  - Temp gradient scanner       │
                               │  - Future experiment modules   │
                               └────────────┬───────────────────┘
                                            │ MQTT (commands + status)
                               ┌────────────▼───────────────────┐
                               │   Node-RED Dashboard (web)     │
                               │   Multi-user, remote access    │
                               │                                │
                               │  • Real-time temp display      │
                               │  • Solenoid valve buttons      │
                               │  • Autovalve enable/disable    │
                               │  • PID setpoint controls       │
                               │  • Gradient config dropdowns   │
                               │  • Plugin activation panel     │
                               │  • Service heartbeat / alerts  │
                               └────────────────────────────────┘
```

### 6.2 Key Design Decisions

**Python service talks to PLC via Modbus TCP directly**  
The CLICK Plus PLC's built-in Ethernet port supports Modbus TCP natively. The Python service uses `pymodbus` to read RTD register values and write PID setpoints without going through Node-RED. The PLC Node-RED module remains available for manual override and debugging.

**Telegraf replaces Node-RED for data ingestion**  
Node-RED is removed from the critical data path. Telegraf's MQTT consumer plugin subscribes to all sensor topics and writes directly to InfluxDB. This makes the data pipeline more robust (Telegraf is purpose-built for this), removes a single point of failure, and simplifies Node-RED to a pure UI/control layer.

**Node-RED is the web operations panel**  
Node-RED's browser-accessible dashboard is the right tool for multi-user remote operations: it requires no client install, supports simultaneous users, and can be accessed from home via VPN. The dashboard is rebuilt with a proper operator interface. Node-RED does not contain business logic — it only sends commands to the Python service via MQTT and displays incoming status/data.

**Python service handles all control logic**  
Complex logic — gradient abstraction, state machines, interlocks, plugin modules — lives in Python. This is maintainable, testable, version-controlled, and easier for future developers than deep Node-RED function node chains.

**Grafana replaces InfluxDB browser for monitoring**  
Grafana connects to the existing InfluxDB 2.x instance and provides a proper monitoring dashboard accessible remotely. Historical data, multi-panel layouts, and alerting are all significantly better than the raw InfluxDB UI.

### 6.3 Gradient Control Abstraction

A key usability improvement. Currently, setting a 5 K vertical gradient requires manually rewiring a PLC register to set the bottom PID's process variable to `top_RTD + 5`. This will be replaced with a clean interface:

- Operator selects gradient mode: "Top–Bottom ΔT = 5 K"
- Python service computes the correct PV source and setpoint, writes to PLC registers
- Node-RED dashboard exposes this as a dropdown + numeric field

Supported gradient configurations:
- Vertical gradient (Zone 1 vs Zone 2): ΔT = T_bottom − T_top
- Longitudinal gradient (Zone 3 vs Zone 1 or 2): ΔT = T_nozzle − T_top or T_bottom
- Direct setpoint mode (absolute temperature on any zone)

### 6.4 Plugin Architecture

Modeled on the usphere-DAQ pattern. Each plugin is a self-contained Python module that:
- Registers itself with the service core
- Subscribes to relevant MQTT data topics
- Publishes commands or status via MQTT
- Can be activated/deactivated from the Node-RED dashboard

**Planned plugins:**
- `gradient_scanner` — Sweeps vertical and longitudinal gradient parameter space, records wind response from camera analysis scripts
- `autovalve` — LN2 fill state machine (already exists in PLC; Python wrapper adds monitoring and override)

**Future plugins:**
- `scale_reader` — LN2 dewar mass scale (RS-232)
- `pump_monitor` — Leybold pumping stand status. Done, as a driver rather than a plugin: `TurbovacDriver` (see §3.5)

### 6.5 MQTT Topic Schema (slowcontrol-v2)

This is the schema consumed by Telegraf (`telegraf/telegraf.conf`) and published
by the Python service, the Omega logger, the GHS ESP32, and the FDC1004 level
boards.  All sensor/status payloads are JSON.

```
# ── Sensors (Telegraf ingests these) ──────────────────────────────────────
xsphere/sensors/temperature/{source}/{type}/{channel}   {"value_k": <f>, "value_c": <f>}
    source : plc | omega        type : rtd | tc        channel : 1-4
xsphere/sensors/pressure/{source}/{gauge}/{channel}     {"value": <mbar>}
    source : ghs   gauge : setra        channel : 1-2
xsphere/sensors/vacuum/{source}/{channel}               {"value": <mbar>}
    source : ghs                channel : 1-2   (PenningVAC full-range)
xsphere/sensors/environment/{location}/{parameter}      {"value": <f>}
    location : ghs   parameter : temperature | humidity | baro_pressure
xsphere/sensors/level/{vessel}                          {"raw": <f>, "filtered": <f>}
    vessel : cryostat | primary_xe | ballast    (FDC1004, pF; scaling done in Python)
xsphere/sensors/level_probe/{vessel}                    {"voltage_v","pwm","count"}   cryostat LN2 level probe read over USB by the Pi (every ~3.5 s);
                                                        voltage_v goes to PLC DF333.  Link state: xsphere/status/level_probe/{vessel} (retained)
xsphere/sensors/scale/{name}                            {"gross_kg","gross_lb","tare_kg","tare_lb","ln_kg","ln_lb","samples","unstable"}
                                                        LN2 supply dewar on its platform scale (ScaleDriver, RS-232 → PL2303 → Pi), once a minute:
                                                        gross = median of the minute's stable readings, ln = gross − tare.  name : ln_dewar.
                                                        Live reading + tare: xsphere/status/scale/{name} (retained, 1 Hz).
                                                        Tare: xsphere/commands/scale/{name}/tare {"value", "unit": "kg"|"lb"}
xsphere/sensors/turbo/{pump}                            {"state","frequency_hz","setpoint_hz","current_a","voltage_v","power_w",
                                                         "motor_temp_c","bearing_temp_c","converter_temp_c","drive_on","normal","turning",
                                                         "accelerating","decelerating","fault","warning","remote","status_word",
                                                         "warning_bits","operating_hours","start_count","error_count","last_error_code"}
    pump : ghs (gas handling system + science chamber) | outer (outer vacuum)
    state : stopped | accelerating | normal | running | decelerating | coasting | error
    (silent while the pump is unreachable or switched off at its supply)

# ── Status ────────────────────────────────────────────────────────────────
xsphere/status/service/heartbeat          {"uptime_s": <int>}                 (retained)
xsphere/status/pid/{zone}                  {"setpoint_k","pv_k","output_pct","kp","ki","kd"} (retained)
xsphere/status/valve/{vessel}              {"state","desired","auto_close","auto_open"}      (retained)
xsphere/status/pneumatic/{name}            {"state","desired","relay"}  1 = valve open / relay energised (retained)
xsphere/status/pneumatic_control           {"enabled","since_utc","refused","last_refused"}  gate on the pneumatic valve commands (retained)
xsphere/status/nge                         {"connected","hold","master","model","serial","firmware","error","event",…}  heater supply (retained; not ingested by Telegraf)
xsphere/status/nge/{channel}               {"output","desired","armed","voltage_set_v","current_limit_a","voltage_v","current_a","power_w","mode","trip","dropouts",…}
    channel : 1 | 2 | 3 (= heater n)   mode : off | cv | cc   trip : none | ovp | opp | fuse   (retained; silent while the supply is unreachable)
xsphere/status/turbo/{pump}                {"connected","label","pinned","configured_serial","pump_serial","product","catalog_no","firmware","port","error","event","warnings","last_error","last_error_hz","last_error_hours",…}
    turbo pump link, identity, error memory, mode (local | on | off) and watchdog (retained; not ingested by Telegraf)
xsphere/status/turbo_control               {"enabled","since_utc","refused","last_refused","control_allowed"}
    the gate in front of the turbo mode commands (retained; Telegraf measurement turbo_control)
xsphere/status/ghs_esp32                   {"uptime_s","rssi","ip"}            (device health; not ingested by Telegraf)
xsphere/status/level_{vessel}              {"uptime_s","rssi","ip","vessel"}   (device health; not ingested by Telegraf)
xsphere/alerts/{rule}                      # Interlock alerts

# ── Commands (Telegraf ignores these) ─────────────────────────────────────
xsphere/commands/pid/{zone}/setpoint       # Write PID setpoint (K)
xsphere/commands/pid/{zone}/pv_source      # Set PV source (e.g., "cube_top")
xsphere/commands/gradient/base             # Set gradient base setpoint (K)
xsphere/commands/gradient/vertical         # Set vertical ΔT (K)
xsphere/commands/gradient/longitudinal     # Set longitudinal ΔT (K)
xsphere/commands/valve/{vessel}/state      # Open/close solenoid valve
xsphere/commands/valve/{vessel}/auto_open  # Arm/disarm auto-open
xsphere/commands/valve/{vessel}/auto_close # Arm/disarm auto-close
xsphere/commands/pneumatic/{name}/state    # {"state": 1|0} open/close a pneumatic valve (ballast|pump|bottle) — only while control is enabled
xsphere/commands/pneumatic_control/enable  # {"enabled": true|false} enable / disable pneumatic valve control (comes up disabled)
xsphere/commands/nge/{channel}/output      # {"state": 1|0} heater supply channel on/off (literal 0/1 only)
xsphere/commands/nge/{channel}/voltage     # {"value_v": <V>}  0 … 32
xsphere/commands/nge/{channel}/current     # {"value_a": <A>}  0 … 3 (the supply caps it at 33.6 W / V)
xsphere/commands/nge/hold                  # {"enabled": true|false} keep the channels at their set state
xsphere/commands/turbo/{pump}/mode         # {"mode": "on"|"off"|"local"} hold a turbo running / stopped, or release it
                                           #   (acted on only while the turbo control gate is open)
xsphere/commands/turbo_control/enable      # {"enabled": true|false} open / shut that gate (shut at every service start)
xsphere/commands/gradient_scanner/start    # Start gradient scan
xsphere/commands/gradient_scanner/stop     # Stop gradient scan
```

PID zone naming: `top`, `bottom`, `nozzle`  
Vessel naming: `cryostat`, `primary_xe`, `ballast`

---

## 6b. PLC Register Map (Confirmed from ladder logic PDF + Node-RED flows)

### Hardware Modules (CLICK Plus rack)
| Slot | Module | Description |
|---|---|---|
| — | C2-01CPU-2 | CPU |
| Slot0 | C2-08D2-6V | 4× analog in (0–10V) + 2× analog out (0–10V) |
| Slot1 | C2-NRED | Node-RED module, IP 192.168.8.190, port 1880 |
| I/O 1 | C0-08TR | Relay outputs |
| I/O 2 | C0-04RTD | 4-channel RTD input (Pt100/Pt1000) |

**PLC CPU Modbus TCP:** Port1 = Modbus TCP, port 502, DHCP (gateway 192.168.8.1)

### RTD Inputs (read-only)
| Register | Physical channel | Sensor type | Location |
|---|---|---|---|
| DF1 | RTD ch1 | Pt100, –200 to 850°C | Xe cube top |
| DF2 | RTD ch2 | Pt100, –200 to 850°C | Xe cube bottom |
| DF3 | RTD ch3 | Pt100, –200 to 850°C | Xe cube nozzle |
| DF4 | RTD ch4 | Pt1000, –200 to 595°C | LN2 vessel base |

### Analog I/O (Slot0, C2-08D2-6V)
| Register | Direction | Signal | Use |
|---|---|---|---|
| DF201 | IN ch1 | 0–10V | TBD |
| DF202 | IN ch2 | 0–10V | TBD |
| DF203 | IN ch3 | 0–10V | Cryostat LN2 level sensor (raw) |
| DF204 | IN ch4 | 0–10V | TBD |
| DF205 | OUT ch1 | 0–10V | Analog output (TBD) |
| DF206 | OUT ch2 | 0–10V | Analog output (TBD) |

### Level Sensor Registers
| Register | Description | Notes |
|---|---|---|
| DF203 | Cryostat LN2 level (raw, 0–10) | From PLC ADC ch3 |
| DF303 | Cryostat LN2 level (filtered) | α=0.01 exponential filter applied by ladder |
| DF333 | Cryostat LN2 level, digital copy (V) | Written by Python service via Modbus TCP from the level probe's USB serial output (`LevelProbeDriver`): pwm / 255 × 3.3 V, the voltage the probe's analog output gives DF203. Not filtered by the ladder. The XV3 fill-status rungs act on DF303 **or** DF333 (< 1.0 → DS3 = 0, > 2.3 → DS3 = 1). Held at the last value if the probe goes quiet |
| DF251 | Ballast bottle level (raw, 0–10) | Written by Python service via Modbus TCP (was PLC Node-RED from MQTT `sensor/ch4_voltage`) |
| DF252 | Primary Xe bottle level (raw, 0–10) | Written by Python service via Modbus TCP (was PLC Node-RED from MQTT `sensor/ch5_voltage`) |
| DF254 | Age of the DF333 reading (s) | Written by Python service every poll: 0–4 while the probe is talking, climbs once it stops (9999 = nothing since the service started). For a ladder rung that should not trust a stale DF333 |
| DF351 | Ballast bottle level (filtered) | α=0.01 filter applied by ladder |
| DF352 | Primary Xe bottle level (filtered) | α=0.01 filter applied by ladder |

**Important:** The ladder logic uses DF351 and DF352 (filtered values) for XV1 and XV2 autofill decisions. The Python service must write fresh raw values to DF251/DF252 continuously so the PLC's filter stays current.

### Solenoid Valve Registers
| Register | Type | Description |
|---|---|---|
| X001 | Input bit (read) | XV1 coil state (actual energized state) |
| X002 | Input bit (read) | XV2 coil state |
| X003 | Input bit (read) | XV3 coil state |
| Y101 | Output bit (read) | XV1 output (SET=open, RST=close) |
| Y102 | Output bit (read) | XV2 output |
| Y103 | Output bit (read) | XV3 output |
| DS1001 | Integer (read) | XV1 present state (1=energized, 0=de-energized) |
| DS1002 | Integer (write) | XV1 desired state (1=open, 0=close) |
| DS1003 | Integer (read) | XV2 present state |
| DS1004 | Integer (write) | XV2 desired state |
| DS1005 | Integer (read) | XV3 present state |
| DS1006 | Integer (write) | XV3 desired state |
| DS1101 | Integer (write) | XV1 auto-close enable (1=on) |
| DS1102 | Integer (write) | XV1 auto-open enable (1=on) |
| DS1103 | Integer (write) | XV2 auto-close enable |
| DS1104 | Integer (write) | XV2 auto-open enable |
| DS1105 | Integer (write) | XV3 auto-close enable |
| DS1106 | Integer (write) | XV3 auto-open enable |
| DS151 | Integer (write) | Ballast pneumatic valve **relay** command (1 = energise Y105, anything else = off) |
| DS152 | Integer (write) | Pump pneumatic valve relay command → Y106 |
| DS153 | Integer (write) | Bottle pneumatic valve relay command → Y107 |
| Y105 | Output bit (read) | Ballast pneumatic valve relay. Valve is **normally open**: energised = closed |
| Y106 | Output bit (read) | Pump pneumatic valve relay. Valve is normally closed: energised = open |
| Y107 | Output bit (read) | Bottle pneumatic valve relay. Valve is **normally open**: energised = closed |

**Valve identity:**
- XV1 → Y101: ballast bottle LN2 fill (level sensor: DF351)
- XV2 → Y102: primary Xe bottle LN2 fill (level sensor: DF352)
- XV3 → Y103: cryostat LN2 vessel fill (level sensor: DF303)

**Pneumatic valves — gas handling (Y105–Y107).** Three relay-actuated gas
valves, on the ballast, the pump and the bottle. Each is one pair of ladder
rungs — `DS15x = 1` SETs the output, `DS15x ≠ 1` RSTs it — with no
present-state register, no X-input feedback, no auto-open/auto-close and no
timer. DS15x and Y10x describe the **relay**; the ballast and bottle valves are
normally open, so for those two an energised relay means a *closed* valve.

The PLC driver hides that: `xsphere/commands/pneumatic/{name}/state` takes
`{"state": 1}` for *valve open*, and `xsphere/status/pneumatic/{name}` reports
`state` and `desired` in valve terms plus `relay` as the raw Y output. The
sense per valve lives in one table, `PNEUMATIC_VALVES` in
`slowcontrol/drivers/plc.py`. With the PLC outputs off, ballast and bottle are
open and the pump valve is shut.

The open / close commands are gated: the driver refuses them unless pneumatic
valve control has been enabled (`xsphere/commands/pneumatic_control/enable`
`{"enabled": true}`, from the Control page's buttons) since the service
started — the gate is not persisted, and shutting it moves nothing. The gate,
when it was last switched, and the commands refused are on
`xsphere/status/pneumatic_control` (retained, republished with every poll;
Telegraf measurement `pneumatic_control`). The registry state
`pneumatic_control_enabled` has no control mapping, so a Sequencer program
cannot enable it.

Y output coils are addressed with a 32-per-slot stride, not by point number:
Y101 → coil 8224, Y105 → 8228, Y106 → 8229, Y107 → 8230 (0-based).

**Autofill thresholds (from ladder):**
- XV1/XV2: auto-close when level > 2.5; auto-open when level < 0.5 (timer: 600 s)
- XV3 (cryostat): auto-close when level > 2.5; auto-open when 0.25 < level < 0.8 (timer: 920 s, safety shutoff if timer expires while level empty)

### PID Registers (Float, read/write)

All temperatures in °C (PLC native). Python service converts to/from Kelvin.
Each PID owns 25 DF, 15 DS and 40 C addresses (CLICK help CL254); the offsets
are the same for all three. Values below were checked against the project's
PID setup and a read-only probe on 2026-10-25.

**HTR1 — Zone 1 (bottom clamp heater), PWM → Y004:** DF100-124, DS100-114, C100-139
| Register | Name | R/W | Description |
|---|---|---|---|
| DF100 | SP_Setpoint | R/W | Temperature setpoint |
| DF104 | Bias | R/W | The integrator (%), see docs/pid-windup.md |
| DF105 | P_Gain | R/W | Proportional gain Kp (published as `kp`) |
| DF106 | I_Reset | R/W | Reset **time** Ti in s (published as `ki`) |
| DF107 | D_Rate | R/W | Derivative **time** Td in s (published as `kd`) |
| DF108 | OUT_Control | R | Control output (0–100 %), recomputed each sample in Auto |
| DF109 / DF110 | CO limits | R/W | Output lower / upper limit (0 / 100 %) |
| DF111 | PV_ProcessRaw | R/W | The PID's PV input (written by the PV expression) |
| DF112 | PV_ProcessVar | R | Filtered PV (20 % filter) the loop uses |
| DS100 | PID_ErrorCode | R | 0 = no error; an error drops the loop to Manual |
| DS105 | Sample_Rate | R/W | Sample time, ms (3694) |
| C125 / C126 / C127 | IND_* | R | Manual / Auto / Autotune mode indication |

**HTR2 — Zone 2 (top clamp heater), PWM → Y003:** DF125-149, DS115-129, C140-179
| Register | Name | R/W | Description |
|---|---|---|---|
| DF125 | SP_Setpoint | R/W | Temperature setpoint |
| DF129 | Bias | R/W | Integrator (%) |
| DF130 | P_Gain | R/W | Kp |
| DF131 | I_Reset | R/W | Ti (s) |
| DF132 | D_Rate | R/W | Td (s) |
| DF133 | OUT_Control | R | Output (0–100 %) |
| DF134 / DF135 | CO limits | R/W | Output lower / upper limit |
| DF136 | PV_ProcessRaw | R/W | PV input (°C) |
| DF137 | PV_ProcessVar | R | Filtered PV (°C) |
| DS115 / DS120 | ErrorCode / Sample_Rate | R / R/W | Sample time 7259 ms |
| C165 / C166 / C167 | IND_* | R | Manual / Auto / Autotune indication |

**HTR3 — Zone 3 (nozzle/disk heater), PWM → Y002:** DF150-174, DS130-144, C180-219
| Register | Name | R/W | Description |
|---|---|---|---|
| DF150 | SP_Setpoint | R/W | Temperature setpoint |
| DF154 | Bias | R/W | Integrator (%) |
| DF155 | P_Gain | R/W | Kp |
| DF156 | I_Reset | R/W | Ti (s) |
| DF157 | D_Rate | R/W | Td (s) |
| DF158 | OUT_Control | R | Output (0–100 %) |
| DF159 / DF160 | CO limits | R/W | Output lower / upper limit |
| DF161 | PV_ProcessRaw | R/W | PV input (°C) |
| DF162 | PV_ProcessVar | R | Filtered PV (°C) |
| DS130 / DS135 | ErrorCode / Sample_Rate | R / R/W | Sample time 13202 ms |
| C205 / C206 / C207 | IND_* | R | Manual / Auto / Autotune indication |

(An earlier version of this table put the HTR3 setpoint at DF151 and its Bias
at DF155; the project file's PID setup has DFStart = DF150, so SP = DF150 and
Bias = DF154.)

**Mode commands (operator ladder rungs):** DF175 / DF177 / DF179 = 0 → Manual
request, 1 → Auto request; DF176 / DF178 / DF180 copy the last *request* (not
the PID's mode — a PID error drops a loop to Manual without changing them).
The driver publishes `mode` from the indication bits above.

**Coil addressing:** C relays start at Modbus coil 16384 (C1 = 016385, CLICK
help CL299). Until 2026-10-25 the driver used 0, so its C reads and writes
missed — the autotune and controller-type commands never reached the PLC.
They are now refused until they have an enable gate. `C107/C147/C187`
("controller type") only selects the autotune algorithm; the loops always run
P + I + D.

**PV interlock and integrator windup.** While the PV interlock is tripped the
driver writes SP ← 3 K and OUT ← 0 to all three PIDs every poll and writes
nothing else to them (no PV surrogate since 2026-10-25 — releasing the old
500 K surrogate wound the integrators below 0 % and held heaters off with PV
below SP). The driver also detects a loop held off by a wound-up integrator
(`stuck_off` in `xsphere/status/pid/<zone>`, alert
`xsphere/alerts/pid_stuck_off/<zone>`) and, by default, clears it with one
verified Manual → Auto toggle. See [docs/pid-windup.md](docs/pid-windup.md).

### Current MQTT Topics (existing schema, to be replaced)
| Topic | Direction | Content | Consumer |
|---|---|---|---|
| `sensor/ch4_voltage` | ESP32 → PLC NR | Ballast level raw | PLC Node-RED → DF251 |
| `sensor/ch5_voltage` | ESP32 → PLC NR | Primary bottle level raw | PLC Node-RED → DF252 |
| `PLC RTD` | PLC NR → RPi NR | RTD1–4 JSON | RPi Node-RED → InfluxDB |
| `PLC XV1/XV2/XV3` | PLC NR → RPi NR | Valve state JSON | RPi Node-RED → InfluxDB |
| `PLC PID1/PID2/PID3` | PLC NR → RPi NR | PID state JSON | RPi Node-RED → InfluxDB |
| `PLC ADC` | PLC NR → RPi NR | Analog inputs JSON | RPi Node-RED → InfluxDB |
| `RDXL6SD/temps` | Omega svc → RPi NR | TC+RTD JSON | RPi Node-RED → InfluxDB |

In the new architecture, all `PLC *` topics are replaced by the Python service reading via Modbus TCP directly and publishing to `xsphere/sensors/...`. The `sensor/ch4_voltage` and `sensor/ch5_voltage` topics are replaced by the new `xsphere/sensors/level/...` schema, with the Python service responsible for writing values to DF251/DF252.

---

## 7. Development Roadmap

### Phase 1 — Infrastructure (No new features, foundation only)
- [ ] Migrate data ingestion from Node-RED to Telegraf (MQTT consumer → InfluxDB)
- [ ] Establish new `xsphere/` MQTT topic schema; update ESP32 firmware and Omega logger
- [ ] Deploy Grafana; build monitoring dashboard (all temperatures, pressures, levels)
- [ ] Clean up Node-RED: remove parse/DB flows, keep only valve button dashboard

### Phase 2 — Python Service Core
- [ ] Python service skeleton (systemd, YAML config, MQTT pub/sub, plugin registry)
- [ ] PLC Modbus TCP driver (read RTD registers, write PID setpoints)
- [ ] Gradient controller abstraction (compute PV source from ΔT target, write to PLC)
- [ ] Autovalve controller (state machine wrapping PLC solenoid valve logic)
- [ ] Interlock watchdog (e.g., temp too high → alert; level sensor fail → alert)
- [ ] Service heartbeat and status publishing

### Phase 3 — Node-RED Dashboard
- [ ] Real-time temperature panel (all 10 channels, live, no history)
- [ ] Pressure & level panel
- [ ] Solenoid valve controls (open/close + autovalve toggle per vessel)
- [ ] PID setpoint controls (per zone)
- [ ] Gradient configuration (mode dropdown + ΔT numeric input)
- [ ] Plugin activation panel
- [ ] Alert / interlock status display
- [ ] Service heartbeat indicator

### Phase 4 — Advanced Modules
- [ ] Temperature gradient scanner plugin (integrate with wind camera analysis)
- [ ] Mass scale RS-232 driver (LN2 dewar mass tracking)
- [x] Leybold turbo pumps over USB: monitoring, and start / stop from the Control page (GHS and outer vacuum pumps, both pinned by serial number)

### Phase 5 — Documentation
- [ ] Update Notion pages (Computer & Network, Slow Control sections)
- [ ] Update gas handling system Notion documentation
- [ ] Add wiring diagrams and sensor maps

---

## 8. Outstanding Questions / Decisions

- **PLC Modbus register map:** Need the full register map from the CLICK PLC project file (XMS-control.ckp) to know which registers correspond to RTD inputs, PID setpoints, PV sources, and solenoid valve outputs. User will provide ladder logic.
- **Telegraf vs. direct InfluxDB write in Python service:** Telegraf handles all raw sensor data ingestion; Python service may write its own derived quantities (e.g., gradient ΔT, controller state) directly to InfluxDB or publish them to MQTT for Telegraf to pick up. TBD.
- **Gradiometer upgrade timeline:** If TC channels are converted to differential gradiometers, the Omega logger will need firmware/config updates and the Grafana dashboard will need new panels. This is a hardware change that should be coordinated with software updates.
- **Scale model and RS-232 protocol:** To be looked up from manual when prioritized.
- **Turbo pump control beyond start / stop:** on / off / release from the Control page, behind an enable gate, is in place (§3.5), and a keep_command pump keeps its command with the Pi down (parameter 182 = 0 while held). Standby speed, a speed setpoint and error reset go over the same link but are not implemented. Open question: what a held pump should do after a cut of its supply — today the service starts it again if it is back within two minutes, which would run it without backing if its backing pump did not come back with it (with the RS 485 lead out, the TURBOLAB no longer switches that).

---

## 9. Users & Access Model

| User | Role | Primary interface | Technical level |
|---|---|---|---|
| PI | Periodic monitoring | Grafana (read-only) | Non-technical |
| System owner | Architect, primary operator | All layers | Expert |
| Graduate student | Daily operator, experiments | Node-RED dashboard | Power user, needs guardrails |

The Node-RED dashboard must be sufficiently self-explanatory that the graduate student can execute standard operating procedures (cool down, autofill, xenon fill, gradient set, safe shutdown) without understanding the underlying layers. Complex experimental modes (gradient scanning) are activated via the dashboard but configured and understood by the system owner.

---

## 10. Reference Projects

| Project | Location | Relevance |
|---|---|---|
| ETS-pythonSLOWDAQ | `references/ETS-pythonSLOWDAQ/` | Primary architecture reference for Python service |
| usphere-DAQ | `references/usphere-DAQ/` | Plugin architecture and module patterns |
| gas-handling-system | `references/gas-handling-system/` | Current GHS ESP32 firmware |
| liquid-level-sensor | `references/liquid-level-sensor/` | Current FDC1004 firmware |
| XMS-PLC | `references/XMS-PLC/` | Current production Node-RED flows |
| RDXL6SD-temperature-logger | `references/RDXL6SD-temperature-logger/` | Current Omega Python service |
| Slow Control (Notion export) | `references/Slow Control/` | Existing documentation |
| Computer and Network (Notion export) | `references/Computer and Network/` | Network topology docs |
