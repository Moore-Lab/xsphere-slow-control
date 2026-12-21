# PLC state continuity

A restart of the Pi, of the slow-control service or of the PLC must leave the
cryostat doing what it was doing.  This page says what each interruption does
now, how the service makes that so, and — at the end — the ladder rungs that
cover the one case the Pi cannot: the Pi itself being gone.

Code: `PlcDriver` "State continuity" in `slowcontrol/drivers/plc.py`, the data
and decisions in `slowcontrol/drivers/plc_continuity.py`, tests in
`tests/test_plc_continuity.py`.

## Why

2026-12-06: the weekly IOTstack backup stopped the broker at 02:00.  The
LabJack feed went with it, the PV interlock tripped (SP = 3 K on all three
heaters), and slowcontrol restarted.  The setpoint expressions lived only in
memory, so after the restart nothing put the setpoints back: they stayed at
3 K for two weeks.  Every slowcontrol start also tripped the interlock on its
first poll, because no LabJack reading had arrived yet — a restart alone was
enough to turn the heaters off.

## What each interruption does

| Interruption | Before | Now |
|---|---|---|
| slowcontrol restarts (deploy, crash, watchdog) | first poll tripped the interlock: SP = 3 K, OUT = 0 on every heater; the expressions were gone, so SP stayed at 3 K | the PLC is left exactly as it is until every LabJack channel has reported (normally a second or two, at most `pv_startup_grace_s` = 30 s); then the setpoint and PV expressions from the journal carry on |
| the Pi reboots | as above | as above.  And if the PLC (or the router) comes up after the Pi, the PLC driver keeps trying instead of disabling itself for good |
| broker / IOTstack outage (LabJack feed gone) | trip — and if slowcontrol restarted meanwhile, the setpoints were lost | trip, as it should (no heat on a blind PV); a restart during the outage keeps the trip's 3 K; when the feed is back the setpoints on record come back by themselves |
| the PLC restarts and keeps its memory | carried on | carries on; the markers confirm the memory was kept |
| the PLC restarts and loses memory (no retention, program download) | PID gains, output limits, mode command, autofill switches, gas valves all zero | each setting on record that now reads zero is written back within a poll, and each PID's mode is checked |
| setpoint changed at the PLC while the service was away | overwritten by the old expression on the next poll, or lost | adopted as the new setpoint on record |
| the Pi is gone for good (dead SD card, power supply) | PIDs run on a frozen PV; level rungs see a frozen DF333 | **needs the ladder rungs below** — heaters to Manual 0 %, RTD4 backstop fill |

## The journal — `slowcontrol/plc_state.json`

Written atomically (and fsync'd) whenever something in it changes — not on a
timer — and read once at start.  It holds:

* per PID zone: `setpoint_expr` and `pv_expr` (only the service holds these),
  `mode_cmd` (the DF175/177/179 command), `kp`, `ki`, `kd`, `co_lo`, `co_hi`,
  `sample_ms`;
* per LN2 valve: `auto_open`, `auto_close`;
* the gas valves' registers DS151-153 (relay terms, as the PLC holds them);
* `markers_written`, the ladder's counters as last seen, and `last_restore`.

Operator commands (setpoint, setpoint and PV expressions, mode) go in when they
arrive; everything else is copied from what each poll reads, whoever changed it
(Control page, AI, Node-RED, the CLICK software).  A plain setpoint command is
stored as a constant expression, as before.

**First start with no journal**, or the first look after any start: the PLC's
setpoint becomes the one on record where the record has none, or has a plain
number the PLC no longer holds (changed at the PLC meanwhile).  A live
expression (`rtd2 + 2`) carries on regardless, and the interlock's 3 K is never
taken for an operator's choice.  Nothing is written to the PLC for this.

## Memory markers and the restore rule

One spare register per memory class holds a value the service wrote:
DS4491 = 23063, DF490 = 1221.5, C1990 = ON.  They are read first in every poll.

* **intact** — that memory survived; the PLC's values stand.
* **lost** — the marker reads zero although the service wrote it before: the
  PLC came back without that memory.  Each setting on record that **now reads
  zero** is written back; a value the PLC came back holding (a new program's
  initial value, say) is never overwritten.  Logged as an error, published as
  the retained alert `xsphere/alerts/plc_memory_lost`, and kept in the journal
  as `last_restore`.
* **unset** — never written yet (first contact): the present state is adopted.

What is written back:

| Lost | Restored |
|---|---|
| DF | each PID's Kp, Ti, Td, output limits; mode command (Auto); SP → 3 K for a zone with no setpoint on record (0 °C is 273 K — a full-on heater) |
| DS | LN2 auto-open / auto-close switches; gas valves (unless `restore_pneumatic: false`); PID sample times |
| C | nothing directly; see the mode check |
| DF or C | after 5 s, each PID whose mode differs from the one on record gets the same 0 → 1 (or 1 → 0) pulse an operator would give it.  An operator's mode command meanwhile wins. |

Not restored, on purpose: an LN2 fill valve's *desired* state (a fill in
progress is not resumed blind — autofill and the backstop decide); the
pneumatic control gate (it starts shut on every service start, by design); and
anything the service rewrites every poll anyway (setpoint and PV expressions,
the LabJack mirrors DF210-216, the level DF333 / DF254).

