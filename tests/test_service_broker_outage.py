"""
End to end, offline: the whole slow-control service through a broker outage.

    python -m pytest tests/test_service_broker_outage.py -q   (from the repo root)

The real SlowControlService runs in the main thread (it installs signal
handlers) against a stub broker (tests/mqtt_stub_broker.py) and a fake PLC
(a register store; pymodbus is stubbed when it is not installed).  A second
test-only MQTT client plays the LabJack feed and the operator.  Timings are
shrunk: PV interlock stale after 1 s, MQTT watchdog timeout 1.5 s, grace 2 s.

What it pins down:
  * start-up with the broker away no longer raises — the PLC driver polls
    and the PV interlock holds every zone at SP = 3 K meanwhile;
  * an outage mid-run (longer than timeout + grace) does not exit;
  * a client that is wedged with the broker up still exits (SystemExit 1);
  * what happens to a heater setpoint across the outage (see the test).
"""

import json
import struct
import sys
import threading
import time
import types
import uuid

import paho.mqtt.client as paho
import pytest

try:
    import pymodbus.client      # noqa: F401
    import pymodbus.exceptions  # noqa: F401
except ImportError:             # the DAQ PC has no pymodbus
    _pm = types.ModuleType("pymodbus")
    _pm_client = types.ModuleType("pymodbus.client")
    _pm_exc = types.ModuleType("pymodbus.exceptions")

    class _StubClient:
        def __init__(self, *a, **k): ...
        def connect(self): return False
        def close(self): ...

    class _StubException(Exception): ...

    _pm_client.ModbusTcpClient = _StubClient
    _pm_exc.ModbusException = _StubException
    _pm.client, _pm.exceptions = _pm_client, _pm_exc
    sys.modules.update({"pymodbus": _pm, "pymodbus.client": _pm_client,
                        "pymodbus.exceptions": _pm_exc})

from mqtt_stub_broker import StubBroker                                 # noqa: E402
from slowcontrol.core import service as service_mod                     # noqa: E402
from slowcontrol.core.config import ServiceConfig                       # noqa: E402
from slowcontrol.drivers import plc as plc_mod                          # noqa: E402
from slowcontrol.drivers.plc import _pid_reg                            # noqa: E402

K0 = 273.15
SP_SAFE_C = 3.0 - K0


class _Result:
    def __init__(self, registers=None, bits=None):
        self.registers = registers or []
        self.bits = bits or []

    def isError(self):
        return False


class FakePlc:
    """Holding registers and coils, nothing else."""

    connected = True

    def __init__(self):
        self.regs, self.coils = {}, {}
        self.lock = threading.Lock()

    def connect(self):
        return True

    def close(self):
        pass

    def read_holding_registers(self, address, count=1):
        with self.lock:
            return _Result(registers=[self.regs.get(address + i, 0) for i in range(count)])

    def write_register(self, address, value):
        with self.lock:
            self.regs[address] = int(value)
        return _Result()

    def write_registers(self, address, values):
        with self.lock:
            for i, v in enumerate(values):
                self.regs[address + i] = int(v)
        return _Result()

    def read_coils(self, address, count=1):
        with self.lock:
            return _Result(bits=[bool(self.coils.get(address + i, False)) for i in range(count)])

    def write_coil(self, address, value):
        with self.lock:
            self.coils[address] = bool(value)
        return _Result()

    def float_at(self, address):
        with self.lock:
            lo, hi = self.regs.get(address, 0), self.regs.get(address + 1, 0)
        return struct.unpack(">f", struct.pack(">I", (hi << 16) | lo))[0]

    def sp_c(self, zone):
        return self.float_at(_pid_reg(zone, "sp"))


