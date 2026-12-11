"""Internal paho-mqtt v2 client implementing the Bodmen SCADA contract.

Handles all MQTT protocol plumbing so student modules stay flat and simple:
- Last Will & Testament (`offline`) and clean shutdown (`offline`).
- Strict connect / reconnect order (Rule 2): subscribe all -> publish all state -> publish `online`.
- Automatic topic prefixing (`{prefix}/...`) and retained publish deduplication.
- All 4 SCADA setpoints (`mode`, `leak_threshold_pct`, `turbidity_limit_ntu`, `auto_shutoff_enable`)
  with immediate echo on valid writes (Rule 3) and unchanged re-publish on invalid writes (Rule 4).
- Remote spring valve state subscription (`spring/bodmen/valve/state`) and alarm/relay publishing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import math
import threading

import paho.mqtt.client as mqtt

from source_controller.internal.config import Config

LOGGER = logging.getLogger(__name__)

VALID_MODES = ("auto", "force_open", "force_close")

# Default controller setpoints from the contract (reset on controller restart).
DEFAULT_MODE = "auto"
DEFAULT_LEAK_THRESHOLD_PCT = 30.0
DEFAULT_TURBIDITY_LIMIT_NTU = 1.5
DEFAULT_AUTO_SHUTOFF_ENABLE = True


def format_float(value: float) -> str:
    """Format a float as plain decimal text with '.' and never scientific notation."""
    if value == 0:
        return "0"
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def format_bool(value: bool) -> str:
    """Format a boolean as lowercase `'true'` or `'false'`."""
    return "true" if value else "false"


def format_valve(is_open: bool) -> str:
    """Format a valve state as `'open'` or `'closed'`."""
    return "open" if is_open else "closed"


def parse_float(payload: str) -> float | None:
    """Parse a finite float from an MQTT payload, or return None if invalid."""
    text = payload.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value


def parse_bool(payload: str) -> bool | None:
    """Parse exact `'true'` or `'false'` from an MQTT payload, or return None."""
    text = payload.strip()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def parse_valve(payload: str) -> bool | None:
    """Parse exact `'open'` or `'closed'` into a bool, or return None."""
    text = payload.strip()
    if text == "open":
        return True
    if text == "closed":
        return False
    return None


def parse_mode(payload: str) -> str | None:
    """Parse a valid spring mode keyword, or return None."""
    text = payload.strip()
    return text if text in VALID_MODES else None


def _encode_payload(payload: str | float | int | bool) -> str:
    """Convert a Python value into the contract's plain-text MQTT payload format."""
    if isinstance(payload, bool):
        return format_bool(payload)
    if isinstance(payload, (int, float)):
        return format_float(float(payload))
    return str(payload)


@dataclass
class ControllerState:
    """Shared in-memory state for Bodmen, guarded by a single `threading.Lock`."""

    # Operator setpoints (published by controller, writable by SCADA via .../set)
    mode: str = DEFAULT_MODE
    leak_threshold_pct: float = DEFAULT_LEAK_THRESHOLD_PCT
    turbidity_limit_ntu: float = DEFAULT_TURBIDITY_LIMIT_NTU
    auto_shutoff_enable: bool = DEFAULT_AUTO_SHUTOFF_ENABLE

    # Controller alarms
    leak_alarm: bool = False
    turbidity_lockout: bool = False

    # Remote device values received from the simulation over MQTT
    flow_lpm: float | None = None
    spring_valve_open: bool | None = None

    # Local Modbus values relayed to SCADA over MQTT (None = unavailable)
    inflow_lpm: float | None = None
    turbidity_ntu: float | None = None
    inlet_valve_open: bool | None = None


