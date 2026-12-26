# GHS ESP32 dropouts: hardware suspects

**Symptom.** The gas-cart ESP32 (192.168.8.204, Wi-Fi) publishes Setra #1, #2,
#3 and #4, both PenningVACs and the ballast / primary Xe LN2 levels. It goes
quiet several times a day:

- 2026-10-28, from the runs of identical Setra values in
  `runs/cryopump_20261028.csv` (xsphere-daq):
  - 16:48:28 (85 s), 16:58:39 (26 s), 17:16:45 (49 s);
  - 17:53:38 (55 s), 18:01:39 (47 s), 18:56:14 (167 s);
  - 19:39:47 (23 min).
- 2026-10-29: gaps behind the aicontrol disarms at 00:47:01, 01:04:46 and
  03:38:31. The last one began at about 03:37:20 (the rule fires 60-75 s in)
  and was over by 03:41, about 3.5 min.
- Gaps of 9-36 s have come several times per 15 min since at least 10-22.

**Why it matters.** After 60 s without the levels, `interlocks.py` raises
`level_stale/ballast` and `level_stale/primary_xe`. Until 2026-10-30, aicontrol
then disarmed the AI heaters at once, as on 10-28 at 16:49, 18:58 and 19:41.
Since then it holds their writes first. It disarms them only if the rule
outlasts a grace, 120 s by default: about 3 min into a gap. The AI's LN2 loop
also stops on a stale Setra #4. The DAQ's LN2 thermostat (xsphere-daq
`runs/tree_thermo.py`) stops on every heater disarm.

**The clue: at least two mechanisms.**
- **Switching.** Five of the seven 10-28 gaps began within ~20 s of a
  switching event: XV1, XV3 or a pneumatic valve. About one would be expected
  by chance.
- **No switching.** The 10-29 03:37 gap had nothing before it: every LN2 valve
  had been closed since 10-28 23:38, and the pneumatics had not moved. The
  167 s and 23 min gaps of 10-28 had no switching nearby either. So the long
  gaps look like the link or the ESP32's network stack getting stuck. The
  firmware branch below now recovers from that by itself.
- **Switching without a gap.** On 10-29 four switchings followed: XV1 opened
  at about 03:43:05, XV2 at 03:45:01; XV1 closed at 03:46:42, XV2 at
  03:47:28. None brought a gap. In xsphere-daq's 2 s
  `runs/droplet_20261029_2s.csv`, Setra #4 repeated a value for at most 12 s,
  under the 15 s that counts as stale. So switching does not cause a dropout
  every time.
- Earlier in October it went silent on MQTT with its LEDs still on
  (`slowcontrol/tools/serial_capture.py`), so not a power loss. The deployed
  firmware has two ways to stall:
  - an MQTT reconnect loop that stops everything, sensor reads included,
    until the broker answers again. If Wi-Fi does not come back by itself,
    that is never;
  - a busy-wait on an ADS1115 that stops answering on I2C, which never ends.
  Switching noise can start either one.

