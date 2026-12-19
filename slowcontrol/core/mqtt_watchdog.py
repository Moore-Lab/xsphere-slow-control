"""
Layer 1 — the MQTT self-watchdog, run once per heartbeat by the service.

It was added on 2026-06-08 (commit e959224) after the 2026-06-07 power
outage: paho came back with its TCP socket up but every publish returning
rc=15 (queue full), and the service stayed mute for ~35 h.  Exiting is the
cure for that — systemd restarts the service with a fresh paho client.

It is not the cure for a broker that is simply away.  The weekly IOTstack
backup stops Mosquitto for ~22 min; the watchdog used to exit 60 s in, and the
restarted service then died at once on the refused connection, every minute
until the broker was back (21 restarts on 2026-12-13).  A fresh client cannot
reach an absent broker any better than the old one, and the restarts dropped
everything the service held in memory (the PID setpoint / PV expressions
among it).

So when no publish has succeeded for `timeout_s`, the watchdog asks the
broker directly (MqttClient.probe_broker: a separate TCP connection and an
MQTT CONNECT / CONNACK):

  * the broker does not answer  → BROKER_AWAY: stay up.  Hardware polling and
    the PV interlock in PlcDriver carry on (the interlock trips 10 s after the
    LabJack readings stop arriving, as they reach it through the broker), and
    paho keeps reconnecting.  Logged once a minute.
  * the broker answers          → give paho `grace_s` to reconnect on its own
    (its backoff tops out at mqtt.reconnect_max_s); RECONNECTING meanwhile.
  * the broker has answered every probe for `grace_s` and the client still
    has no successful publish → WEDGED: the service exits as before.

The probe only runs while the client is unhealthy, so a healthy service opens
no extra connections.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

OK = "ok"
BROKER_AWAY = "broker_away"
RECONNECTING = "reconnecting"
WEDGED = "wedged"


class MqttWatchdog:
    def __init__(self, mqtt, timeout_s: float, grace_s: float,
                 log_every_s: float = 60.0,
                 clock: Callable[[], float] = time.monotonic):
        self._mqtt = mqtt
        self._timeout = float(timeout_s)
        self._grace = float(grace_s)
        self._log_every = float(log_every_s)
        self._clock = clock
        self._unhealthy = False
        self._broker_up_since: Optional[float] = None
        self._last_away_log = float("-inf")

    def check(self) -> str:
        """One verdict: OK, BROKER_AWAY, RECONNECTING or WEDGED (exit)."""
        if self._timeout <= 0:
            return OK
        since_ok = self._mqtt.seconds_since_publish_ok()
        now = self._clock()
        if since_ok <= self._timeout:
            if self._unhealthy:
                log.info("MQTT watchdog: publishing again — the service "
                         "stayed up through it")
            self._unhealthy = False
            self._broker_up_since = None
            self._last_away_log = float("-inf")
            return OK

        self._unhealthy = True
        if not self._mqtt.probe_broker():
            self._broker_up_since = None
            if now - self._last_away_log >= self._log_every:
                self._last_away_log = now
                s = self._mqtt.outage_summary()
                log.warning(
                    "MQTT broker at %s:%d unreachable — no successful publish "
                    "for %.0f s, %s. Staying up: hardware polling and the PV "
                    "interlock carry on, paho keeps reconnecting. Held so far: "
                    "%d retained topics, %d commands / events; %d sensor "
                    "readings dropped.",
                    self._mqtt.host, self._mqtt.port, since_ok,
                    "client connected" if self._mqtt.is_connected()
                    else f"client disconnected {self._mqtt.seconds_disconnected():.0f} s",
                    s["retained_topics"], s["held_now"], s["dropped_sensor"])
            return BROKER_AWAY

        if self._broker_up_since is None:
            self._broker_up_since = now
        up_for = now - self._broker_up_since
        if up_for >= self._grace:
            log.error("MQTT watchdog tripped: the broker at %s:%d has answered "
                      "a fresh connection for %.0f s, but this client (%s) has "
                      "had no successful publish in %.0f s (timeout %.0f s) — "
                      "it is wedged. Exiting so systemd can restart with a "
                      "fresh client.",
                      self._mqtt.host, self._mqtt.port, up_for,
                      "connected" if self._mqtt.is_connected() else "not connected",
                      since_ok, self._timeout)
            return WEDGED
        log.warning("MQTT watchdog: the broker answers, but this client has "
                    "had no successful publish in %.0f s — giving paho %.0f s "
                    "more to reconnect before restarting the service",
                    since_ok, self._grace - up_for)
        return RECONNECTING
