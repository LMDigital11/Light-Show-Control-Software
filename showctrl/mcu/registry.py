"""Device registry: logical names → physical MCU + channel mapping."""
from __future__ import annotations
import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field

from .protocol import (
    BoardType,
    BoardCapability,
    BOARD_CAPABILITIES,
    Command,
    Frame,
    Response,
    ResponseCode,
    Transport,
    relay_set_payload,
    servo_set_payload,
    dmx_set_payload,
    led_set_payload,
    parse_info_payload,
)
from .usb_transport import USBDetector, USBDevice, USBTransport
from .espnow_transport import ESPNowPeer, ESPNowUARTBridgeTransport

logger = logging.getLogger(__name__)


class DeviceKind(str, Enum):
    RELAY = "relay"
    SERVO = "servo"
    DMX = "dmx"
    LED = "led"
    GPIO = "gpio"
    ADC = "adc"


class DeviceConfig(BaseModel):
    """Configuration for a single logical device."""
    name: str
    kind: DeviceKind
    transport: str  # "usb", "espnow-uart", "espnow"
    address: str  # port path or MAC address
    channel: int  # index on the MCU (0-based)
    board_type: Optional[int] = None  # for validation
    # Kind-specific config
    fade_ms: int = 0  # relay
    min_us: int = 500  # servo
    max_us: int = 2500
    universe: int = 0  # dmx
    start_channel: int = 1
    count: int = 1  # led, dmx


class TransportConfig(BaseModel):
    """Configuration for a transport."""
    type: str  # "usb", "espnow-uart", "espnow"
    port: Optional[str] = None  # for usb/espnow-uart
    baudrate: int = 115200
    interface: str = "wlan0"  # for espnow
    channel: int = 1


class RegistryConfig(BaseModel):
    """Full registry configuration."""
    transports: dict[str, TransportConfig] = Field(default_factory=dict)
    devices: list[DeviceConfig] = Field(default_factory=list)


@dataclass(slots=True)
class LogicalDevice:
    """Runtime logical device."""
    config: DeviceConfig
    transport: Transport
    peer_mac: Optional[bytes] = None  # for ESP-NOW
    last_state: Any = None


