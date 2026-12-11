"""Internal runtime, poll loop, and signal handling for the Bodmen source controller."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import signal
import threading

from source_controller.internal.config import load_config
from source_controller.internal.helpers import RuntimeContext, reset_context, set_context
from source_controller.internal.modbus_core import (
    ModbusBusyError,
    ModbusClientError,
    ModbusCore,
)
from source_controller.internal.mqtt_core import ControllerState, MqttCore
from source_controller.logic import (
    close_valves,
    compute_leak_alarm,
    decide_valve_open,
    is_turbidity_alarm,
    open_valves,
)
from source_controller.modbus import write_inlet_valve
from source_controller.mqtt import set_spring_valve, subscribe_spring_flow
from source_controller.relay import relay_inflow, relay_turbidity

LOGGER = logging.getLogger(__name__)


@dataclass
class ValveSyncState:
    """Tracks last commanded valve states so we command on change, reconnect, or retry only."""

    last_valve_cmd: bool | None = None
    last_spring_valve_cmd: bool | None = None
    last_inlet_valve_cmd: bool | None = None
    last_mqtt_connect_count: int = 0
    last_observed_spring_valve: bool | None = None
    modbus_was_down: bool = False
    warned_todo: set[str] = field(default_factory=set)


def _warn_not_implemented(
    warned_todo: set[str] | None,
    fallback_key: str,
    exc: NotImplementedError,
) -> None:
    """Log a single warning per unimplemented student endpoint."""
    detail = str(exc).strip() or fallback_key
    if warned_todo is None:
        LOGGER.warning("Skipping unimplemented endpoint (%s)", detail)
        return
    if detail not in warned_todo:
        warned_todo.add(detail)
        LOGGER.warning("Skipping unimplemented endpoint (%s)", detail)


def setup_logging(level_name: str) -> None:
    """Configure root logging with timestamps and level names."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def clear_relays_on_loss(
    mqtt_core: MqttCore,
    state: ControllerState,
    lock: threading.Lock,
) -> None:
    """Clear all three relay topics on Modbus loss while keeping status `online` (Rule 7)."""
    with lock:
        had_values = (
            state.inflow_lpm is not None
            or state.turbidity_ntu is not None
            or state.inlet_valve_open is not None
        )
        state.inflow_lpm = None
        state.turbidity_ntu = None
        state.inlet_valve_open = None

    # Publish `""` once when transitioning from live values to unavailable.
    if had_values:
        mqtt_core.publish_inflow_lpm(None, force=True)
        mqtt_core.publish_turbidity_ntu(None, force=True)
        mqtt_core.publish_inlet_valve(None, force=True)


def poll_and_relay(
    modbus_core: ModbusCore,
    mqtt_core: MqttCore,
    state: ControllerState,
    lock: threading.Lock,
    warned_todo: set[str] | None = None,
) -> bool:
    """Poll Bodmen's local Modbus endpoints and relay values to SCADA.

    Calls the student's `relay_inflow()` and `relay_turbidity()` plus the internal
    inlet-valve status relay. Clears all three relay topics with `""` on Modbus loss.
    """
    try:
        try:
            inflow_lpm = relay_inflow()
        except NotImplementedError as exc:
            _warn_not_implemented(warned_todo, "relay_inflow", exc)
        else:
            with lock:
                state.inflow_lpm = inflow_lpm

        try:
            turbidity_ntu = relay_turbidity()
        except NotImplementedError as exc:
            _warn_not_implemented(warned_todo, "relay_turbidity", exc)
        else:
            with lock:
                state.turbidity_ntu = turbidity_ntu

        inlet_valve_open = modbus_core.read_inlet_valve()
        with lock:
            state.inlet_valve_open = inlet_valve_open
        mqtt_core.publish_inlet_valve(inlet_valve_open)
    except ModbusClientError as exc:
        LOGGER.warning("Modbus poll failed (%s); clearing relayed values", exc)
        clear_relays_on_loss(mqtt_core, state, lock)
        return False

    return True