class MqttCore:
    """Paho-MQTT v2 client managing broker sessions, prefixing, and SCADA topics."""

    def __init__(
        self,
        config: Config,
        state: ControllerState,
        lock: threading.Lock,
        wake_event: threading.Event,
        on_subscribe: Callable[[], None] | None = None,
    ) -> None:
        self._config = config
        self._prefix = config.mqtt_topic_prefix
        self._state = state
        self._lock = lock
        self._wake_event = wake_event
        self._on_subscribe = on_subscribe

        self._handlers: dict[str, Callable[[str], None]] = {}
        self._last_retained: dict[str, str] = {}
        self._warned_todo: set[str] = set()
        self._connected = False
        self._connect_count = 0

        # Empty client_id lets the broker assign a unique ID and avoids collisions.
        self._client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            reconnect_on_failure=True,
        )
        if config.mqtt_username is not None:
            self._client.username_pw_set(config.mqtt_username, config.mqtt_password)

        self._client.reconnect_delay_set(min_delay=1, max_delay=30)

        # Rule 1: Register Last Will before connecting so the broker publishes `offline` on crash.
        self._client.will_set(
            self._full_topic("controller/status"),
            payload="offline",
            qos=1,
            retain=True,
        )

        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    @property
    def is_connected(self) -> bool:
        """Return whether the MQTT client currently has an active broker session."""
        with self._lock:
            return self._connected

    @property
    def connect_count(self) -> int:
        """Return the number of successful MQTT connections established so far."""
        with self._lock:
            return self._connect_count

    def _full_topic(self, topic: str) -> str:
        """Prepend the configured topic prefix to a relative MQTT topic."""
        return f"{self._prefix}/{topic.lstrip('/')}"

    def start(self) -> None:
        """Connect to the broker asynchronously and start the background network loop."""
        LOGGER.info(
            "Connecting to MQTT broker %s:%d (topic prefix: %s)",
            self._config.mqtt_host,
            self._config.mqtt_port,
            self._prefix,
        )
        self._client.connect_async(
            self._config.mqtt_host,
            self._config.mqtt_port,
            keepalive=60,
        )
        self._client.loop_start()

    def stop(self) -> None:
        """Publish `offline` cleanly and stop the MQTT network thread."""
        if self._client.is_connected():
            LOGGER.info("Publishing offline status")
            info = self.publish_status("offline")
            if info is not None:
                try:
                    info.wait_for_publish(timeout=2.0)
                except (ValueError, RuntimeError) as exc:
                    LOGGER.warning("Timed out or failed waiting for offline status ack: %s", exc)
            self._client.disconnect()

        self._client.loop_stop()
        with self._lock:
            self._connected = False

    def subscribe(self, topic: str, handler: Callable[[str], None]) -> None:
        """Subscribe to `{prefix}/{topic}` (QoS 1) and route messages to `handler`."""
        full_topic = self._full_topic(topic)
        self._handlers[full_topic] = handler
        self._client.subscribe(full_topic, qos=1)

    def publish(
        self,
        topic: str,
        payload: str | float | int | bool,
        *,
        retain: bool = True,
        force: bool = False,
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish to `{prefix}/{topic}` (QoS 1), deduplicating unchanged retained values."""
        full_topic = self._full_topic(topic)
        text = _encode_payload(payload)

        if retain:
            with self._lock:
                if not force and self._last_retained.get(full_topic) == text:
                    return None
                self._last_retained[full_topic] = text

        return self._client.publish(full_topic, payload=text, qos=1, retain=retain)

    # ------------------------------------------------------------------
    # Connection Lifecycle
    # ------------------------------------------------------------------

    def _warn_not_implemented(self, fallback_key: str, exc: NotImplementedError) -> None:
        """Log a single warning per unimplemented student MQTT function."""
        detail = str(exc).strip() or fallback_key
        if detail not in self._warned_todo:
            self._warned_todo.add(detail)
            LOGGER.warning("Skipping unimplemented endpoint (%s)", detail)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: object,
        connect_flags: mqtt.ConnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None,
    ) -> None:
        """Handle broker CONNACK: subscribe, publish initial states, then publish online."""
        if reason_code.is_failure:
            LOGGER.error("MQTT connection refused: %s", reason_code)
            return

        LOGGER.info("Connected to MQTT broker (%s)", reason_code)

        # Rule 2 Step 1: Subscribe to student and internal inbound topics first.
        if self._on_subscribe is not None:
            try:
                self._on_subscribe()
            except NotImplementedError as exc:
                self._warn_not_implemented("on_subscribe", exc)

        self.subscribe("spring/bodmen/valve/state", self._handle_spring_valve_state_message)
        self.subscribe("controller/spring/bodmen/mode/set", self._handle_mode_set_message)
        self.subscribe(
            "controller/spring/bodmen/leak_threshold_pct/set",
            self._handle_leak_threshold_set_message,
        )
        self.subscribe(
            "controller/spring/bodmen/turbidity_limit_ntu/set",
            self._handle_turbidity_limit_set_message,
        )
        self.subscribe(
            "controller/spring/bodmen/auto_shutoff_enable/set",
            self._handle_auto_shutoff_set_message,
        )

        # Snapshot current state under lock, then release lock before publishing.
        with self._lock:
            self._connected = True
            self._connect_count += 1
            mode = self._state.mode
            leak_threshold_pct = self._state.leak_threshold_pct
            turbidity_limit_ntu = self._state.turbidity_limit_ntu
            auto_shutoff_enable = self._state.auto_shutoff_enable
            leak_alarm = self._state.leak_alarm
            turbidity_lockout = self._state.turbidity_lockout
            inflow_lpm = self._state.inflow_lpm
            turbidity_ntu = self._state.turbidity_ntu
            inlet_valve_open = self._state.inlet_valve_open

        # Rule 2 Step 2: Publish every state topic (relays included; "" if unavailable).
        self.publish_mode_state(mode, force=True)
        self.publish_leak_threshold_state(leak_threshold_pct, force=True)
        self.publish_turbidity_limit_state(turbidity_limit_ntu, force=True)
        self.publish_auto_shutoff_state(auto_shutoff_enable, force=True)
        self.publish_leak_alarm(leak_alarm, force=True)
        self.publish_turbidity_lockout(turbidity_lockout, force=True)
        self.publish_inflow_lpm(inflow_lpm, force=True)
        self.publish_turbidity_ntu(turbidity_ntu, force=True)
        self.publish_inlet_valve(inlet_valve_open, force=True)

        # Rule 2 Step 3: Publish `online` ONLY after subscriptions and all state topics.
        self.publish_status("online")

        # Wake the control loop so it can re-sync valves after a reconnect.
        self._wake_event.set()

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: object,
        disconnect_flags: mqtt.DisconnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None,
    ) -> None:
        """Mark the client disconnected when the broker connection drops."""
        with self._lock:
            self._connected = False

        if reason_code.is_failure:
            LOGGER.warning("Unexpected MQTT disconnect: %s", reason_code)
        else:
            LOGGER.info("Disconnected from MQTT broker (%s)", reason_code)

    # ------------------------------------------------------------------
    # Incoming Message Dispatch & Internal Handlers
    # ------------------------------------------------------------------

    def _on_message(
        self,
        client: mqtt.Client,
        userdata: object,
        message: mqtt.MQTTMessage,
    ) -> None:
        """Route an incoming MQTT message to the handler registered for its topic."""
        handler = self._handlers.get(message.topic)
        if handler is None:
            LOGGER.debug("Ignoring message on unhandled topic %s", message.topic)
            return

        payload = message.payload.decode("utf-8", errors="replace")
        try:
            handler(payload)
        except NotImplementedError as exc:
            self._warn_not_implemented(f"handler:{message.topic}", exc)

    def _apply_setpoint(
        self,
        attr_name: str,
        value: object,
        publish: Callable[..., mqtt.MQTTMessageInfo | None],
        raw_payload: str,
    ) -> None:
        """Apply a valid setpoint (Rule 3) or reject and re-publish old state (Rule 4)."""
        if value is None:
            with self._lock:
                current = getattr(self._state, attr_name)
            LOGGER.warning(
                "Rejecting invalid %s payload %r; keeping %s",
                attr_name,
                raw_payload,
                current,
            )
            publish(current, force=True)
            return

        with self._lock:
            setattr(self._state, attr_name, value)
        LOGGER.info("Set %s = %s", attr_name, value)
        publish(value, force=True)
        self._wake_event.set()

    def _handle_spring_valve_state_message(self, payload: str) -> None:
        """Update remote spring valve state (`open`/`closed`), or clear if empty."""
        is_open = parse_valve(payload)
        if payload.strip() == "":
            is_open = None
        elif is_open is None:
            LOGGER.warning("Ignoring invalid spring valve state payload: %r", payload)
            return

        with self._lock:
            self._state.spring_valve_open = is_open
        self._wake_event.set()

    def _handle_mode_set_message(self, payload: str) -> None:
        """Validate and apply a mode setpoint command (Rules 3 & 4)."""
        mode = parse_mode(payload)
        self._apply_setpoint("mode", mode, self.publish_mode_state, payload)

    def _handle_leak_threshold_set_message(self, payload: str) -> None:
        """Validate and apply a leak threshold command in [0, 100] (Rules 3 & 4)."""
        threshold = parse_float(payload)
        if threshold is not None and not (0.0 <= threshold <= 100.0):
            threshold = None
        self._apply_setpoint(
            "leak_threshold_pct", threshold, self.publish_leak_threshold_state, payload
        )

    def _handle_turbidity_limit_set_message(self, payload: str) -> None:
        """Validate and apply a turbidity limit command >= 0 (Rules 3 & 4)."""
        limit = parse_float(payload)
        if limit is not None and limit < 0.0:
            limit = None
        self._apply_setpoint(
            "turbidity_limit_ntu", limit, self.publish_turbidity_limit_state, payload
        )

    def _handle_auto_shutoff_set_message(self, payload: str) -> None:
        """Validate and apply an auto-shutoff enable command (Rules 3 & 4)."""
        enabled = parse_bool(payload)
        self._apply_setpoint(
            "auto_shutoff_enable", enabled, self.publish_auto_shutoff_state, payload
        )

    # ------------------------------------------------------------------
    # Internal SCADA State Publishers
    # ------------------------------------------------------------------

    def publish_status(self, status: str) -> mqtt.MQTTMessageInfo | None:
        """Publish controller online/offline status (QoS 1, retained)."""
        return self.publish("controller/status", status, retain=True, force=True)

    def publish_mode_state(
        self, mode: str, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish current operating mode state (QoS 1, retained)."""
        return self.publish("controller/spring/bodmen/mode/state", mode, retain=True, force=force)

    def publish_leak_threshold_state(
        self, threshold_pct: float, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish current leak threshold percentage state (QoS 1, retained)."""
        return self.publish(
            "controller/spring/bodmen/leak_threshold_pct/state",
            threshold_pct,
            retain=True,
            force=force,
        )

    def publish_turbidity_limit_state(
        self, limit_ntu: float, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish current turbidity limit (NTU) state (QoS 1, retained)."""
        return self.publish(
            "controller/spring/bodmen/turbidity_limit_ntu/state",
            limit_ntu,
            retain=True,
            force=force,
        )

    def publish_auto_shutoff_state(
        self, enabled: bool, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish current auto-shutoff enable state (QoS 1, retained)."""
        return self.publish(
            "controller/spring/bodmen/auto_shutoff_enable/state",
            enabled,
            retain=True,
            force=force,
        )

    def publish_leak_alarm(
        self, active: bool, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish current leak alarm state (QoS 1, retained)."""
        return self.publish(
            "controller/spring/bodmen/leak_alarm/state",
            active,
            retain=True,
            force=force,
        )

    def publish_turbidity_lockout(
        self, active: bool, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish current turbidity lockout state (QoS 1, retained)."""
        return self.publish(
            "controller/spring/bodmen/turbidity_lockout/state",
            active,
            retain=True,
            force=force,
        )

    def publish_inflow_lpm(
        self, value: float | None, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish relayed reservoir inflow (L/min), or `""` when Modbus is unavailable."""
        payload: str | float = "" if value is None else value
        return self.publish(
            "controller/spring/bodmen/inflow_lpm/state",
            payload,
            retain=True,
            force=force,
        )

    def publish_turbidity_ntu(
        self, value: float | None, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish relayed turbidity (NTU), or `""` when Modbus is unavailable."""
        payload: str | float = "" if value is None else value
        return self.publish(
            "controller/spring/bodmen/turbidity_ntu/state",
            payload,
            retain=True,
            force=force,
        )

    def publish_inlet_valve(
        self, is_open: bool | None, *, force: bool = False
    ) -> mqtt.MQTTMessageInfo | None:
        """Publish relayed inlet valve state, or `""` when Modbus is unavailable."""
        payload = "" if is_open is None else format_valve(is_open)
        return self.publish(
            "controller/spring/bodmen/inlet_valve/state",
            payload,
            retain=True,
            force=force,
        )
