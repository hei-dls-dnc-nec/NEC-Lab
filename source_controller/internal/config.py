"""Configuration loader for the Bodmen source controller.

Reads settings in order of increasing priority:
1. Built-in defaults
2. `.env` file in the working directory (if present)
3. Process environment variables
4. Command-line flags (`--mqtt-host`, `--mqtt-port`, etc.)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
import os

from dotenv import load_dotenv

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True)
class Config:
    """Runtime settings for connecting to the MQTT broker and Modbus server."""

    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_topic_prefix: str = "zeneggen/simulation"

    modbus_host: str = "localhost"
    modbus_port: int = 1502

    poll_interval_s: float = 0.5
    log_level: str = "INFO"


def _normalize_optional_text(value: str | None) -> str | None:
    """Convert empty or whitespace-only optional strings to None."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _validate_port(port: int, name: str) -> int:
    """Ensure a TCP port number is within the valid 1-65535 range."""
    if not (1 <= port <= 65535):
        raise ValueError(f"{name} must be between 1 and 65535, got {port}")
    return port


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser using current environment variables as defaults."""
    parser = argparse.ArgumentParser(
        prog="source-controller",
        description="External MQTT + Modbus TCP controller for the Bodmen water source.",
    )
    parser.add_argument(
        "--mqtt-host",
        default=os.environ.get("MQTT_HOST", "localhost"),
        help="MQTT broker hostname or IP (env: MQTT_HOST)",
    )
    parser.add_argument(
        "--mqtt-port",
        type=int,
        default=int(os.environ.get("MQTT_PORT", "1883")),
        help="MQTT broker port (env: MQTT_PORT)",
    )
    parser.add_argument(
        "--mqtt-username",
        default=os.environ.get("MQTT_USERNAME", ""),
        help="MQTT username, empty for anonymous (env: MQTT_USERNAME)",
    )
    parser.add_argument(
        "--mqtt-password",
        default=os.environ.get("MQTT_PASSWORD", ""),
        help="MQTT password (env: MQTT_PASSWORD)",
    )
    parser.add_argument(
        "--mqtt-topic-prefix",
        default=None,
        help=(
            "MQTT topic prefix without trailing slash "
            "(env: MQTT_TOPIC_PREFIX; defaults to MQTT_USERNAME or zeneggen/simulation)"
        ),
    )
    parser.add_argument(
        "--modbus-host",
        default=os.environ.get("MODBUS_HOST", "localhost"),
        help="Simulation Modbus TCP host (env: MODBUS_HOST)",
    )
    parser.add_argument(
        "--modbus-port",
        type=int,
        default=int(os.environ.get("MODBUS_PORT", "1502")),
        help="Simulation Modbus TCP port (env: MODBUS_PORT)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("POLL_INTERVAL_S", "0.5")),
        help="Control loop poll interval in seconds (env: POLL_INTERVAL_S)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        help="Logging level: DEBUG, INFO, WARNING, ERROR, CRITICAL (env: LOG_LEVEL)",
    )
    return parser


def load_config(argv: list[str] | None = None) -> Config:
    """Load configuration from `.env`, environment variables, and CLI arguments."""
    # override=False keeps real environment variables (e.g. Docker `--env-file`) higher priority than `.env`.
    load_dotenv(override=False)

    parser = _build_parser()
    args = parser.parse_args(argv)

    mqtt_host = args.mqtt_host.strip()
    if not mqtt_host:
        raise ValueError("mqtt_host must not be empty")

    mqtt_port = _validate_port(args.mqtt_port, "mqtt_port")

    mqtt_username = _normalize_optional_text(args.mqtt_username)
    mqtt_password = _normalize_optional_text(args.mqtt_password)
    if mqtt_username is None:
        mqtt_password = None

    if args.mqtt_topic_prefix is not None:
        raw_prefix = args.mqtt_topic_prefix
    else:
        env_prefix = _normalize_optional_text(os.environ.get("MQTT_TOPIC_PREFIX"))
        raw_prefix = (
            env_prefix
            if env_prefix is not None
            else (mqtt_username or Config.mqtt_topic_prefix)
        )

    mqtt_topic_prefix = raw_prefix.strip().rstrip("/")
    if not mqtt_topic_prefix:
        raise ValueError("mqtt_topic_prefix must not be empty")

    modbus_host = args.modbus_host.strip()
    if not modbus_host:
        raise ValueError("modbus_host must not be empty")

    modbus_port = _validate_port(args.modbus_port, "modbus_port")

    poll_interval_s = args.poll_interval
    if not math.isfinite(poll_interval_s) or poll_interval_s <= 0.0:
        raise ValueError(f"poll_interval_s must be a positive finite number, got {poll_interval_s}")

    log_level = args.log_level.strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ValueError(f"log_level must be one of {VALID_LOG_LEVELS}, got {log_level!r}")

    return Config(
        mqtt_host=mqtt_host,
        mqtt_port=mqtt_port,
        mqtt_username=mqtt_username,
        mqtt_password=mqtt_password,
        mqtt_topic_prefix=mqtt_topic_prefix,
        modbus_host=modbus_host,
        modbus_port=modbus_port,
        poll_interval_s=poll_interval_s,
        log_level=log_level,
    )