class DeviceRegistry:
    """Manages MCU transports and logical device mapping."""

    def __init__(self, config_path: Path, usb_allowlist: list[str], usb_baudrate: int):
        self._config_path = config_path
        self._usb_detector = USBDetector(usb_allowlist, usb_baudrate)
        self._transports: dict[str, Transport] = {}
        self._devices: dict[str, LogicalDevice] = {}
        self._usb_scan_task: Optional[asyncio.Task] = None
        self._espnow_bridge: Optional[ESPNowUARTBridgeTransport] = None
        self._running = False

    async def start(self) -> None:
        """Start registry: load config, connect transports, start USB scanner."""
        await self._load_config()
        await self._connect_transports()
        self._running = True
        self._usb_scan_task = asyncio.create_task(self._usb_scan_loop())
        logger.info("Device registry started")

    async def stop(self) -> None:
        """Stop registry."""
        self._running = False
        if self._usb_scan_task:
            self._usb_scan_task.cancel()
            try:
                await self._usb_scan_task
            except asyncio.CancelledError:
                pass
        for transport in self._transports.values():
            await transport.disconnect()
        self._transports.clear()
        self._devices.clear()
        logger.info("Device registry stopped")

    async def _load_config(self) -> None:
        """Load registry config from YAML."""
        if not self._config_path.exists():
            logger.warning(f"Config not found: {self._config_path}, creating empty")
            self._config = RegistryConfig()
            await self._save_config()
            return
        with open(self._config_path) as f:
            data = yaml.safe_load(f) or {}
        self._config = RegistryConfig(**data)
        logger.info(f"Loaded registry: {len(self._config.transports)} transports, {len(self._config.devices)} devices")

    async def _save_config(self) -> None:
        """Save registry config to YAML."""
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._config_path, "w") as f:
            yaml.safe_dump(self._config.model_dump(), f)

    async def _connect_transports(self) -> None:
        """Connect all configured transports."""
        for name, tcfg in self._config.transports.items():
            if tcfg.type == "usb":
                if not tcfg.port:
                    logger.warning(f"USB transport {name} missing port")
                    continue
                transport = USBTransport(tcfg.port, tcfg.baudrate)
                await transport.connect()
                self._transports[name] = transport
            elif tcfg.type == "espnow-uart":
                if not tcfg.port:
                    logger.warning(f"ESP-NOW UART transport {name} missing port")
                    continue
                transport = ESPNowUARTBridgeTransport(tcfg.port, tcfg.baudrate)
                await transport.connect()
                self._transports[name] = transport
                self._espnow_bridge = transport
            elif tcfg.type == "espnow":
                # Raw ESP-NOW (not implemented fully)
                logger.warning("Raw ESP-NOW transport not fully implemented")
            else:
                logger.warning(f"Unknown transport type: {tcfg.type}")

        # Now connect logical devices to transports
        for dev_cfg in self._config.devices:
            transport = self._transports.get(dev_cfg.transport)
            if not transport:
                logger.warning(f"Device {dev_cfg.name}: transport {dev_cfg.transport} not found")
                continue

            peer_mac = None
            if dev_cfg.transport.startswith("espnow"):
                # Parse MAC from address
                try:
                    peer_mac = bytes.fromhex(dev_cfg.address.replace(":", ""))
                except ValueError:
                    logger.warning(f"Device {dev_cfg.name}: invalid MAC address {dev_cfg.address}")
                    continue

            # Validate board capabilities
            if dev_cfg.board_type and transport.is_connected:
                # Could query board type here
                pass

            self._devices[dev_cfg.name] = LogicalDevice(
                config=dev_cfg,
                transport=transport,
                peer_mac=peer_mac,
            )
            logger.info(f"Registered device: {dev_cfg.name} ({dev_cfg.kind}) on {dev_cfg.transport}:{dev_cfg.channel}")

    async def _usb_scan_loop(self) -> None:
        """Periodically scan for new/removed USB devices."""
        while self._running:
            try:
                await asyncio.sleep(2.0)
                devices = self._usb_detector.scan()
                new = self._usb_detector.get_new_devices(devices)
                removed = self._usb_detector.get_removed_devices(devices)

                for dev in new:
                    logger.info(f"New USB device: {dev.port} ({dev.vid_pid_str})")
                    # Auto-create transport if configured
                    await self._handle_new_usb_device(dev)

                for dev in removed:
                    logger.info(f"Removed USB device: {dev.port}")
                    await self._handle_removed_usb_device(dev)

                self._usb_detector.update_known(devices)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"USB scan error: {e}")

    async def _handle_new_usb_device(self, device: USBDevice) -> None:
        """Handle newly detected USB device."""
        # Check if we have a transport config for this port
        for name, tcfg in self._config.transports.items():
            if tcfg.type == "usb" and tcfg.port == device.port:
                if name in self._transports:
                    return  # already connected
                transport = USBTransport(device.port, tcfg.baudrate, device)
                await transport.connect()
                self._transports[name] = transport
                # Rebind any devices using this transport
                await self._rebind_devices(name)
                break

    async def _handle_removed_usb_device(self, device: USBDevice) -> None:
        """Handle removed USB device."""
        for name, transport in list(self._transports.items()):
            if isinstance(transport, USBTransport) and transport.address == device.port:
                await transport.disconnect()
                del self._transports[name]
                # Mark devices as offline
                for dev in self._devices.values():
                    if dev.transport is transport:
                        dev.transport = None  # type: ignore
                break

    async def _rebind_devices(self, transport_name: str) -> None:
        """Rebind logical devices to a newly connected transport."""
        transport = self._transports.get(transport_name)
        if not transport:
            return
        for dev in self._devices.values():
            if dev.config.transport == transport_name and dev.transport is None:
                dev.transport = transport
                logger.info(f"Rebound device {dev.config.name} to {transport_name}")

    # --- Public API ---

    def get_device(self, name: str) -> Optional[LogicalDevice]:
        return self._devices.get(name)

    def list_devices(self) -> list[LogicalDevice]:
        return list(self._devices.values())

    def list_transports(self) -> dict[str, Transport]:
        return dict(self._transports)

    async def add_device(self, config: DeviceConfig) -> None:
        """Add a new logical device."""
        transport = self._transports.get(config.transport)
        if not transport:
            raise ValueError(f"Transport {config.transport} not found")

        peer_mac = None
        if config.transport.startswith("espnow"):
            peer_mac = bytes.fromhex(config.address.replace(":", ""))

        self._devices[config.name] = LogicalDevice(
            config=config,
            transport=transport,
            peer_mac=peer_mac,
        )
        self._config.devices.append(config)
        await self._save_config()

    async def remove_device(self, name: str) -> None:
        """Remove a logical device."""
        if name in self._devices:
            del self._devices[name]
        self._config.devices = [d for d in self._config.devices if d.name != name]
        await self._save_config()

    async def add_transport(self, name: str, config: TransportConfig) -> None:
        """Add a new transport."""
        if name in self._transports:
            raise ValueError(f"Transport {name} already exists")
        self._config.transports[name] = config
        await self._save_config()
        # Connect it
        if config.type == "usb":
            transport = USBTransport(config.port, config.baudrate)
            await transport.connect()
            self._transports[name] = transport
        elif config.type == "espnow-uart":
            transport = ESPNowUARTBridgeTransport(config.port, config.baudrate)
            await transport.connect()
            self._transports[name] = transport
            self._espnow_bridge = transport

    # --- Device Control ---

    async def set_relay(self, name: str, state: bool, fade_ms: int = 0) -> bool:
        dev = self._devices.get(name)
        if not dev or dev.config.kind != DeviceKind.RELAY:
            return False
        frame = Frame(cmd=Command.RELAY_SET, payload=relay_set_payload(dev.config.channel, state, fade_ms))
        resp = await self._send_request(dev, frame)
        if resp and Response.from_frame(resp).code == ResponseCode.OK:
            dev.last_state = state
            return True
        return False

    async def set_servo(self, name: str, position_us: int, speed_us_per_s: int = 0) -> bool:
        dev = self._devices.get(name)
        if not dev or dev.config.kind != DeviceKind.SERVO:
            return False
        frame = Frame(cmd=Command.SERVO_SET, payload=servo_set_payload(dev.config.channel, position_us, speed_us_per_s))
        resp = await self._send_request(dev, frame)
        return resp is not None and Response.from_frame(resp).code == ResponseCode.OK

    async def set_dmx(self, name: str, data: bytes) -> bool:
        dev = self._devices.get(name)
        if not dev or dev.config.kind != DeviceKind.DMX:
            return False
        frame = Frame(cmd=Command.DMX_SET, payload=dmx_set_payload(dev.config.universe, dev.config.start_channel, data))
        resp = await self._send_request(dev, frame)
        return resp is not None and Response.from_frame(resp).code == ResponseCode.OK

    async def set_led(self, name: str, r: int, g: int, b: int, w: int = 0) -> bool:
        dev = self._devices.get(name)
        if not dev or dev.config.kind != DeviceKind.LED:
            return False
        frame = Frame(cmd=Command.LED_SET, payload=led_set_payload(dev.config.channel, r, g, b, w))
        resp = await self._send_request(dev, frame)
        return resp is not None and Response.from_frame(resp).code == ResponseCode.OK

    async def fill_led(self, name: str, start: int, count: int, r: int, g: int, b: int, w: int = 0) -> bool:
        dev = self._devices.get(name)
        if not dev or dev.config.kind != DeviceKind.LED:
            return False
        from .protocol import led_fill_payload
        frame = Frame(cmd=Command.LED_FILL, payload=led_fill_payload(start, count, r, g, b, w))
        resp = await self._send_request(dev, frame)
        return resp is not None and Response.from_frame(resp).code == ResponseCode.OK

    async def _send_request(self, dev: LogicalDevice, frame: Frame) -> Optional[Frame]:
        """Send frame to device's transport."""
        if not dev.transport or not dev.transport.is_connected:
            logger.warning(f"Device {dev.config.name}: transport not connected")
            return None
        if dev.peer_mac and hasattr(dev.transport, "request"):
            # ESP-NOW bridge transport
            return await dev.transport.request(frame, dest_mac=dev.peer_mac)
        return await dev.transport.request(frame)

    async def identify_all(self) -> dict[str, dict]:
        """Query info from all connected MCUs."""
        results = {}
        for name, transport in self._transports.items():
            if not transport.is_connected:
                continue
            frame = Frame(cmd=Command.GET_INFO)
            resp = await transport.request(frame, timeout=2.0)
            if resp:
                r = Response.from_frame(resp)
                if r.code == ResponseCode.OK:
                    results[name] = parse_info_payload(r.payload)
        return results