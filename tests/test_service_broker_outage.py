"""
End to end, offline: the whole slow-control service through a broker outage.

    python -m pytest tests/test_service_broker_outage.py -q   (from the repo root)

The real SlowControlService runs in the main thread (it installs signal
handlers) against a stub broker (tests/mqtt_stub_broker.py) and a fake PLC
(a register store; pymodbus is stubbed when it is not installed).  The
LabJack cube RTDs are published from inside the process, through the
service's own MQTT client, as the LabJack controller does on the Pi; a second,
test-only MQTT client plays the operator.  Timings are shrunk: PV interlock
stale after 1 s, MQTT watchdog timeout 1.5 s, grace 2 s.

What it pins down:
  * start-up with the broker away no longer raises — the PLC driver polls
    and, with no setpoint yet, every zone stays at the interlock's SP = 3 K;
  * an outage mid-run (longer than timeout + grace) does not exit, and the
    in-process LabJack → PV interlock path keeps working through it (local
    loopback), so the heater keeps its setpoint;
  * the readings published during the outage are not replayed to the broker;
  * a client that is wedged with the broker up still exits (SystemExit 1).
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


LJ_TOPIC = "xsphere/sensors/temperature/labjack/rtd/{}"


class InProcessLabJack:
    """Cube RTDs 1-3 at about 165 K, published every 0.2 s through the
    service's own MqttClient — the LabJack controller's path on the Pi."""

    def __init__(self, mqtt):
        self.mqtt = mqtt
        self.stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop.wait(0.2):
            for ch in (1, 2, 3):
                self.mqtt.publish_sensor("temperature", "labjack", "rtd", str(ch),
                                         payload={"value_c": 165.0 - K0,
                                                  "value_k": 165.0})


class Operator:
    """The Control page / aicontrol: its own test-only client."""

    def __init__(self, port):
        self.c = paho.Client(paho.CallbackAPIVersion.VERSION2,
                             client_id=f"xsphere-test-operator-{uuid.uuid4().hex[:6]}")
        self.c.reconnect_delay_set(1, 1)
        self.c.connect_async("127.0.0.1", port, 10)
        self.c.loop_start()

    def send(self, topic, payload):
        assert wait_for(self.c.is_connected)
        self.c.publish(topic, json.dumps(payload), qos=1).wait_for_publish(5)

    def close(self):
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

    def tripped():
        return svc._drivers[0]._interlock_tripped_was

    def sp_k(zone):
        return plc.sp_c(zone) + K0

    def scenario():
        # ── Start-up with no broker ────────────────────────────────────
        assert wait_for(lambda: svc._drivers and svc._drivers[0].is_polling)
        lj = InProcessLabJack(svc._mqtt)
        try:
            # The LabJack readings reach the PV interlock without a broker;
            # with no setpoint yet every zone stays at the first poll's 3 K.
            assert wait_for(lambda: not tripped())
            assert all(abs(sp_k(z) - 3.0) < 1e-3 for z in ("top", "bottom", "nozzle"))
            time.sleep(4.0)                         # > timeout 1.5 + grace 2
            assert not svc._mqtt.is_connected() and not tripped()

            # ── Broker up; the operator sets a PV source and a setpoint ─
            broker.port = rig.port
            broker.start()
            assert wait_for(svc._mqtt.is_connected)
            op = Operator(rig.port)
            try:
                op.send("xsphere/commands/pid/top/pv_expr", {"expr": "rtd3"})
                op.send("xsphere/commands/pid/top/setpoint", {"value_k": 170.0})
                assert wait_for(lambda: not tripped() and abs(sp_k("top") - 170.0) < 1e-3)
            finally:
                op.close()

            # ── The broker goes away for > timeout + grace ────────────
            broker.stop()
            assert wait_for(lambda: not svc._mqtt.is_connected())
            down_at = time.monotonic()
            samples = []
            while time.monotonic() - down_at < 5.0:
                samples.append((tripped(), round(sp_k("top"), 3)))
                time.sleep(0.1)
            seen["outage_samples"] = samples
            assert svc._drivers[0].is_polling

            # ── Back ──────────────────────────────────────────────────
            n_lj_before = len(broker.received_on(LJ_TOPIC.format(3)))
            broker.start()
            assert wait_for(svc._mqtt.is_connected)
            time.sleep(0.4)
            # No backlog: only the couple of readings since the reconnect.
            seen["lj_after_reconnect"] = len(broker.received_on(LJ_TOPIC.format(3))) - n_lj_before
            seen["sp_after"] = sp_k("top")
            seen["heartbeats"] = len(broker.received_on("xsphere/status/service/heartbeat"))
        finally:
            lj.stop.set()

    code, err = run_service(svc, scenario)
    if err:
        raise err
    assert code is None                             # never exited
    # Through the whole outage: never tripped, setpoint held at 170 K.
    assert seen["outage_samples"] and set(seen["outage_samples"]) == {(False, 170.0)}
    assert abs(seen["sp_after"] - 170.0) < 1e-3
    assert seen["lj_after_reconnect"] <= 4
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