Retention is set per memory type in the CLICK project; the markers sit in the
same types (DS, DF, C) as what they vouch for.  If retention were ever set by
sub-range, the markers would need to sit in the same sub-ranges.

**This answers "does the PLC keep its states through a power cycle?"** — after
the first PLC restart, `xsphere/status/plc_continuity` → `last_restore` (or its
absence) says which memory classes survived.

## Start-up

For `pv_startup_grace_s` (30 s) after a start, a LabJack channel that has not
reported *yet* is not an interlock fault.  Until all three have reported, the
service writes no setpoint and no PV — the PLC keeps exactly what it has,
including a 3 K left by a trip before the restart — and a setpoint command is
held until they are in.  A channel still silent when the grace ends trips the
interlock as before.  A reading that arrives and then goes stale, or one out of
band, trips at once, grace or not.

## Registers

All in memory that read zero and was unused on 2026-12-19 (DS4480-4500,
DF480-500, C1980-2000).  Keep them free.

| Register | Written by | Meaning |
|---|---|---|
| DS4490 | Pi, every poll | heartbeat, 1…30000 |
| DS4491 | Pi | DS memory marker, 23063 |
| DS4492 | Pi | heaters while the Pi is silent: 0 = off, 1 = regulate on PLC RTDs (`pi_loss_heaters`) |
| DS4493 | Pi | heartbeat unchanged this many s = Pi silent (`pi_watchdog_s`, 60) |
| DS4494 | Pi | RTD4 backstop: 0 = off, 1 = only while the Pi is silent, 2 = always (`ln2_backstop`) |
| DS4495 | ladder | version of the watchdog rungs (0 = not installed) |
| DS4496 | ladder | Pi-silent episodes counted |
| DS4497 | ladder | backstop fills counted |
| DS4498 | ladder | (internal) last heartbeat value seen |
| DF490 | Pi | DF memory marker, 1221.5 |
| DF491 | Pi | backstop opens XV3 when RTD4 (DF1) rises above this, °C (135 K) |
| DF492 | Pi | … closes it when RTD4 falls below this, °C (110 K) |
| DF493 | Pi | … or once open this long, s (600) |
| DF494 | Pi | at most one backstop fill per this many s (1200) |
| C1990 | Pi | C memory marker, ON |
| C1991 | ladder | the watchdog has the Pi as silent right now |
| C1992 | ladder | (internal) backstop fill in progress |

The Pi rewrites DS4492-4494 and DF491-494 from `config.yaml` whenever they
differ, so after a PLC restart without retention they are back within a poll.

## Ladder rungs to add (Lucas)

Not in the PLC program yet; the Pi already writes everything they read.  Until
they are in, a dead Pi leaves the PIDs on a frozen PV and the level rungs on a
frozen DF333 (DF254, its age, freezes too — the Pi writes it).

