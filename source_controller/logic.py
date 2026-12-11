"""Control logic for the Bodmen source controller (Phase 4)."""

from __future__ import annotations

from source_controller.internal.helpers import (
    get_auto_shutoff_enable,
    get_inflow_lpm,
    get_leak_threshold_pct,
    get_mode,
    get_spring_flow_lpm,
    get_turbidity_limit_ntu,
    get_turbidity_ntu,
)
from source_controller.modbus import write_inlet_valve
from source_controller.mqtt import set_spring_valve


def open_valves() -> None:
    """Open both Bodmen valves in the safe hydraulic order."""
    # TODO: Implement open_valves (see lab instructions).
    raise NotImplementedError("TODO: implement open_valves")


def close_valves() -> None:
    """Close both Bodmen valves in the safe hydraulic order."""
    # TODO: Implement close_valves (see lab instructions).
    raise NotImplementedError("TODO: implement close_valves")


def is_turbidity_alarm() -> bool:
    """Return True when spring turbidity exceeds the configured limit."""
    # TODO: Implement is_turbidity_alarm (see lab instructions).
    raise NotImplementedError("TODO: implement is_turbidity_alarm")


def should_auto_open() -> bool:
    """Decide whether Bodmen valves should stay open in automatic mode."""
    # TODO: Implement should_auto_open (see lab instructions).
    raise NotImplementedError("TODO: implement should_auto_open")


def compute_leak_alarm() -> bool:
    """Return True when spring-to-reservoir pipe loss exceeds the threshold."""
    MIN_FLOW_LPM = 1.0
    flow = get_spring_flow_lpm()
    inflow = get_inflow_lpm()
    if flow is None or inflow is None or flow < MIN_FLOW_LPM:
        return False
    loss_pct = (flow - inflow) / flow * 100.0
    return loss_pct > get_leak_threshold_pct()


def decide_valve_open() -> bool:
    """Decide whether Bodmen valves should be open, applying manual overrides."""
    mode = get_mode()
    if mode == "force_open":
        return True
    if mode == "force_close":
        return False
    return should_auto_open()
