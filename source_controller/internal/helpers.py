"""Simple student-facing helper functions backed by the internal runtime.

Hides locks, threads, broker prefixing, and protocol clients so the 4 top-level
student files (`mqtt.py`, `modbus.py`, `relay.py`, `logic.py`) stay short and flat.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import threading

from source_controller.internal.modbus_core import ModbusCore
from source_controller.internal.mqtt_core import ControllerState, MqttCore, parse_float

__all__ = [
    "RuntimeContext",
    "set_context",
    "reset_context",
    "subscribe",
    "publish",
    "parse_float",
    "save_spring_flow",
    "read_input_register",
    "write_coil",
    "get_mode",
    "get_turbidity_ntu",
    "get_turbidity_limit_ntu",
    "get_auto_shutoff_enable",
    "get_spring_flow_lpm",
    "get_inflow_lpm",
    "get_leak_threshold_pct",
]


@dataclass
class RuntimeContext:
    """Active MQTT/Modbus clients and shared state wired by `internal/runtime.py`."""

    mqtt: MqttCore | None
    modbus: ModbusCore | None
    state: ControllerState
    lock: threading.Lock
    wake_event: threading.Event


_context: RuntimeContext | None = None


def set_context(context: RuntimeContext) -> None:
    """Register the active runtime context used by student helper functions."""
    global _context
    _context = context


def reset_context() -> None:
    """Clear the active runtime context (used in tests and shutdown)."""
    global _context
    _context = None


def _require_context() -> RuntimeContext:
    if _context is None:
        raise RuntimeError("Controller runtime is not initialized")
    return _context


# ------------------------------------------------------------------
# MQTT Helpers (used by mqtt.py and relay.py)
# ------------------------------------------------------------------


def subscribe(topic: str, handler: Callable[[str], None]) -> None:
    """Subscribe to an MQTT topic (topic prefix is added automatically)."""
    ctx = _require_context()
    if ctx.mqtt is None:
        raise RuntimeError("MQTT client is not initialized")
    ctx.mqtt.subscribe(topic, handler)


def publish(topic: str, payload: str | float | int | bool, *, retain: bool = True) -> None:
    """Publish a value to an MQTT topic (topic prefix is added automatically)."""
    ctx = _require_context()
    if ctx.mqtt is None:
        raise RuntimeError("MQTT client is not initialized")
    ctx.mqtt.publish(topic, payload, retain=retain)


def save_spring_flow(value: float | None) -> None:
    """Store the latest remote spring flow reading (L/min) and wake the control loop."""
    ctx = _require_context()
    with ctx.lock:
        ctx.state.flow_lpm = value
    ctx.wake_event.set()


# ------------------------------------------------------------------
# Modbus Helpers (used by modbus.py)
# ------------------------------------------------------------------


def read_input_register(address: int) -> int:
    """Read a single 16-bit Modbus input register (FC 4) at 0-based `address`."""
    ctx = _require_context()
    if ctx.modbus is None:
        raise RuntimeError("Modbus client is not initialized")
    return ctx.modbus.read_input_register(address)


def write_coil(address: int, value: bool) -> None:
    """Write a single Modbus coil (FC 5) at 0-based `address`."""
    ctx = _require_context()
    if ctx.modbus is None:
        raise RuntimeError("Modbus client is not initialized")
    ctx.modbus.write_coil(address, value)


# ------------------------------------------------------------------
# State Getters (used by logic.py)
# ------------------------------------------------------------------


def get_mode() -> str:
    """Return the operator-selected operating mode (`auto`, `force_open`, `force_close`)."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.mode


def get_turbidity_ntu() -> float | None:
    """Return the latest reservoir turbidity reading in NTU, or None if unavailable."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.turbidity_ntu


def get_turbidity_limit_ntu() -> float:
    """Return the configured maximum turbidity limit in NTU."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.turbidity_limit_ntu


def get_auto_shutoff_enable() -> bool:
    """Return whether automatic turbidity valve shutoff is enabled."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.auto_shutoff_enable


def get_spring_flow_lpm() -> float | None:
    """Return the latest remote spring flow reading in L/min, or None if unavailable."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.flow_lpm


def get_inflow_lpm() -> float | None:
    """Return the latest reservoir inflow reading in L/min, or None if unavailable."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.inflow_lpm


def get_leak_threshold_pct() -> float:
    """Return the configured pipe leak alarm threshold in percent."""
    ctx = _require_context()
    with ctx.lock:
        return ctx.state.leak_threshold_pct