**Software side.**
- **Firmware, not flashed as of 2026-12-26:** `gas-handling-system`
  `claude/esp32-link-watchdog`
  ([pull request 2](https://github.com/Moore-Lab/gas-handling-system/pull/2)):
  - the status message says why the board last rebooted, and counts Wi-Fi
    drops and reconnects;
  - reconnects without blocking, with a watchdog;
  - restarts after 60 s with no link.
- **aicontrol, live on the Pi since 2026-10-30:** the level-stale grace, from
  `claude/heater-arm-esp32-grace`. An interlock that is not ok only because of
  the two `level_stale` rules above holds the AI's heater writes. The heaters
  disarm if it outlasts `XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S` (120 s by
  default).

---

## 1. Suspects, cheapest first

### 1.1 No suppression on the switched coils

The PLC's C0-08TR relay card switches six coils:

- the LN2 solenoids XV1, XV2 and XV3 on Y101-Y103;
- the ballast, pump and bottle pneumatics on Y105-Y107.

A relay contact that breaks a coil's current gets the coil's turn-off spike:
hundreds of volts, and an arc across the opening contact. The coil wiring
radiates it and anything sharing its supply or ground picks it up. That is the
textbook way a nearby microcontroller resets, drops Wi-Fi, or garbles I2C. The
fix goes across each coil, at the valve, so the spike never travels down the
cable:

- **LN2 solenoids: DC.** They open at about 17 V DC (lab notebooks, as
  quoted in xsphere-daq `docs/system-model.md` §4.4).
  - Fit a flyback diode across each coil, cathode to the + side: a 1N4007, or
    a 1N5819 Schottky.
  - A bare diode slows the valve's release a little. If closing speed matters,
    add a Zener or TVS in series with it (e.g. 24-33 V). That still clamps,
    and releases faster.
- **Pneumatics: coil voltage not recorded.** Check the solenoid label.
  - DC: the same diode.
  - AC: an RC snubber (about 100 Ω + 0.1 µF, X2-rated) or a MOV rated above
    the line peak, across the coil.

### 1.2 The ESP32's supply

Wi-Fi transmit draws 0.3-0.5 A peaks. Two things can reset the board:

- **Shared supply.** If the ESP32 shares a supply or a ground return with the
  coils, or with the gauges' 24 V, a coil transient can pull its 3.3 V below
  the brownout threshold (about 2.4 V).
- **EN pin.** A spike on the EN (reset) pin resets it. On the ESP32 that
  reports as POWERON, the same as a real power cut.

How it is powered now is not recorded. Suggested:

- its own 5 V supply: a USB adapter, or an isolated DC-DC, not a tap off the
  coil or gauge supply;
- bulk capacitance at the board: 100-470 µF low-ESR on 5 V/VIN, and
  10 µF + 0.1 µF on 3V3;
- EN: a 10 kΩ pull-up and 1 µF to GND, right at the pin (dev boards often
  carry less).

### 1.3 Wiring separation

- Run coil and relay wiring away from:
  - the ESP32;
  - its I2C leads to the two ADS1115 boards (0x48, 0x49) and the BMP3XX;
  - the 0-10 V gauge leads.
  Cross them at right angles where they must meet, and twist each coil's pair.
- Keep I2C short, with 2.2-4.7 kΩ pull-ups, and never bundled with coil
  wiring.
- Shield the 0-10 V gauge leads and ground each shield at one end.
- Keep the module's antenna clear of metal and of coil wiring. The new status
  message reports RSSI; better than about -70 dBm leaves margin.

### 1.4 The network: for the gaps with no switching

The cheapest check of all is the router's log (192.168.8.1, the `xbox-radio`
access point). Look around 10-29 03:37-03:41 and the long 10-28 gaps (18:56,
19:39) for the station 192.168.8.204 leaving and rejoining:
- the AP deauthenticating it (and why);
- it leaving on its own;
- a DHCP lease renewal failing.

A weak or crowded 2.4 GHz link makes every disturbance worse. The new status
message's RSSI and `wifi_reason` answer that from the ESP32's side. If the AP
drops it, a fixed DHCP lease and a quieter channel are the cheap fixes. An
ESP32 module with an external antenna is the next step.

---

## 2. Telling them apart

Flash the firmware branch first. Its `xsphere/status/ghs_esp32` message goes
out every 30 s and right after each reconnect. Watching it is read-only, from
any machine with the Mosquitto clients:

```bash
mosquitto_sub -h xbox-pi -t xsphere/status/ghs_esp32 -v
```

Nothing records it yet: Telegraf skips it, and the slow control only tracks
that it arrives (`ghs_esp32_alive`). So log it, or add a Telegraf input.

| Seen after a gap | Points at |
|---|---|
| `uptime_s` restarted, `reset_reason` `BROWNOUT` | supply sag: 1.2, then 1.1 |
| `uptime_s` restarted, `POWERON`, mains was fine | EN-pin glitch or a power cut: 1.2, 1.1 |
| `TASK_WDT`, or `SW` with `restart_cause` `adc_stuck` | loop hung or I2C upset: 1.1, 1.3 |
| `SW` with `restart_cause` `link_down` | link stuck for 60 s: the no-switching mechanism (1.4) |
| `uptime_s` kept counting, `wifi_drops` up, `wifi_reason` 200 | lost the AP's beacons: RF noise (1.1, 1.3), RSSI, or the AP |
| `wifi_reason` 2, 4 or 15 | the AP dropped the station (auth expired, inactivity, handshake) |
| `mqtt_connects` up, `wifi_drops` not | TCP or broker side, not the cart |
| `adc_errors` climbing at switching times | I2C disturbed: 1.1, 1.3 |

**The serial console.** `slowcontrol/tools/serial_capture.py` timestamps
everything the cart prints and logs only the non-routine lines; its docstring
has the command. The firmware branch adds these lines:

- `Boot N since power-on, reset reason X (n)[, restart cause Y]` at start-up;
- `WiFi down (last reason N).`, `WiFi down for N s: reconnecting.` and
  `WiFi back after N s.`;
- `MQTT down: …` and `Attempting MQTT connection...failed, rc=….` (it keeps
  reading the sensors meanwhile);
- `Restarting: …` before one of its own restarts.

A `CHn:` line reading `nan` is an ADC that did not answer; the output no
longer stops there. The tool's "Reading the cart's output" table describes
the old firmware.

**A one-afternoon test.** With the rig idle and safe to switch:

1. Toggle each coil by hand about ten times: XV1, XV3, then each pneumatic.
   Watch the status topic and the serial console.
2. Fit a diode on the worst coil and repeat.
3. To see a supply sag directly, scope the ESP32's 3V3 rail while switching:
   AC-coupled, triggered on a dip.

**Still unknown.**
- How the ESP32 is powered, and what it shares a ground with.
- The pneumatic coil voltage.
- Whether any coil already has suppression.
- How the coil wiring runs past the cart electronics.
