# LN₂ dewar scale: what the DAQ can read and set

Brief for a session working in **xsphere-daq**. The slow-control side is on branch
`claude/ln-dewar-scale` in Moore-Lab/xsphere-slow-control. **Until that branch is on the Pi,
none of the `scale_*` states below exist in `/api/state`.**

## What it is

A Global Industrial platform scale sits under the LN₂ supply dewar. Its RS-232 indicator
connects to xbox-pi through a PL2303 USB cable, and the slow-control service (`ScaleDriver`)
asks it for a weight once a second. Once a minute, on the minute, the service publishes the
**median of that minute's stable readings**, so somebody stepping on the platform for part of
a minute does not count. With it go the operator's **tare** (the dewar's printed tare) and the
**LN₂ mass = gross − tare**, each in kg and lb. That once-a-minute point is what InfluxDB stores.

## Setting the tare (the one write)

Same route the DAQ already uses for every slow-control write (`SlowLink.command`):

```
POST http://xbox-pi:8088/api/cmd
{"topic": "xsphere/commands/scale/ln_dewar/tare",
 "payload": {"value": 117.5, "unit": "kg"}}
```

```python
link.command("xsphere/commands/scale/ln_dewar/tare", {"value": 265.0, "unit": "lb"})
```

- **`unit` is required**, `"kg"` or `"lb"`; `"lbs"` and capitalised forms are accepted too.
  Dewars are labelled in either unit, so enter the number as printed and give its unit. The
  service stores the value as entered and converts it for display and the DB.
- **`value`** must be a finite number ≥ 0 (a numeric string is accepted). It must not exceed
  `scale.max_tare_kg` (1000 kg) in either unit. Booleans, `null`, `""`, NaN and ∞ are refused.
  `0` is allowed and means LN₂ = gross.
- **`{"ok": true}` from `/api/cmd` only means the panel relayed it.** It does not mean the
  service accepted the tare. To confirm, read the raw status (below): `last_tare` is
  `{"ok": true|false, "text": "...", "utc": "..."}`, and `tare_value` / `tare_unit` /
  `tare_set_utc` show the tare now in force. A refused tare leaves the old one in place.
- The tare persists across service restarts (`slowcontrol/scale_state.json` on the Pi) and
  stays in force until a new one is set. The Control page's "LN₂ dewar — scale" card sets the
  same thing.
- Setting the tare is an operator action. Keep it behind a human control on the panel, not
  among the AI agent's tools, unless Lucas says otherwise. (The DAQ's `system-model.md` already
  tells the AI never to POST to `/api/cmd`.)

## Through the registry instead (generic `/api/set` path)

Two registry states carry the command as their `control` block, so `slowpanel.py`'s
`set_state()` already builds the right payload with `build_payload()`:

| state | control.topic | control.payload |
|---|---|---|
| `scale_tare_kg` | `xsphere/commands/scale/ln_dewar/tare` | `{"value": "$value", "unit": "kg"}` |
| `scale_tare_lb` | `xsphere/commands/scale/ln_dewar/tare` | `{"value": "$value", "unit": "lb"}` |

**What the DAQ side would need to add** (in `xsphere_daq/slowpanel.py`):
- a numeric kind in `_coerce()`. Today it knows only `"bool"`, `"expr"` and tuples. It should
  reject bools, NaN, ∞ and negatives, and could cap the value at 1000 kg / 2204.6 lb;
- `SETTABLE["scale_tare_kg"] = <that kind>` and `SETTABLE["scale_tare_lb"] = <that kind>`;
- the read-only ids below in `SHOWN`, plus
  `RAW["scale"] = "xsphere/status/scale/ln_dewar"` for `last_tare`, the live reading and
  `last_minute`;
- optionally `scale_ln_kg` / `scale_gross_kg` in `HISTORY_IDS`. They change once a minute,
  so the 5 s history sampling only repeats values.

## What to read: states in `GET /api/state` → `snapshot.states`

| id | unit | from | meaning |
|---|---|---|---|
| `scale_connected` | – | status, 1 Hz | the scale is answering |
| `scale_stable` | – | status, 1 Hz | the latest answer was a stable weight (not "in motion") |
| `scale_live_kg` / `scale_live_lb` | kg / lb | status, 1 Hz | latest single reading, gross. **Not** the median. Goes stale while the scale is in motion |
| `scale_gross_kg` / `scale_gross_lb` | kg / lb | minute point | measured (gross) = 1-min median |
| `scale_tare_kg` / `scale_tare_lb` | kg / lb | status, 1 Hz | the tare in force, each in its own unit (settable, see above) |
| `scale_ln_kg` / `scale_ln_lb` | kg / lb | minute point | LN₂ = gross − tare |
| `scale_samples` | readings | minute point | stable readings behind the last median |

- The minute-point states have `period_s` 60. They are `fresh` for 90 s, then `stale`, then
  `invalid` after 300 s.
- A minute with fewer than 10 stable readings (`scale.min_samples`) carries no gross / LN₂, so
  those rows go stale instead of showing a crowded platform. **Treat a stale `scale_ln_*` as
  "no current value"**, not as the current mass.
- No `scale_ln_*` values exist until a tare has been set.

Raw status (`GET /api/state` → `state["xsphere/status/scale/ln_dewar"].payload`, retained,
1 Hz):
`connected, port, error, note, unit` (the unit the indicator is set to),
`stable, reading, reading_kg, reading_lb, motion, status_byte`,
`tare_kg, tare_lb, tare_value, tare_unit, tare_set_utc, last_tare`,
`window_s, min_samples, window_samples, window_unstable, last_minute`.

The minute point itself: `xsphere/sensors/scale/ln_dewar` (not retained; the panel caches the
last one under `state[...]`):
`{"gross_kg","gross_lb","tare_kg","tare_lb","ln_kg","ln_lb","samples","unstable","window_s","window_end_utc"}`.

## In InfluxDB

Measurement **`scale`**, tags `name=ln_dewar` and
`topic=xsphere/sensors/scale/ln_dewar`. Fields `gross_kg, gross_lb, tare_kg, tare_lb, ln_kg,
ln_lb` (float) and `samples, unstable` (int). One point per minute; all fields are optional.
The live 1 Hz reading is **not** stored. The DAQ cannot reach InfluxDB directly (port 8086 is
inside the Pi's docker network), so for history use aicontrol's `query_history`
(`scale_gross_*`, `scale_ln_*` and `scale_samples` are mapped) or Grafana.

## Caveats worth carrying over

- The indicator's frames carry **no unit**. The slow control assumes the unit in its
  `config.yaml` (`scale.unit`, shown as `unit` in the raw status). If someone switches the
  indicator with its unit key, the numbers are wrong by a factor of 2.2 until the config is
  changed.
- The slow control only ever sends the weight request. It never zeroes or tares the indicator.
  Zeroing is done by hand at the indicator, with nothing on the platform, before the dewar is
  rolled on.