def wait_for(cond, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


class Feeder:
    """The LabJack (cube RTDs 1-3, about 165 K) and an operator, on their own
    test-only client.  Publishes only while the broker is up."""

    def __init__(self, port):
        self.c = paho.Client(paho.CallbackAPIVersion.VERSION2,
                             client_id=f"xsphere-test-feeder-{uuid.uuid4().hex[:6]}")
        self.c.reconnect_delay_set(1, 1)
        self.c.connect_async("127.0.0.1", port, 10)
        self.c.loop_start()
        self.feeding = threading.Event()
        self.stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop.wait(0.2):
            if self.feeding.is_set() and self.c.is_connected():
                for ch in (1, 2, 3):
                    self.c.publish(f"xsphere/sensors/temperature/labjack/rtd/{ch}",
                                   json.dumps({"value_c": 165.0 - K0,
                                               "value_k": 165.0}), qos=0)

    def send(self, topic, payload):
        assert wait_for(self.c.is_connected)
        self.c.publish(topic, json.dumps(payload), qos=1).wait_for_publish(5)

    def close(self):
        self.stop.set()
        self.c.loop_stop()
        self.c.disconnect()


@pytest.fixture
def rig(monkeypatch):
    plc = FakePlc()
    monkeypatch.setattr(plc_mod, "ModbusTcpClient", lambda *a, **k: plc)
    broker = StubBroker().start()
    port = broker.port
    broker.stop()                                   # the service starts without it

    cfg = ServiceConfig()
    cfg.mqtt.host, cfg.mqtt.port = "127.0.0.1", port
    cfg.mqtt.client_id = f"xsphere-test-service-{uuid.uuid4().hex[:6]}"
    cfg.mqtt.keepalive = 10
    cfg.mqtt.reconnect_max_s = 1
    cfg.plc.poll_interval = 0.1
    cfg.plc.pv_stale_s = 1.0
    cfg.heartbeat_interval = 0.25
    cfg.watchdog_timeout_s = 1.5
    cfg.watchdog_broker_grace_s = 2.0
    cfg.driver_poll_watchdog_s = 30.0
    for sub in (cfg.omega, cfg.nge, cfg.turbovac, cfg.level_probe):
        sub.enabled = False
    cfg.autovalve.enabled = False
    monkeypatch.setattr(service_mod, "_HAS_LABJACK", False)
    svc = service_mod.SlowControlService(cfg)
    yield types.SimpleNamespace(plc=plc, broker=broker, port=port, cfg=cfg, svc=svc)
    broker.stop()


def run_service(svc, scenario):
    """svc.run() in this (main) thread; `scenario` in another.  Returns
    (exit code or None, scenario exception or None)."""
    err = []

    def drive():
        try:
            scenario()
        except BaseException as exc:                # noqa: BLE001
            err.append(exc)
        finally:
            svc._stop_event.set()

    t = threading.Thread(target=drive, daemon=True)
    t.start()
    code = None
    try:
        svc.run()
    except SystemExit as exc:
        code = exc.code
        svc._stop_event.set()
        for ctrl in svc._controllers:
            ctrl.stop()
        for d in svc._drivers:
            d.stop()
        svc._mqtt.disconnect()
    t.join(timeout=60)
    return code, (err[0] if err else None)


def test_the_service_rides_out_a_broker_outage(rig):
    plc, broker, svc = rig.plc, rig.broker, rig.svc
    seen = {}

    def scenario():
        # ── Start-up with no broker: up, polling, interlock holding 3 K ──
        assert wait_for(lambda: svc._drivers and svc._drivers[0].is_polling)
        assert wait_for(lambda: all(abs(plc.sp_c(z) - SP_SAFE_C) < 1e-3
                                    for z in ("top", "bottom", "nozzle")))
        time.sleep(4.0)                             # > timeout 1.5 + grace 2
        assert not svc._mqtt.is_connected()

        # ── Broker up; LabJack feed and a setpoint ─────────────────────
        broker.port = rig.port
        broker.start()
        assert wait_for(svc._mqtt.is_connected)
        feeder = Feeder(rig.port)
        try:
            feeder.feeding.set()
            feeder.send("xsphere/commands/pid/top/pv_expr", {"expr": "rtd3"})
            feeder.send("xsphere/commands/pid/top/setpoint", {"value_k": 170.0})
            # (main writes a setpoint at once even while tripped; the next
            # poll puts 3 K back until the LabJack feed clears the trip.)
            assert wait_for(lambda: svc._drivers[0]._interlock_tripped_was is False
                            and abs(plc.sp_c("top") - (170.0 - K0)) < 1e-3)

            # ── The backup: broker away for > timeout + grace ─────────
            broker.stop()
            assert wait_for(lambda: not svc._mqtt.is_connected())
            assert wait_for(lambda: abs(plc.sp_c("top") - SP_SAFE_C) < 1e-3,
                            timeout=5)              # tripped: LabJack stale
            time.sleep(4.5)
            assert svc._drivers[0].is_polling

            # ── Back ──────────────────────────────────────────────────
            broker.start()
            assert wait_for(svc._mqtt.is_connected)
            # The service never restarted, so the setpoint it held in memory
            # is still there and comes back once the interlock clears —
            # exactly as after a LabJack dropout.  (A restart would have
            # dropped it and left the zone at 3 K.)
            seen["sp_back"] = wait_for(
                lambda: abs(plc.sp_c("top") - (170.0 - K0)) < 1e-3, timeout=8)
            # The heartbeat published during the outage reached the broker
            # once, as its newest value.
            seen["heartbeats"] = len(broker.received_on("xsphere/status/service/heartbeat"))
        finally:
            feeder.close()

    code, err = run_service(svc, scenario)
    if err:
        raise err
    assert code is None                             # never exited
    assert seen["sp_back"] is True
    assert seen["heartbeats"] >= 1


def test_a_wedged_client_still_restarts_the_service(rig):
    broker, svc = rig.broker, rig.svc
    broker.start()

    def scenario():
        assert wait_for(svc._mqtt.is_connected)
        time.sleep(1.0)

        def queue_full(*a, **k):
            info = paho.MQTTMessageInfo(0)
            info.rc = paho.MQTT_ERR_QUEUE_SIZE
            return info
        svc._mqtt._client.publish = queue_full      # 2026-06-07
        # timeout 1.5 s + grace 2 s + a heartbeat or two; the exit ends run()
        # and sets the stop event, which ends this wait early.
        svc._stop_event.wait(10)

    t0 = time.monotonic()
    code, err = run_service(svc, scenario)
    if err:
        raise err
    assert code == 1
    assert time.monotonic() - t0 < 9
