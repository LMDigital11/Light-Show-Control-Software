"""USB Serial transport for MCUs."""
from __future__ import annotations
import asyncio
import glob
import logging
import re
from dataclasses import dataclass, field
from typing import Optional

import serial
import serial_asyncio
import serial.tools.list_ports

from .protocol import Frame, Transport

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class USBDevice:
    """Discovered USB MCU device."""
    port: str
    vid: int
    pid: int
    serial_number: str = ""
    manufacturer: str = ""
    product: str = ""
    board_type: Optional[int] = None  # populated after connection

    @property
    def vid_pid_str(self) -> str:
        return f"{self.vid:04x}:{self.pid:04x}"

    @property
    def unique_id(self) -> str:
        return f"{self.vid_pid_str}-{self.serial_number or self.port}"


class USBTransport(Transport):
    """Async USB CDC/ACM transport using pyserial-asyncio."""

    def __init__(
        self,
        port: str,
        baudrate: int = 115200,
        device: Optional[USBDevice] = None,
    ):
        self._port = port
        self._baudrate = baudrate
        self._device = device
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._buffer = bytearray()
        self._rx_task: Optional[asyncio.Task] = None
        self._rx_queue: asyncio.Queue[Frame] = asyncio.Queue()
        self._connected = False
        self._lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        return self._connected and self._writer is not None and not self._writer.is_closing()

    @property
    def address(self) -> str:
        return self._port

    @property
    def device(self) -> Optional[USBDevice]:
        return self._device

    async def connect(self) -> None:
        """Open serial port and start RX task."""
        async with self._lock:
            if self._connected:
                return
            try:
                self._reader, self._writer = await serial_asyncio.open_serial_connection(
                    url=self._port,
                    baudrate=self._baudrate,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    rtscts=False,
                    dsrdtr=False,
                )
                self._connected = True
                self._rx_task = asyncio.create_task(self._rx_loop())
                logger.info(f"Connected to MCU on {self._port} @ {self._baudrate}")
            except Exception as e:
                logger.error(f"Failed to connect to {self._port}: {e}")
                raise

    async def disconnect(self) -> None:
        """Close serial port."""
        async with self._lock:
            self._connected = False
            if self._rx_task:
                self._rx_task.cancel()
                try:
                    await self._rx_task
                except asyncio.CancelledError:
                    pass
            if self._writer:
                self._writer.close()
                await self._writer.wait_closed()
            self._reader = None
            self._writer = None
            logger.info(f"Disconnected from {self._port}")

    async def send(self, frame: Frame) -> None:
        """Send a frame."""
        if not self.is_connected:
            raise RuntimeError("Not connected")
        data = frame.encode()
        self._writer.write(data)
        await self._writer.drain()

    async def receive(self) -> Optional[Frame]:
        """Receive next frame (non-blocking if queue empty)."""
        try:
            return self._rx_queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    async def request(self, frame: Frame, timeout: float = 1.0) -> Optional[Frame]:
        """Send frame and wait for response."""
        await self.send(frame)
        try:
            return await asyncio.wait_for(self._rx_queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def _rx_loop(self) -> None:
        """Background task: read bytes, parse frames."""
        assert self._reader is not None
        while self._connected:
            try:
                chunk = await self._reader.read(256)
                if not chunk:
                    # EOF - device disconnected
                    logger.warning(f"EOF on {self._port}, disconnecting")
                    break
                self._buffer.extend(chunk)
                self._parse_buffer()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"RX error on {self._port}: {e}")
                break
        self._connected = False

    def _parse_buffer(self) -> None:
        """Extract complete frames from buffer."""
        while len(self._buffer) >= 4:  # minimum frame size
            # Find start byte
            start_idx = self._buffer.find(0xAA)
            if start_idx < 0:
                self._buffer.clear()
                return
            if start_idx > 0:
                self._buffer = self._buffer[start_idx:]

            if len(self._buffer) < 2:
                return  # need length byte

            length = self._buffer[1]
            total_len = length + 4  # start + len + cmd + payload + crc(2) + end

            if len(self._buffer) < total_len:
                return  # incomplete frame

            frame_data = bytes(self._buffer[:total_len])
            self._buffer = self._buffer[total_len:]

            frame = Frame.decode(frame_data)
            if frame:
                # Schedule the put as a task since we're in sync context
                asyncio.create_task(self._rx_queue.put(frame))
            else:
                logger.debug(f"Invalid frame on {self._port}: {frame_data.hex()}")


class USBDetector:
    """Detects and identifies MCU devices on USB."""

    def __init__(self, allowlist: list[str], baudrate: int = 115200):
        self._allowlist = {(int(v, 16), int(p, 16)) for v, p in (s.split(":") for s in allowlist)}
        self._baudrate = baudrate
        self._known_devices: dict[str, USBDevice] = {}

    def scan(self) -> list[USBDevice]:
        """Scan for connected devices matching allowlist."""
        devices = []
        for port_info in serial.tools.list_ports.comports():
            if port_info.vid is None or port_info.pid is None:
                continue
            if (port_info.vid, port_info.pid) not in self._allowlist:
                continue
            device = USBDevice(
                port=port_info.device,
                vid=port_info.vid,
                pid=port_info.pid,
                serial_number=port_info.serial_number or "",
                manufacturer=port_info.manufacturer or "",
                product=port_info.product or "",
            )
            devices.append(device)
        return devices

    async def create_transport(self, device: USBDevice) -> USBTransport:
        """Create and connect transport for device."""
        transport = USBTransport(device.port, self._baudrate, device)
        await transport.connect()
        # Query board info
        from .protocol import Command, Frame, parse_info_payload
        resp = await transport.request(Frame(cmd=Command.GET_INFO), timeout=2.0)
        if resp:
            from .protocol import Response
            r = Response.from_frame(resp)
            if r.code == Response.OK:
                info = parse_info_payload(r.payload)
                device.board_type = info.get("board_type")
                logger.info(f"Identified {device.port}: {info}")
        return transport

    def get_new_devices(self, current: list[USBDevice]) -> list[USBDevice]:
        """Return devices not seen before."""
        current_ids = {d.unique_id for d in current}
        known_ids = set(self._known_devices.keys())
        new_ids = current_ids - known_ids
        return [d for d in current if d.unique_id in new_ids]

    def get_removed_devices(self, current: list[USBDevice]) -> list[USBDevice]:
        """Return devices that were known but not in current scan."""
        current_ids = {d.unique_id for d in current}
        known_ids = set(self._known_devices.keys())
        removed_ids = known_ids - current_ids
        return [self._known_devices[i] for i in removed_ids]

    def update_known(self, devices: list[USBDevice]) -> None:
        """Update known device registry."""
        self._known_devices = {d.unique_id: d for d in devices}