"""ESP-NOW transport for wireless MCUs.

This implementation uses a Linux raw socket approach for ESP-NOW on the Pi.
Alternative: Use an ESP32 as a UART bridge (simpler, more reliable).
"""
from __future__ import annotations
import asyncio
import logging
import struct
from dataclasses import dataclass, field
from typing import Optional

from .protocol import Frame, Transport

logger = logging.getLogger(__name__)

# ESP-NOW constants
ESP_NOW_MAX_PAYLOAD = 250
ETH_P_ALL = 0x0003


@dataclass(slots=True)
class ESPNowPeer:
    """Remote ESP-NOW peer (MCU)."""
    mac: bytes  # 6 bytes
    name: str = ""
    board_type: Optional[int] = None
    last_seen: float = 0.0
    rssi: int = 0

    @property
    def mac_str(self) -> str:
        return ":".join(f"{b:02x}" for b in self.mac)

    @property
    def address(self) -> str:
        return self.mac_str


class ESPNowTransport(Transport):
    """ESP-NOW transport using Linux raw sockets.

    Requires: sudo apt install libnl-3-dev libnl-genl-3-dev
    And: pip install espnow-python (may need custom build)

    Note: This is a simplified implementation. For production, consider:
    1. Using an ESP32 as UART bridge (connects to Pi via USB, runs ESP-NOW)
    2. Using the espnow-python library with proper nl80211 bindings
    """

    def __init__(
        self,
        interface: str = "wlan0",
        channel: int = 1,
        broadcast_mac: bytes = b"\xff\xff\xff\xff\xff\xff",
        bridge_mac: bytes = b"",
    ):
        self._interface = interface
        self._channel = channel
        self._broadcast_mac = broadcast_mac
        self._bridge_mac = bridge_mac
        self._socket: Optional[int] = None
        self._rx_task: Optional[asyncio.Task] = None
        self._rx_queue: asyncio.Queue[tuple[bytes, Frame]] = asyncio.Queue()
        self._peers: dict[bytes, ESPNowPeer] = {}
        self._connected = False
        self._loop = asyncio.get_event_loop()

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def address(self) -> str:
        return f"espnow://{self._interface}"

    async def connect(self) -> None:
        """Initialize ESP-NOW interface."""
        # This is a placeholder - real implementation needs:
        # 1. Set interface to monitor mode
        # 2. Create raw socket with nl80211
        # 3. Register for ESP-NOW frames (ether type 0x888e or vendor specific)
        # 4. Set channel
        logger.warning("ESP-NOW transport not fully implemented - use UART bridge instead")
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        if self._rx_task:
            self._rx_task.cancel()
        if self._socket is not None:
            # close socket
            pass

    async def send(self, frame: Frame, dest_mac: Optional[bytes] = None) -> None:
        """Send frame to peer (or broadcast)."""
        if not self._connected:
            raise RuntimeError("Not connected")
        data = frame.encode()
        if len(data) > ESP_NOW_MAX_PAYLOAD:
            raise ValueError(f"Frame too large for ESP-NOW: {len(data)} > {ESP_NOW_MAX_PAYLOAD}")
        target = dest_mac or self._broadcast_mac
        # Send via raw socket
        logger.debug(f"ESP-NOW send to {target.hex()}: {data.hex()}")

    async def receive(self) -> Optional[Frame]:
        try:
            _, frame = self._rx_queue.get_nowait()
            return frame
        except asyncio.QueueEmpty:
            return None

    async def request(self, frame: Frame, timeout: float = 1.0, dest_mac: Optional[bytes] = None) -> Optional[Frame]:
        await self.send(frame, dest_mac)
        try:
            _, resp = await asyncio.wait_for(self._rx_queue.get(), timeout=timeout)
            return resp
        except asyncio.TimeoutError:
            return None

    def add_peer(self, peer: ESPNowPeer) -> None:
        self._peers[peer.mac] = peer

    def get_peer(self, mac: bytes) -> Optional[ESPNowPeer]:
        return self._peers.get(mac)


class ESPNowUARTBridgeTransport(Transport):
    """ESP-NOW via UART bridge (ESP32 connected to Pi via USB).

    Architecture:
    Pi (USB) <--> ESP32 Bridge (UART) <--> ESP-NOW <--> Remote MCUs

    The bridge ESP32 runs firmware that:
    - Receives our protocol frames over UART
    - Forwards via ESP-NOW to target MAC
    - Receives ESP-NOW responses, sends back over UART

    Frame format over UART: [LEN][DEST_MAC(6)][FRAME_DATA][CRC8]
    """

    def __init__(self, port: str, baudrate: int = 115200):
        self._port = port
        self._baudrate = baudrate
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._rx_queue: asyncio.Queue[tuple[bytes, Frame]] = asyncio.Queue()
        self._connected = False
        self._peers: dict[bytes, ESPNowPeer] = {}

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def address(self) -> str:
        return f"espnow-uart://{self._port}"

    async def connect(self) -> None:
        import serial_asyncio
        import serial
        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self._port, baudrate=self._baudrate
        )
        self._connected = True
        asyncio.create_task(self._rx_loop())
        logger.info(f"ESP-NOW UART bridge connected on {self._port}")

    async def disconnect(self) -> None:
        self._connected = False
        if self._writer:
            self._writer.close()
            await self._writer.wait_closed()

    async def send(self, frame: Frame, dest_mac: Optional[bytes] = None) -> None:
        if not self._connected:
            raise RuntimeError("Not connected")
        data = frame.encode()
        if len(data) > 240:  # leave room for MAC + overhead
            raise ValueError("Frame too large")
        target = dest_mac or self._broadcast_mac
        # Encode: [LEN][DEST_MAC(6)][DATA][CRC8]
        pkt = bytearray()
        pkt.append(len(data) + 6)
        pkt.extend(target)
        pkt.extend(data)
        # CRC8 (simple XOR for now)
        crc = 0
        for b in pkt:
            crc ^= b
        pkt.append(crc)
        self._writer.write(pkt)
        await self._writer.drain()

    async def receive(self) -> Optional[Frame]:
        try:
            _, frame = self._rx_queue.get_nowait()
            return frame
        except asyncio.QueueEmpty:
            return None

    async def request(self, frame: Frame, timeout: float = 1.0, dest_mac: Optional[bytes] = None) -> Optional[Frame]:
        await self.send(frame, dest_mac)
        try:
            _, resp = await asyncio.wait_for(self._rx_queue.get(), timeout=timeout)
            return resp
        except asyncio.TimeoutError:
            return None

    async def _rx_loop(self) -> None:
        buffer = bytearray()
        while self._connected:
            try:
                chunk = await self._reader.read(256)
                if not chunk:
                    break
                buffer.extend(chunk)
                while len(buffer) >= 2:
                    length = buffer[0]
                    if len(buffer) < length + 1:
                        break
                    pkt = buffer[:length + 1]
                    buffer = buffer[length + 1:]
                    # Verify CRC8
                    crc = 0
                    for b in pkt[:-1]:
                        crc ^= b
                    if crc != pkt[-1]:
                        logger.warning("CRC mismatch on ESP-NOW bridge")
                        continue
                    src_mac = bytes(pkt[1:7])
                    frame_data = bytes(pkt[7:-1])
                    frame = Frame.decode(frame_data)
                    if frame:
                        await self._rx_queue.put((src_mac, frame))
                        # Update peer
                        if src_mac not in self._peers:
                            self._peers[src_mac] = ESPNowPeer(mac=src_mac)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"ESP-NOW bridge RX error: {e}")

    _broadcast_mac = b"\xff\xff\xff\xff\xff\xff"