**W1 — Pi watchdog.**  Each scan: if DS4490 ≠ DS4498, copy DS4490 → DS4498 and
reset a timer; otherwise let it run.  Preset DS4493 s (60 if DS4493 is 0).
Timer done → C1991 ON; heartbeat moves → C1991 OFF.  On C1991's rising edge,
DS4496 + 1.  First scan: DS4495 = 1.

**W2 — heaters while the Pi is silent, DS4492 = 0.**  While C1991: request
Manual on all three PIDs (C1991 overrides what DF175/177/179 ask — do not write
those registers, they hold the operator's command) and move 0 into the outputs
DF108 / DF133 / DF158.  When C1991 drops, request the mode DF175/177/179 hold,
as if they had just changed (the mode rung acts on a change).  Bumpless Mode 2
then starts each loop from Bias = 0 %: no windup from the outage.  (Gating
Y002-Y004 off instead would leave the integrators running on a frozen error.)

**W3 — DS4492 = 1, later.**  While C1991: DF3 (RTD6, top clamp) → DF136 (top
PID's PV), DF2 (RTD5, bottom clamp) → DF111 (bottom); the nozzle has no PLC RTD
and goes to Manual 0 % as in W2.  Only once RTD5 reads right (it sticks at
122.15 K today).

**W4 — level rungs while the Pi is silent.**  DF333 is stale then.  AND the
XV3 auto-open-on-low contact with NOT C1991, so a frozen "low" cannot hold the
valve open; while C1991, close XV3 once it has been open DF493 s.  Filling is
left to W5 — keep DS4494 ≥ 1, or nothing fills while the Pi is away.

Seen in the 2026-12-06 data, separate from the Pi: the close-on-full rungs
compare DF333 with 2.3 V, but the probe read about 2.15 V when the cryostat was
truly full (≈0.8 V empty).  So with auto-close on, XV3 never closes on level —
"fill when low, stop when full" needs that limit lowered (≈2.0 V?) or read from
a register the Pi writes.

**W5 — RTD4 backstop fill of the cryostat (XV3).**  Enabled when DS4494 = 2, or
DS4494 = 1 and C1991; and only with sane settings (DF491 > DF492, DF493 > 0)
and a sane RTD4 (−200 °C < DF1 < 50 °C).
* Start: enabled, DF1 > DF491, XV3 closed, and at least DF494 s since the last
  backstop fill ended → C1992 ON, which opens XV3 whatever the auto switches
  say; DS4497 + 1.
* Stop: DF1 < DF492, or C1992 on for DF493 s, or no longer enabled → C1992
  OFF (XV3 then follows its other rungs), start the gap timer.

On 2026-12-06 RTD4 read 125-133 K in normal running, ~102 K right after a full
fill, and rose past 140 K as the LN2 ran out — so 135 K opens only on a vessel
that is really running dry.  The thresholds are in `config.yaml`
(`ln2_backstop_*`); an experiment that wants the LN2 to run low (a coast) sets
`ln2_backstop: "off"` for its duration.

The service logs and publishes what the rungs report: `ladder.version`,
`pi_silent`, `watchdog_trips`, `backstop_fills` in the status below, with a
journal warning each time a counter moves.

## Checking it

* `xsphere/status/plc_continuity` (retained): `memory` (ds / df / c:
  intact | lost | unset | unknown), `journal` (file, saved_utc, error),
  `last_restore`, `ladder`, `fallback`, `starting_s`, `heartbeat`.
* `cat ~/xsphere-slow-control/slowcontrol/plc_state.json`
* `journalctl -u xsphere-slowcontrol | grep -E "journal|memory|adopted|LabJack readings in"`

A service restart should log the journal it loaded, then "LabJack readings in
after the start", and no "interlock TRIPPED".  To learn what the PLC keeps
through a power cycle: cycle it (with the cryostat in a state that tolerates a
minute without the PLC) and read `last_restore` afterwards.

## Not covered here

* The AI's permissions after an outage — the DAQ's Instrument On/Off grant
  (PR #17).
* Node-RED's own follow / ramp state (in memory; it writes nothing at start).
* The backup that used to stop the IOTstack — replaced by an online backup
  (`backup/` on `claude/online-backup`), which never stops a container.
