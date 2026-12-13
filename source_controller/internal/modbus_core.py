"""Internal Modbus TCP client for the Bodmen source controller.

Handles TCP connection management, reconnects on transport errors, and maps
Modbus Exception 6 (server busy during simulation fail-safe startup) to
`ModbusBusyError` so the runtime can retry on the next poll cycle without
clearing relayed telemetry.
"""

from __future__ import annotations

import logging

from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

from source_controller.internal.config import Config

LOGGER = logging.getLogger(__name__)

INLET_VALVE_COIL = 0
MODBUS_DEVICE_ID = 1
MODBUS_EXCEPTION_BUSY = 6
DEFAULT_MODBUS_TIMEOUT_S = 1.0


class ModbusClientError(Exception):
    """Raised when Modbus communication fails or returns an unexpected error."""


class ModbusBusyError(Exception):
    """Raised when the Modbus server returns Exception 6 (server busy).

    During the simulation's fail-safe startup, coil writes return Exception 6
    until the simulation connects to MQTT. The TCP connection stays open and
    the write should be retried on the next poll cycle.
    """


class ModbusCore:
    """Synchronous `ModbusTcpClient` wrapper used by internal runtime and student helpers."""

    def __init__(
        self,
        config: Config,
        timeout_s: float = DEFAULT_MODBUS_TIMEOUT_S,
    ) -> None:
        self._config = config
        self._client = ModbusTcpClient(
            host=config.modbus_host,
            port=config.modbus_port,
            timeout=timeout_s,
            retries=0,
        )

    @property
    def is_connected(self) -> bool:
        """Return whether the underlying Modbus TCP socket is currently connected."""
        return bool(self._client.connected)

    def connect(self) -> bool:
        """Connect to the Modbus TCP server if not already connected."""
        if self._client.connected:
            return True

        connected = bool(self._client.connect())
        if connected:
            LOGGER.info(
                "Connected to Modbus server %s:%d",
                self._config.modbus_host,
                self._config.modbus_port,
            )
        else:
            LOGGER.warning(
                "Could not connect to Modbus server %s:%d",
                self._config.modbus_host,
                self._config.modbus_port,
            )
        return connected

    def close(self) -> None:
        """Close the Modbus TCP connection."""
        self._client.close()

    def read_inlet_valve(self) -> bool:
        """Read Bodmen's local inlet valve state (coil 0: True=open, False=closed)."""
        return self.read_coil(INLET_VALVE_COIL)

    def read_input_register(self, address: int) -> int:
        """Read a single 16-bit input register (FC 4), reconnecting on transport loss."""
        self._ensure_connected()
        try:
            response = self._client.read_input_registers(
                address,
                count=1,
                device_id=MODBUS_DEVICE_ID,
            )
        except (ModbusException, OSError) as exc:
            # Close dead socket so the next poll tick opens a fresh TCP connection.
            self.close()
            raise ModbusClientError(
                f"Modbus read_input_registers({address}) failed: {exc}"
            ) from exc

        self._check_response(response, f"read_input_registers({address})")
        registers = getattr(response, "registers", None)
        if not registers:
            raise ModbusClientError(
                f"Modbus read_input_registers({address}) returned empty registers"
            )
        return int(registers[0])

    def read_coil(self, address: int) -> bool:
        """Read a single coil (FC 1), reconnecting on transport loss."""
        self._ensure_connected()
        try:
            response = self._client.read_coils(
                address,
                count=1,
                device_id=MODBUS_DEVICE_ID,
            )
        except (ModbusException, OSError) as exc:
            self.close()
            raise ModbusClientError(f"Modbus read_coils({address}) failed: {exc}") from exc

        self._check_response(response, f"read_coils({address})")
        bits = getattr(response, "bits", None)
        if not bits:
            raise ModbusClientError(f"Modbus read_coils({address}) returned empty bits")
        return bool(bits[0])

    def write_coil(self, address: int, value: bool) -> None:
        """Write a single coil (FC 5), distinguishing Exception 6 from transport loss."""
        self._ensure_connected()
        try:
            response = self._client.write_coil(
                address,
                bool(value),
                device_id=MODBUS_DEVICE_ID,
            )
        except (ModbusException, OSError) as exc:
            self.close()
            raise ModbusClientError(
                f"Modbus write_coil({address}, {bool(value)}) failed: {exc}"
            ) from exc

        self._check_response(response, f"write_coil({address}, {bool(value)})")

    def _ensure_connected(self) -> None:
        """Ensure an active TCP session before issuing a Modbus request."""
        if not self._client.connected and not self.connect():
            raise ModbusClientError(
                f"Modbus server {self._config.modbus_host}:{self._config.modbus_port} unreachable"
            )

    def _check_response(self, response: object, action: str) -> None:
        """Validate a Modbus PDU response and map Exception 6 to `ModbusBusyError`."""
        if response is None:
            raise ModbusClientError(f"Modbus {action} returned no response")

        if response.isError():
            exception_code = getattr(response, "exception_code", None)
            if exception_code == MODBUS_EXCEPTION_BUSY:
                raise ModbusBusyError(f"Modbus server busy (exception 6) during {action}")
            raise ModbusClientError(f"Modbus {action} returned error: {response}")