def run_control_step(
    modbus_core: ModbusCore,
    mqtt_core: MqttCore,
    state: ControllerState,
    lock: threading.Lock,
    sync: ValveSyncState,
) -> None:
    """Run one poll cycle: relay Modbus -> evaluate logic -> publish alarms -> actuate valves."""
    # 1. Poll Bodmen's local Modbus sensors and relay changes to MQTT.
    modbus_ok = poll_and_relay(modbus_core, mqtt_core, state, lock, sync.warned_todo)

    if not modbus_ok:
        sync.modbus_was_down = True
        sync.last_valve_cmd = None
        sync.last_inlet_valve_cmd = None
    elif sync.modbus_was_down:
        sync.modbus_was_down = False
        sync.last_valve_cmd = None

    # 2. Snapshot previous alarms and remote valve feedback under lock.
    with lock:
        mode = state.mode
        auto_shutoff_enable = state.auto_shutoff_enable
        observed_spring_valve = state.spring_valve_open
        prev_turbidity_lockout = state.turbidity_lockout
        prev_leak_alarm = state.leak_alarm

    # 3. Compute alarms and the open/close decision via student logic functions.
    valve_open: bool | None
    if modbus_ok:
        try:
            turbidity_lockout = is_turbidity_alarm()
        except NotImplementedError as exc:
            _warn_not_implemented(sync.warned_todo, "is_turbidity_alarm", exc)
            turbidity_lockout = False

        try:
            leak_alarm = compute_leak_alarm()
        except NotImplementedError as exc:
            _warn_not_implemented(sync.warned_todo, "compute_leak_alarm", exc)
            leak_alarm = False

        try:
            valve_open = decide_valve_open()
        except NotImplementedError as exc:
            _warn_not_implemented(sync.warned_todo, "decide_valve_open", exc)
            valve_open = None
    else:
        # While blind to Modbus, preserve any active turbidity alarm so the remote
        # spring valve never re-opens automatically without a fresh turbidity reading.
        turbidity_lockout = prev_turbidity_lockout
        try:
            leak_alarm = compute_leak_alarm()
        except NotImplementedError as exc:
            _warn_not_implemented(sync.warned_todo, "compute_leak_alarm", exc)
            leak_alarm = False

        if mode == "auto":
            valve_open = not (auto_shutoff_enable and turbidity_lockout)
        else:
            try:
                valve_open = decide_valve_open()
            except NotImplementedError as exc:
                _warn_not_implemented(sync.warned_todo, "decide_valve_open", exc)
                valve_open = None

    # 4. Store and publish alarms on change (Rule 5).
    with lock:
        state.turbidity_lockout = turbidity_lockout
        state.leak_alarm = leak_alarm

    if turbidity_lockout != prev_turbidity_lockout:
        LOGGER.info("Turbidity lockout -> %s", turbidity_lockout)
        mqtt_core.publish_turbidity_lockout(turbidity_lockout)

    if leak_alarm != prev_leak_alarm:
        LOGGER.info("Leak alarm -> %s", leak_alarm)
        mqtt_core.publish_leak_alarm(leak_alarm)

    # If the valve decision function is not implemented yet, skip actuation cleanly.
    if valve_open is None:
        sync.last_observed_spring_valve = observed_spring_valve
        return

    # 5. Actuate valves on change, reconnect, recovery, or Exception 6 retry only.
    mqtt_connected = mqtt_core.is_connected
    mqtt_connect_count = mqtt_core.connect_count
    reconnected = mqtt_connect_count != sync.last_mqtt_connect_count

    spring_state_changed = observed_spring_valve != sync.last_observed_spring_valve
    spring_state_mismatch = (
        spring_state_changed
        and observed_spring_valve is not None
        and observed_spring_valve != valve_open
    )

    if modbus_ok and mqtt_connected:
        if sync.last_valve_cmd != valve_open:
            try:
                if valve_open:
                    open_valves()
                else:
                    close_valves()
            except NotImplementedError as exc:
                _warn_not_implemented(
                    sync.warned_todo,
                    "open_valves" if valve_open else "close_valves",
                    exc,
                )
                sync.last_valve_cmd = valve_open
                sync.last_mqtt_connect_count = mqtt_connect_count
            except ModbusBusyError as exc:
                # Simulation fail-safe start: keep relays intact and retry on next poll tick.
                LOGGER.warning("%s; will retry valve command on next poll", exc)
                sync.last_valve_cmd = None
            except ModbusClientError as exc:
                LOGGER.warning("Failed to command inlet valve (%s); clearing relays", exc)
                clear_relays_on_loss(mqtt_core, state, lock)
                sync.modbus_was_down = True
                sync.last_valve_cmd = None
                sync.last_inlet_valve_cmd = None
            else:
                LOGGER.info(
                    "Commanded both valves -> %s",
                    "open" if valve_open else "closed",
                )
                sync.last_valve_cmd = valve_open
                sync.last_inlet_valve_cmd = valve_open
                sync.last_spring_valve_cmd = valve_open
                sync.last_mqtt_connect_count = mqtt_connect_count
        elif reconnected or spring_state_mismatch:
            try:
                set_spring_valve(valve_open)
            except NotImplementedError as exc:
                _warn_not_implemented(sync.warned_todo, "set_spring_valve", exc)
                sync.last_spring_valve_cmd = valve_open
                sync.last_mqtt_connect_count = mqtt_connect_count
            else:
                LOGGER.info(
                    "Re-synced remote spring valve (MQTT) -> %s",
                    "open" if valve_open else "closed",
                )
                sync.last_spring_valve_cmd = valve_open
                sync.last_mqtt_connect_count = mqtt_connect_count

    elif not modbus_ok and mqtt_connected:
        # Modbus is down: still allow commanding the remote spring valve over MQTT.
        if (
            sync.last_spring_valve_cmd != valve_open
            or reconnected
            or spring_state_mismatch
        ):
            try:
                set_spring_valve(valve_open)
            except NotImplementedError as exc:
                _warn_not_implemented(sync.warned_todo, "set_spring_valve", exc)
                sync.last_spring_valve_cmd = valve_open
                sync.last_mqtt_connect_count = mqtt_connect_count
            else:
                LOGGER.info(
                    "Commanded remote spring valve (MQTT) -> %s",
                    "open" if valve_open else "closed",
                )
                sync.last_spring_valve_cmd = valve_open
                sync.last_mqtt_connect_count = mqtt_connect_count

    elif modbus_ok and not mqtt_connected:
        # MQTT is disconnected: keep the local inlet valve synced; full dual-valve
        # actuation will run once MQTT connects.
        if sync.last_inlet_valve_cmd != valve_open:
            try:
                write_inlet_valve(valve_open)
            except NotImplementedError as exc:
                _warn_not_implemented(sync.warned_todo, "write_inlet_valve", exc)
                sync.last_inlet_valve_cmd = valve_open
            except ModbusBusyError as exc:
                LOGGER.warning("%s; will retry inlet valve command on next poll", exc)
            except ModbusClientError as exc:
                LOGGER.warning("Failed to command inlet valve (%s); clearing relays", exc)
                clear_relays_on_loss(mqtt_core, state, lock)
                sync.modbus_was_down = True
                sync.last_inlet_valve_cmd = None
                sync.last_valve_cmd = None
            else:
                LOGGER.info(
                    "Commanded local inlet valve (Modbus) -> %s",
                    "open" if valve_open else "closed",
                )
                sync.last_inlet_valve_cmd = valve_open

    sync.last_observed_spring_valve = observed_spring_valve


