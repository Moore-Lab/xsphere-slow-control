# AI control service (`xsphere-aicontrol`)

The AI control service lets a Claude session read the whole experiment and,
inside limits a human sets, change four things: the heaters, the LN2 fill
valves, the pneumatic gas valves and the turbo pumps. It runs on xbox-pi as the systemd unit
`xsphere-aicontrol`, on port 8089. It offers an MCP endpoint (`POST /mcp`, for
Claude Code) and a REST API (`/api/v1`) with the same tools.

It talks to the slow control service only over MQTT, as the web panel does.
It reads `xsphere/state/snapshot` and the `xsphere/status/#` topics, and
publishes on a fixed list of `xsphere/commands/…` topics. Slow control and the
PLC are unchanged.

**Why a separate service?** Every AI write passes the same checks in one
process: is the group in force, is the value inside the rails, is the system in
a state where the write is sane. Every write is then confirmed from the status
topics and logged. The service only works if the AI has no other route to the
hardware. The limitation section below says what that requires.

## Safety model

### Instrument On/Off: what the AI may use (since 2026-12-20)

There are four groups: **heaters**, **ln2**, **pneumatic** and **turbo**. Which
ones the AI may use is decided on the DAQ panel's **Instrument page**
(`http://192.168.8.198:8000/instrument/`, xsphere-daq `docs/instrument.md`):
a signed-in person turns the instrument **ON**, and the slow-control boxes say
which groups the AI may use. The same switch and boxes cover the DAQ's own AI
controls.

The DAQ publishes that as one signed document, the **grant**
(`GET <daq>/instrument/api/grant`). `instrument.py` polls it every 10 s and
trusts it only if:

- its HMAC-SHA256 signature matches the shared secret (constant-time compare);
- its fields have their exact JSON types, and `0 < valid_s ≤ 300`;
- `|Pi clock − issued_ts| ≤ valid_s`;
- its `seq` is not lower than the last accepted one (at an equal `seq`, an
  older `issued_ts` is a replayed copy and is ignored). The floor is kept in
  memory; after a restart the first trusted grant sets it again.

A group is **in force** while all of these hold:

1. a grant was trusted within its `valid_s` (60 s);
2. the grant says `on`;
3. its box is ticked (`slow[group]` is `true`; a group the grant does not name
   is off);
4. the group is not suspended (below).

The rails and every other check still apply on top. There is no time limit
while the instrument is on.

| What happens | AI writes | Running heater ramps |
|---|---|---|
| No trusted grant for up to `grant_grace_s` (180 s) | refused at once: "no fresh grant from the DAQ: …" | **paused**: no step without a fresh grant, and the rate restarts from the end of the pause (no catch-up jump) |
| No trusted grant for longer | refused | stopped (torn down) |
| A trusted grant says OFF | refused: "the instrument is OFF" | stopped |
| A trusted grant leaves a box unticked | that group refused: "tick ‹box› on the DAQ" | stopped (heaters) |

None of these moves hardware. A trusted grant that says ON with the box
ticked brings the group back, whatever the length of the gap; ramps do not
restart. The LN2 auto-close timer runs in every state.

### Suspensions: restore after short outages

Every automatic disarm is a **suspension**: the group's writes are refused and
its ramps stop, as a disarm always did. Lucas chose on 2026-12-19 that a short
outage should not need a person:

- A suspension **undoes itself** once everything the group depends on has been
  healthy for 10 s, if that began within `restore_window_s` (300 s) of the
  suspension. Healthy: the broker connected, the snapshot ≤ 5 s old,
  `service_alive`; for the heaters also an untripped PV interlock, interlocks
  ok (delivered live) and no level-stale hold.
