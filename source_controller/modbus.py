"""Local reservoir Modbus TCP endpoints for Bodmen (Phase 2)."""

from __future__ import annotations

from source_controller.internal.helpers import read_input_register, write_coil


def read_inflow_lpm() -> float:
    """Read Bodmen reservoir inflow in L/min."""
    INFLOW_REGISTER = 2
    INFLOW_SCALE = 10.0
    raw = read_input_register(INFLOW_REGISTER)
    return raw / INFLOW_SCALE


def read_turbidity_ntu() -> float:
    """Read Bodmen spring turbidity in NTU."""
    # TODO: Implement read_turbidity_ntu (see lab instructions).
    raise NotImplementedError("TODO: implement read_turbidity_ntu")


def write_inlet_valve(is_open: bool) -> None:
    """Command Bodmen local inlet valve."""
    # TODO: Implement write_inlet_valve (see lab instructions).
    raise NotImplementedError("TODO: implement write_inlet_valve")
