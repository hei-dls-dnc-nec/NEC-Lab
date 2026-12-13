"""Remote spring MQTT endpoints for Bodmen (Phase 1)."""

from __future__ import annotations

from source_controller.internal.helpers import (
    parse_float,
    publish,
    save_spring_flow,
    subscribe,
)


def subscribe_spring_flow() -> None:
    """Subscribe to Bodmen's remote spring flow sensor."""
    TOPIC = "spring/bodmen/flow_lpm"
    subscribe(TOPIC, _on_spring_flow)


def _on_spring_flow(payload: str) -> None:
    """Parse an incoming remote spring flow reading and save it."""
    if payload.strip() == "":
        save_spring_flow(None)
        return

    value = parse_float(payload)
    if value is not None and value >= 0.0:
        save_spring_flow(value)


def set_spring_valve(is_open: bool) -> None:
    """Command Bodmen's remote spring valve."""
    # TODO: Implement set_spring_valve (see lab instructions).
    raise NotImplementedError("TODO: implement set_spring_valve")
