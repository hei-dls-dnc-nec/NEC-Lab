"""Modbus-to-MQTT SCADA relays for Bodmen (Phase 3)."""

from __future__ import annotations

from source_controller.internal.helpers import publish
from source_controller.modbus import read_inflow_lpm, read_turbidity_ntu


def relay_inflow() -> float:
    """Read Bodmen reservoir inflow from Modbus and publish it for SCADA."""
    TOPIC = "controller/spring/bodmen/inflow_lpm/state"
    inflow_lpm = read_inflow_lpm()
    publish(TOPIC, inflow_lpm, retain=True)
    return inflow_lpm


def relay_turbidity() -> float:
    """Read Bodmen spring turbidity from Modbus and publish it for SCADA."""
    # TODO: Implement relay_turbidity (see lab instructions).
    raise NotImplementedError("TODO: implement relay_turbidity")