def main(argv: list[str] | None = None) -> None:
    """Load configuration, start MQTT/Modbus, and run the poll loop until SIGINT/SIGTERM."""
    config = load_config(argv)
    setup_logging(config.log_level)

    lock = threading.Lock()
    wake_event = threading.Event()
    stop_event = threading.Event()
    state = ControllerState()
    sync = ValveSyncState()

    def _handle_shutdown_signal(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name
        LOGGER.info("Received %s, shutting down cleanly...", sig_name)
        stop_event.set()
        wake_event.set()

    signal.signal(signal.SIGINT, _handle_shutdown_signal)
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)

    mqtt_core = MqttCore(
        config=config,
        state=state,
        lock=lock,
        wake_event=wake_event,
        on_subscribe=subscribe_spring_flow,
    )
    modbus_core = ModbusCore(config=config)
    set_context(
        RuntimeContext(
            mqtt=mqtt_core,
            modbus=modbus_core,
            state=state,
            lock=lock,
            wake_event=wake_event,
        )
    )
    mqtt_core.start()

    try:
        while not stop_event.is_set():
            wake_event.clear()
            run_control_step(modbus_core, mqtt_core, state, lock, sync)
            if stop_event.is_set():
                break
            # Sleep up to `poll_interval_s`, waking immediately on MQTT updates or shutdown.
            wake_event.wait(timeout=config.poll_interval_s)
    finally:
        modbus_core.close()
        mqtt_core.stop()
        reset_context()
        LOGGER.info("Bodmen source controller stopped.")


if __name__ == "__main__":
    main()