- Past the window it **latches**: a person must act, by one of these:
  - **resume** on the Control page card, signed in with a DAQ account;
  - untick and re-tick the box on the DAQ, or turn the instrument off and on
    (a trusted grant that no longer grants a group clears its suspension;
    granting it again is a person's new decision);
  - in arms mode, re-arm.

| Cause | Groups | Undoes itself? |
|---|---|---|
| this service reconnects to the broker | all | yes, within the window |
| slow control restarted (`uptime_s` falls, or `service_alive` comes back) | all | yes |
| snapshot older than 30 s, or none (after the first 30 s) | all | yes |
| PV interlock tripped | heaters | yes |
| interlocks not-ok (`pid_saturated/*`, `temperature_*`, `level_stale/cryostat`, …) | heaters | yes |
| the level-stale grace ran out | heaters | yes |
| the LN2 auto-close fired | ln2 | **no**: latched at once |
| **stop AI control** on the Control page (the old "disarm all") | all granted | **no**: latched at once |
| this service was down longer than the window (power cut, long stop), or there is no record of when it last ran | all | **no**: every group starts latched |

Suspensions and the time the service was last alive are kept in
`aicontrol/continuity.json`, so a crash loop cannot clear a latch. A
`restore_window_s` of 0 means nothing undoes itself, every restart included.

### Signing in with a DAQ account

Saving rails and resuming a suspended group widen what the AI may do, so in
grant mode they need a person signed in with their DAQ account. The Pi never
sees a password:

1. **sign in with your DAQ account** on the card sends the browser to
   `<daq>/instrument/handoff?to=http://<pi>:8089/human/signin`.
2. The DAQ signs the person in if needed and redirects back with
   `?xsphere_token=<b64url(claims)>.<b64url(mac)>`, where
   `mac = HMAC-SHA256(secret, claims_bytes)`.
3. `/human/signin` checks, in this order:
   - the MAC, over the received bytes;
   - the claims (`v` 1, `typ` "person", `sub`, `name`, `nonce`);
   - `aud == "xsphere-slow-control"`;
   - `exp > now`, with `iat` at most 60 s ahead and a lifetime of at most 300 s;
   - that the nonce has not been used before.
4. It then sets a 12 h cookie (`HttpOnly; SameSite=Lax`) and returns to the
   Control page. Only a hash of the cookie is kept, in memory: a restart signs
   everyone out.

**How the card uses it.** Cookies are not separated by port, so the Control
page on :8088 is same-site with :8089. Its saves go to `POST :8089/human/rails`
and `/human/resume` with the cookie. Every POST there needs all of these:

- the cookie;
- an `Origin` of the Control page or of this service, on one of the Pi's own
  names: port 8088 or 8089, never another port of the Pi such as Node-RED's
  (CSRF);
- JSON.

Answers to the Control page carry CORS headers. Rails saves and resumes are
audited with the person's name and DAQ account id; refused tokens as
`auth_failed`.

**Where it works.** Sign-in works only on the lab network, at
`http://xbox-pi:8088/control` or `http://192.168.8.116:8088/control`: the DAQ
accepts no other return address, and :8089 is not forwarded by the lab
router.

**What changes on MQTT in grant mode:**

- an MQTT arm (`<cmd_prefix>/arm`, `armed: true`) is refused;
- an MQTT disarm (the card's **stop AI control**) suspends every granted group
  until a person resumes it (it only narrows, so it needs no sign-in);
- an MQTT rails save is refused.

### Fallback: arms mode

`XSPHERE_AICONTROL_INSTRUMENT_MODE=arms` goes back to the arm buttons, for
when the DAQ is down for long:

- Each group is armed on the Control page for `general.arm_hours` (8 h by
  default).
- Every arm is off when the service starts, and arms are never saved to disk.
- Rails are saved over MQTT as before, with no sign-in: the DAQ's hand-off
  would not work anyway.
- The grant is still polled and shown, but decides nothing.
- Suspensions work as above; re-arming clears one.

### Rails

Rails are the human's limits. Lucas edits them in the card's "rails" editor.
The service stores them in `aicontrol/rails.json` on the Pi (gitignored), with
a revision number.

- The only way to change them is a full rails document carrying the revision
  the editor started from. In grant mode it goes to `POST /human/rails` from a
  person signed in with a DAQ account; in arms mode it is published on
  `xsphere/commands/ai_control/rails`. If someone saved in between, the save
  is refused.
- The rails are version 3 since the turbo group (2026-12-20). A version-2
  file still loads, migrated in memory with every turbo rail unset, and the
  next save writes version 3.
- No AI tool and no REST endpoint can change rails.
- Writes are denied by default:
  - A missing rails file means nothing is writable.
  - An unset min / max pair, or a permission left false, means the item it
    covers is not writable. An unset step, rate or arm time means no limit.
  - An invalid file means nothing is writable until the rails are saved again.

| Group | Rails (per item) |
|---|---|
| heaters, per zone (top / bottom / nozzle) | `setpoint_min_k` and `setpoint_max_k`: both are needed before anything for the zone can be written. `max_step_k`: largest single change. `max_rate_k_per_min`: average rate, also the ramp-speed cap. `pv_sources`: `cube` / `clamp`, the sensors the AI may make the PID's process value (nozzle: `cube` only) |
| heaters, per supply channel (1 / 2 / 3) | `voltage_min_v` / `voltage_max_v` (≤ 32 V): both are needed to change the voltage. `current_min_a` / `current_max_a` (≤ 3 A): both are needed to change the current. `may_switch_on`, `may_switch_off` (a minimum of 0 V or 0 A needs it too: it unpowers the heater just as "off" does) |
| ln2, per vessel (cryostat / primary_xe / ballast) | `may_operate`. `max_open_minutes` (≤ 120): required before the AI may open the valve. `may_set_auto_open`, `may_disarm_auto_close` |
| pneumatic, per valve (ballast / pump / bottle) | `may_open`, `may_close`. Also, for the group: `forbid_open_together` (pairs that may not be open at once) and `min_interval_s` (default 10 s between commands to one valve) |
| turbo, per pump (ghs / outer) | `may_start` (mode on), `may_stop` (mode off), `may_set_mode` (mode local: hand it back to its stand — with nothing on X1 it then stops about 10 s later), `min_interval_s` (default 60, at least 10, between AI commands to that pump) |
| general | `arm_hours` (arms mode only): default 8; null means arms never expire |

Zone rails are tied to the sensors each software zone used when they were
saved. If the zone-to-sensor mapping changes, for example when branch
`claude/swap-top-bottom` is deployed, that zone's heater rails count as unset,
and the card says so, until the rails are saved again. This keeps a rail
meant for one heater from applying to the other.

### Checks on every write

These checks run in this order:

1. **Arguments.** They must have exact JSON types (no NaN, no booleans posing
   as numbers, no unknown keys), and include a `reason` of 200 characters or
   fewer. Text is plain: no control characters (a newline in a reason would
   forge a journal line; only a note may span lines), no unpaired surrogates,
   no text-direction marks.
2. **One write at a time.** A second concurrent write is refused, not queued.
3. **Group in force** (the grant, or the arm, and no suspension).
4. **Rails** for the specific item.
5. **Preconditions:**
   - The broker is connected.
   - The snapshot is at most 5 s old, and slow control is alive.
   - The Sequencer is not running, and no tracker is enabled.
   - Each group adds its own preconditions:
     - **Heaters:**
       - The PV interlock is not tripped.
       - The setpoint is at least 5 K inside the interlock band.
       - The PID status is live.
       - A setpoint increase needs a live PV source.
       - A non-numeric setpoint expression is only replaced when the call
         says `replace_expression: true`.
       - `max_step_k` and `max_rate_k_per_min` apply to the change measured
         from the current setpoint — or, while that is outside the rails (3 K
         after every slow-control restart), from the zone's measured PV when
         it has a live source. When even that point is outside the rails, the
         new value may land at most `max_step_k` inside the nearest rail edge
         (PV 295 K, rails 150–200 K, step 10 K → 190–200 K; no step rail: any
         value inside). The result's readback names the `anchor_k` used.
       - Switching a supply channel on, or raising its V or I while it is on,
         needs the PID zone it feeds in auto, at a numeric setpoint inside its
         rails and the interlock band, with a live PV source.
     - **LN2:**
       - Opening needs `auto_close` on (live) and a fresh level reading: the
         probe for the cryostat; the level plus the GHS ESP32 for
         ballast / primary_xe.
       - Closing turns `auto_open` off first. After an AI open that was never
         seen (not confirmed), a close is sent even though the valve reads
         closed: the open may still be queued in slow control.
       - `auto_open` can only be switched on while `auto_close` is on, and
         `auto_close` only switched off while `auto_open` is off.
     - **Pneumatic:**
       - The PLC's pneumatic gate on the Control page must also be enabled.
         This is a second, independent gate.
       - A `forbid_open_together` partner must not be open, nor have an AI
         open sent to it in the last 2 min that was never confirmed (queued
         commands land late).
     - **Turbo:**
       - "turbo control" (the turbo driver's gate, "enable control" in the
         Turbo card) must be enabled. The AI can never change it.
       - The pump's status is live, connected and pinned to its serial.
       - It does not check the backing pump or a pressure.
6. **Rate limits:**
   - 20 write calls per minute overall; 6 notes per minute.
   - Calls that send nothing (refused, invalid, or a no-op such as "already
     closed") are audited one by one up to 30 a minute; beyond that they are
     counted and summed up in one audit entry. A no-op is never the card's
     "last action".
   - The pneumatic and turbo `min_interval_s`, and 10 s per LN2 valve.
   - At most 6 heater-supply commands per minute, each one waiting for the
     supply's status.
7. **Publish.** "In force" is re-checked immediately before every single
   publish. A group leaving it in the middle of a multi-step call stops the
   remaining steps.
8. **Confirm** from the status topics, within 5 s, on two consecutive messages
   where possible. When a PV-source change is not confirmed, it is reverted.
   A turbo on / off also warns when the pump does not report the bus (USB) in
   control (its TURBOLAB lead plugged in).
9. **Audit.** The call is written to `aicontrol/audit.jsonl` (rotated at
   5 MB, keeping `audit.jsonl.1` … `.5`) and to the retained
   `xsphere/status/ai_control/audit` (last 50 entries; the card shows 10, the
   status page 20). Notes do not count as actions: the card's "last action" is
   always a real one.

### LN2 auto-close timer

When the AI opens a fill valve, the service records the opening time and a
deadline `max_open_minutes` later in `aicontrol/runtime.json`. If a live
valve status shows it still open (state or desired 1) at the deadline, the
service:

1. turns `auto_open` off, if it is on;
2. closes the valve;
3. audits "auto-closed after N min";
4. suspends ln2, latched (a person must resume it).

This is the service's own safety action, so it runs even while ln2 is not in
force. It never acts on an unknown valve state (no live status, e.g. in the
first seconds after a start): it waits, and if that lasts a minute past the
deadline it says so in the audit. A "closed" status ends the timer only once
the AI's open has been seen, or at the deadline. The timer survives a service
restart, because it is reloaded at start; the deadline (like an arm's expiry)
runs on the monotonic clock, so a step of the system clock cannot stretch it.
It does **not** run while the service is stopped; the PLC ladder's own level
and timer logic still applies then.

### What the AI can and cannot do

**Can:**
- read everything: the overview, any state, InfluxDB history, the rails and
  the audit;
- set PID setpoints, directly, as base + ΔV + ΔL, or as a ramp;
- put a manual zone back to auto;
- choose a zone's PV source from the sensors the rails allow;
- set NGE supply voltage, current and output;
- open and close LN2 fill valves and set their auto flags;
- open and close the pneumatic valves;
- start, stop or hand back the turbo pumps (`turbo_<pump>_mode` on / off /
  local);
- write notes into the audit log.

**Cannot:**
- change interlock limits, the PV interlock band, or the pneumatic / turbo
  gates (`pneumatic_control_enabled`, `turbo_control_enabled`);
- change the grant, the DAQ's boxes, the shared secret, a suspension, arms or
  rails (no tool, no REST route; `/human/*` needs a person's DAQ sign-in);
- start the Sequencer or touch trackers;
- use the `gradient/*` commands;
- set PID manual mode, manual output, gains, autotune, or a free-form setpoint
  or PV expression;
- use NGE hold;
- publish any MQTT topic outside the fixed list in `bus.py`;
- run Flux of its own (history queries are built from fixed templates).

### The limitation

Arms and rails bind only clients that go through this service. Everything else
on the lab network can still reach the hardware:

- The MQTT broker accepts anonymous publishes from anyone.
- The web panel's `/api/cmd` relays any `xsphere/commands/…` topic without
  authentication. For `ai_control/*` it only insists on JSON and an allowed
  Origin.
- Node-RED, code-server (a shell as `xbox`) and InfluxDB are all open on the LAN.

A Claude session with a shell, a browser, web access or a way to message
another session can therefore bypass all of this, including arming itself. A
shell as `xbox` on the Pi can also read the shared secret, which lets it forge
grants and sign-ins: the service runs as `xbox` until it gets a user of its
own.
**Only use the operator profile (`aicontrol/operator/`) for an AI that should
be confined,** and run its acceptance check.

## Tools

The same tools are available over MCP and REST. Zone names are the
*software* names. `get_overview` prints which physical heater, sensors and
supply channel each zone is, worked out from `slowcontrol/state.yaml`.

**Reads (always allowed):**

| Tool | What it does |
|---|---|
| `get_overview` | One-page plain-text status: Instrument ON/OFF, which groups are in force and why not, what the AI may do now, the interlock, each zone, supply, LN2, valves, pressures, turbos and their lock, warnings, the last AI actions (`format: "json"` for JSON) |
| `list_states` | Compact rows of registry states (id, label, value, freshness, which tool writes it); filter by group or text |
| `get_states` | Full snapshot views for up to 40 state ids, with the raw driver status for PID / valve / NGE / pneumatic ones |
| `get_ai_control` | `instrument` (the grant: on, grant age, `in_force` per group and why not), each group's state and suspension, the full rails, rails errors or stale zones, active ramps, LN2 timers, counters, the last 20 audit entries |
| `query_history` | InfluxDB history for up to 8 ids: relative or RFC3339 start, aggregation (`mean`/`min`/`max`/`last`/`count`/`changes`), at most 1000 points per series and 2000 per call |
| `get_guide` | Markdown guide: heaters, ln2, pneumatic, turbo, history, safety |

**Writes:**

| Tool | Group | What it does |
|---|---|---|
| `set_heater_setpoints` | heaters | Set one or more zone setpoints in K, all validated before any is published |
| `set_heater_gradient` | heaters | Set top = base, bottom = base + dv, nozzle = base + dl (software zone names), through the same path |
| `start_heater_ramp` | heaters | Move zones to targets at a rate in K/min. The service steps the setpoint every 10 s and re-checks everything at each step |
| `stop_heater_ramp` | none | Stop ramps (always allowed, audited) |
| `set_heater_auto` | heaters | Put a manual zone back into auto, if its setpoint is numeric and inside the rails |
| `set_pv_source` | heaters | Make the zone's cube or clamp RTD its PID process value, as the rails allow |
| `set_heater_supply` | heaters | NGE channel voltage → current → output, each step confirmed |
| `set_ln2_valve` | ln2 | Open (with the auto-close timer) or close a fill valve |
| `set_ln2_auto` | ln2 | Set a vessel's `auto_open` / `auto_close` flags, in the safe order |
| `set_pneumatic_valve` | pneumatic | Open or close ballast, pump or bottle |
| `set_turbo_mode` | turbo | Set a pump's mode: on, off, or local (hand back to its stand) |
| `add_note` | none | A logbook entry in the audit, shown on the card |

Every write returns `{"ok", "tool", "refused"?, "error"?, "published": [...],
"confirmed", "readback", "warnings", "note"?}`, and MCP marks it `isError`
whenever `ok` is false:

- `refused`: nothing was sent. The sentence says what is missing and what a
  person would have to do: tick a box on the DAQ, turn the instrument on,
  resume a suspension, widen a rail, enable a gate.
- `error`: something was sent but did not take effect: a PV source that never
  evaluated (it is put back), a supply command the NGE rejected, a gas valve
  the PLC's gate refused, or an earlier step of a multi-step call that was not
  confirmed (the later steps are not sent). `published` lists what went out.
- `error` with `"invalid_arguments": true`: the arguments failed validation;
  nothing was sent.
- `confirmed: false` with `ok: true`: the command went out but the status did
  not show it within 5 s; `warnings` says so.

Reads return their data with `ok: true`, or `ok: false` and an `error`
(`query_history` without an InfluxDB token, a bad id, …).

## REST reference

The base URL is `http://xbox-pi:8089`. Responses are JSON, apart from `/`.

| Method and path | Same as |
|---|---|
| `GET /healthz` | liveness |
| `GET /` | read-only status page: arms, rails, ramps, timers, audit, how to connect |
| `POST /mcp` | the MCP endpoint (Streamable HTTP, JSON responses, no sessions; protocol 2026-07-28, and 2025-11-25 / 2025-06-18 for older clients) |
| `GET /api/v1/overview` | `get_overview` (`?format=json`) |
| `GET /api/v1/states` | `list_states` (optional `group`, `query`, `limit`) |
| `GET /api/v1/states/<id>` | `get_states` for one id |
| `GET /api/v1/history` | `query_history` (`?ids=a,b&start=-6h`, optional `stop`, `every`, `fn`, `max_points`) |
| `GET /api/v1/ai_control` | `get_ai_control` |
| `GET /api/v1/guide` | `get_guide` (`?topic=`) |
| `POST /api/v1/actions/<tool>` | any tool, with its arguments as the JSON body |
| `GET /api/v1/instrument` | for the DAQ page and its status email: `{"available", "mode", "on", "grant_age_s", "seq", "by", "since_utc", "in_force": {group: bool}, "why", "groups": {group: {"in_force", "paused", "why", "suspended"}}, …}` |
| `GET /api/v1/instrument/groups` | every AI group: `{"groups": [{"key", "label", "what"}, …]}` |
| `GET /human/signin`, `GET /human/session`, `POST /human/{rails,resume,signout}` | people only: the DAQ sign-in hand-off and what it allows (above). Not tools |

An empty query parameter (`stop=`) counts as not given. In a query string,
write times with `Z` or a negative offset, or percent-encode `+` as `%2B`
(a bare `+` decodes to a space).

| Status | Meaning |
|---|---|
| 200 | the tool ran |
| 400 | invalid arguments (also an unknown or repeated query parameter), or a read that failed |
| 403 | the request carried an `Origin` header; browsers are refused on `/mcp` and `/api/v1` (except the DAQ's own page reading the two instrument GETs). On `/human/*`: an `Origin` that is not the Control page (:8088) or this service (:8089) on one of the Pi's names |
| 404 | unknown tool or endpoint |
| 405 | `/mcp` with any method but POST (`Allow: POST`) |
| 401 | `/human/*` without a DAQ sign-in |
| 409 | a write refused (group not in force, outside the rails, a precondition failed) or one that failed after it was sent |
| 413 | a body over 1 MiB |
| 415 | a POST without `Content-Type: application/json` |
| 421 | the `Host` header is not in `XSPHERE_AICONTROL_ALLOWED_HOSTS` |
| 500 | an internal error (logged with its traceback) |

A REST write is held to exactly the same checks as an MCP write; REST is not a
side door.

```bash
curl -s http://xbox-pi:8089/api/v1/overview
curl -s -X POST http://xbox-pi:8089/api/v1/actions/get_states \
  -H 'Content-Type: application/json' -d '{"ids": ["pid_top_setpoint"]}'
```

**Human-only MQTT** (sent by the Control page card through `/api/cmd`; in
grant mode only a disarm is acted on, as a latched suspension, and rails are
refused):

| Topic | Payload |
|---|---|
| `xsphere/commands/ai_control/arm` | `{"group": "heaters"\|"ln2"\|"pneumatic"\|"turbo", "armed": true\|false, "by": "…"}`. Use `"group": "all"` with `false` only |
| `xsphere/commands/ai_control/rails` | `{"rails": {full document}, "base_revision": N, "by": "…", "request_id"?: "…"}`; `request_id` (≤ 64 characters) comes back in `last_rails_result`, so the editor that saved can tell its own answer |

The web panel relays these only while it is connected to the broker (else
HTTP 503, and the card says "not sent"), and sends arm and rails at qos 0: an
arm clicked during a broker outage is never delivered minutes later.

Status goes out retained on `xsphere/status/ai_control`, every 2 s and on
change; the retained last will says offline and disarmed. It carries
`instrument` (the same object as `GET /api/v1/instrument`; the DAQ's 12 h
status email reads it), `mode`, `armed_<group>` (1 = in force) and
`instrument_on`. The audit goes out
retained on `xsphere/status/ai_control/audit`. Telegraf stores the status as
measurement `ai_control` (`online`, `armed_*`, `instrument_on`, `actions`,
`refused`, `auto_disarms`).

## Connecting Claude Code

- **A confined operator:** follow `aicontrol/operator/README.md`. Copy the
  profile out of the repo, open Claude Code there, trust the folder once, and
  run the acceptance check.
- **Any other session**, for example while developing:
  `claude mcp add --transport http xsphere http://xbox-pi:8089/mcp`.
  That session keeps all its other tools, so it is **not** confined.

No authentication is used. The service is LAN-only, like the rest of the Pi.

## Deploy (on xbox-pi)

Once the code is on the Pi's checkout (`~/xsphere-slow-control`):

1. **Check that it imports** with the services' interpreter:
   ```bash
   ~/miniconda3/envs/slowcontrol/bin/python -c "import aicontrol.app"
   ```
2. **Optional but recommended:** give it a read-only InfluxDB token (next
   section).
3. **Install and start the unit:**
   ```bash
   sudo cp aicontrol/xsphere-aicontrol.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now xsphere-aicontrol
   ```
4. **Check it:**
   ```bash
   journalctl -u xsphere-aicontrol -n 30      # instance=production, topics, token source
   curl -s http://localhost:8089/healthz
   docker exec mosquitto mosquitto_sub -h localhost -t xsphere/status/ai_control -C 1 -v
   ```
   Slow control does **not** need a restart, and no heater or valve is
   touched. The service starts with no rails, so it is read-only until someone
   saves rails; in grant mode it also needs the shared secret (next section)
   and a grant that says ON.
5. **The Control page card** goes live only after a web panel restart, because
   webcontrol caches its templates. That restart drops `/diag` and any follow
   or ramp loop the panel is running, so first check that
   `curl -s localhost:8088/diag/status` shows `"active": false`. Then run
   `sudo systemctl restart xsphere-webcontrol`.
6. **The Telegraf input** is stored only after
   `bash telegraf/deploy-iotstack.sh` (preview) and then `--apply`. That should
   report 15/15 MQTT inputs connected; see OPERATIONS.md, "Changing what
   Telegraf records".
7. **The first deploy only:** run the history and MCP checks in OPERATIONS.md,
   "Checks after deploying it". The Flux templates and a real Claude Code
   `tools/call` were only tested offline before.

To take it out: `sudo systemctl disable --now xsphere-aicontrol`. It publishes
"offline, disarmed" as it stops. Nothing else depends on it.

### Instrument On/Off: the shared secret and the settings

The secret is made by the DAQ panel on its first start with Instrument On/Off,
at `%USERPROFILE%\.xsphere\instrument.secret` on the DAQ PC. Copy it to the Pi
(Lucas decides when), readable only by the service user `xbox`:

```bash
install -d -m 700 ~/.xsphere
install -m 600 /dev/stdin ~/.xsphere/instrument.secret    # paste the line, then Ctrl-D
ls -l ~/.xsphere/instrument.secret                          # -rw------- xbox xbox
```

- The file is outside the repo, and `*.secret` is gitignored as well.
- The service refuses a file the group or others can read.
- It re-reads the file when it changes, so installing it needs no restart.
- Never put it in a drop-in, a log or a chat.

The settings, all optional, go in a drop-in, e.g.
`/etc/systemd/system/xsphere-aicontrol.service.d/instrument.conf`:

| Environment | Default | Meaning |
|---|---|---|
| `XSPHERE_AICONTROL_INSTRUMENT_MODE` | `grant` | `grant`: the DAQ's grant decides; `arms`: the old arm buttons |
| `XSPHERE_AICONTROL_DAQ_URL` | `http://192.168.8.198:8000` | the DAQ panel (DHCP): the grant URL, the Instrument page link and the sign-in hand-off follow it |
| `XSPHERE_AICONTROL_INSTRUMENT_SECRET` | `~/.xsphere/instrument.secret` of the service user | the shared secret file |
| `XSPHERE_AICONTROL_GRANT_POLL_S` | 10 | seconds between grant polls (2–60) |
| `XSPHERE_AICONTROL_GRANT_GRACE_S` | 180 | no trusted grant this long tears down (ramps stop); shorter gaps pause (10–3600) |
| `XSPHERE_AICONTROL_RESTORE_WINDOW_S` | 300 | a suspension undoes itself if healthy again within this; 0 = never (0–3600) |
| `XSPHERE_AICONTROL_SESSION_HOURS` | 12 | how long a DAQ sign-in on the Pi lasts (0.25–24) |

```bash
sudo mkdir -p /etc/systemd/system/xsphere-aicontrol.service.d
printf '[Service]\nEnvironment=XSPHERE_AICONTROL_INSTRUMENT_MODE=grant\n' \
  | sudo tee /etc/systemd/system/xsphere-aicontrol.service.d/instrument.conf
sudo systemctl daemon-reload
```

The journal names the mode, the grant URL and the secret's path at start (never
its contents). `curl -s localhost:8089/api/v1/instrument` shows what is in
force and why.

**Deploying this change** (Lucas's go-ahead first):

1. Copy the secret.
2. Push the commit to the Pi by SHA and check it imports.
3. Close XV3.
4. Restart `xsphere-aicontrol`. The first start of this version has no
   `continuity.json`, so every group starts latched.
5. Restart `xsphere-webcontrol`: the card is in its cached template. Check
   `curl -s localhost:8088/diag/status` first.
6. Sign in on the card and **resume**.
7. Optionally refresh Telegraf for `armed_turbo` / `instrument_on`.

No restart moves hardware.

### InfluxDB token

By default the service uses `INFLUX_TOKEN` from the repo's `.env`, which is
all-access. The service never sends Flux the AI wrote, only fixed templates
over a whitelist of ids, but a read-only token limits what a bug could do.

1. In the InfluxDB UI (`http://xbox-pi:8087`), go to **Load Data → API Tokens →
   Generate API Token → Custom API Token**. Choose **Read** on bucket
   `xsphere` only, and describe it as "xsphere-aicontrol (read)".
2. Put it in an environment file only root can read, and point the unit at it
   with a drop-in. The unit file itself stays as it is in the repo.
   ```bash
   sudo install -d -m 755 /etc/xsphere
   sudo install -m 600 /dev/null /etc/xsphere/aicontrol.env
   sudo nano /etc/xsphere/aicontrol.env       # one line: XSPHERE_AICONTROL_INFLUX_TOKEN=<token>
   sudo mkdir -p /etc/systemd/system/xsphere-aicontrol.service.d
   printf '[Service]\nEnvironmentFile=/etc/xsphere/aicontrol.env\n' \
     | sudo tee /etc/systemd/system/xsphere-aicontrol.service.d/influx-token.conf
   sudo systemctl daemon-reload
   sudo systemctl restart xsphere-aicontrol   # moves nothing
   journalctl -u xsphere-aicontrol -n 30 | grep -i token
   ```
   systemd reads the file as root before it starts the service as `xbox`, so
   mode 600 is enough. The log names the token's source, never its value.

### Level-stale grace (on by default: 120 s)

The GHS ESP32 on the gas cart is on Wi-Fi and drops out for tens of seconds,
sometimes minutes, several times a day. After 60 s without its LN2 levels,
`slowcontrol/controllers/interlocks.py` raises `level_stale/ballast` and
`level_stale/primary_xe` (it checks every 15 s, so 60–75 s into the dropout).
Those two rules guard the ballast and primary Xe fills. The AI's own opens of
those valves already refuse a stale level or ESP32 heartbeat.

`XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S` (seconds, 0–600, default 120) gives
such a dropout time to end:

- the heaters stay in force, but heater writes are refused while the rules
  are active, so the AI never acts on stale Setra readings;
- if the interlocks turn ok within the grace, writes are allowed again at
  once;
- otherwise the heaters are suspended when the grace runs out. That is
  60–75 s + the grace after the ESP32 went quiet: 3–3.3 min at the default.
  Like any suspension, it undoes itself if the interlocks are ok again within
  the restore window;
- any other rule suspends at once;
- `ln2`, `pneumatic` and `turbo` are untouched: interlocks never suspend them.

The status (`heater_hold`, `level_stale_grace_s`), `may_now` (also on the
Control page card) and the overview's warnings show a hold. The audit has a
`heater_hold` entry when one starts and ends while the heaters are in force,
and an `auto_disarm` (a suspension) if the grace runs out.

To change it (`0` = suspend at once, as before 2026-10-30), use a drop-in and
restart between experiments (a restart moves nothing; in arms mode it disarms
everything):
```bash
sudo mkdir -p /etc/systemd/system/xsphere-aicontrol.service.d
printf '[Service]\nEnvironment=XSPHERE_AICONTROL_LEVEL_STALE_GRACE_S=0\n' \
  | sudo tee /etc/systemd/system/xsphere-aicontrol.service.d/level-stale-grace.conf
sudo systemctl daemon-reload
sudo systemctl restart xsphere-aicontrol   # moves nothing
journalctl -u xsphere-aicontrol -n 30 | grep -i "level-stale grace"
```
To go back to the default, delete the drop-in, then reload and restart.

## Testing

- **On the DAQ PC**, run
  `C:\Users\xbox\anaconda3\python.exe -m pytest tests/test_aicontrol_*.py -q`.
  The tests use an in-process MQTT loopback and a fake slow-control responder,
  with no broker and no network.
- **`python -m aicontrol`** without the unit's environment starts a *test*
  instance:
  - its client id and topics live under `xsphere/test/…`;
  - it refuses any broker other than localhost;
  - its state (rails, audit, LN2 timers) is in `aicontrol/test-state/`, and
    it refuses production's `aicontrol/` state directory;
  - it falls back to Flask's server when waitress is missing.

  Run it on the DAQ PC, not on the Pi: there localhost **is** the live broker,
  so a test instance would see real data, and anything it is armed and railed
  for (on its own `xsphere/test/…` topics) would publish real commands.

  Never set `XSPHERE_AICONTROL_INSTANCE=production` off the Pi. The broker
  would keep kicking the real service off its client id, and the copy would
  obey the real arm buttons.
- **The operator profile:** the acceptance check in
  `aicontrol/operator/README.md`.

## Files

| Path | Contents |
|---|---|
| `config.py` | settings from the environment; production vs test instance |
| `bus.py` | MQTT client, caches, command-topic allowlist, waits |
| `zones.py` | zone, sensor, channel and valve maps detected from `state.yaml` |
| `rails.py` | rails schema, validation, `RailsStore` |
| `instrument.py` | the DAQ's grant (checking, polling), the shared secret, the sign-in hand-off and sessions |
| `arms.py` | grant or arms × suspensions ("in force"), the supervisor, LN2 timers, heater ramps |
| `actions.py`, `reads.py` | the write and read tools |
| `history.py` | registry → Telegraf map and the Flux templates |
| `mcp.py`, `tools.py`, `app.py` | MCP protocol, tool registry, Flask app |
| `templates/index.html` | the read-only status page |
| `xsphere-aicontrol.service` | systemd unit |
| `operator/` | the Claude Code operator profile template |
| `rails.json`, `audit.jsonl`, `runtime.json`, `continuity.json` | runtime state on the Pi (gitignored); `continuity.json` holds the suspensions and when the service was last alive |
| `test-state/` | a test instance's own runtime state (gitignored) |
