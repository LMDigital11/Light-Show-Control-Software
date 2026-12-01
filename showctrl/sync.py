"""FPP MultiSync listener and optional controller."""
from __future__ import annotations
import asyncio
import logging
import socket
import struct
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Callable, Optional

from showctrl.config import settings

logger = logging.getLogger(__name__)


def _create_reuse_socket(port: int, bind: str) -> socket.socket:
    """Create a UDP socket with SO_REUSEPORT enabled."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # Set options BEFORE bind
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # SO_REUSEPORT allows multiple processes to bind to same port (Linux 3.9+)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except (AttributeError, OSError):
        # SO_REUSEPORT not available on this platform
        pass
    sock.bind((bind, port))
    return sock


class MultiSyncCommand(IntEnum):
    """MultiSync packet commands (from FPP source)."""
    SYNC = 0      # Periodic sync packet
    PLAY = 1      # Start playback
    PAUSE = 2     # Pause playback
    STOP = 3      # Stop playback
    TIME = 4      # Time update (absolute)
    SEEK = 5      # Seek to position
    FILE = 6      # File change
    STATUS = 7    # Status request/response
    MASTER = 8    # Master announcement
    SLAVE = 9     # Slave announcement
    PING = 10     # Ping
    PONG = 11     # Pong


@dataclass(slots=True)
class MultiSyncPacket:
    """Parsed MultiSync packet."""
    command: MultiSyncCommand
    timestamp_us: int  # microseconds since show start (or epoch for TIME)
    sequence: int = 0
    payload: bytes = b""
    sender_ip: str = ""

    @classmethod
    def parse(cls, data: bytes, sender_ip: str) -> Optional[MultiSyncPacket]:
        if len(data) < 9:
            return None
        cmd_byte = data[0]
        try:
            command = MultiSyncCommand(cmd_byte)
        except ValueError:
            logger.debug(f"Unknown MultiSync command: {cmd_byte}")
            return None

        # Timestamp is 8 bytes (uint64, little-endian)
        timestamp_us = struct.unpack("<Q", data[1:9])[0]

        # Sequence number (optional, 2 bytes)
        sequence = 0
        payload = b""
        if len(data) >= 11:
            sequence = struct.unpack("<H", data[9:11])[0]
            payload = data[11:]
        elif len(data) > 9:
            payload = data[9:]

        return cls(
            command=command,
            timestamp_us=timestamp_us,
            sequence=sequence,
            payload=payload,
            sender_ip=sender_ip,
        )

    def __str__(self) -> str:
        return f"MultiSync(cmd={self.command.name}, t={self.timestamp_us/1e6:.3f}s, seq={self.sequence})"


class MultiSyncListener:
    """Listens for FPP MultiSync packets and emits callbacks."""

    def __init__(
        self,
        port: int = 32320,
        bind: str = "0.0.0.0",
        on_packet: Optional[Callable[[MultiSyncPacket], None]] = None,
    ):
        self._port = port
        self._bind = bind
        self._on_packet = on_packet
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._protocol: Optional[asyncio.DatagramProtocol] = None
        self._running = False
        self._last_sync_time: float = 0
        self._last_timestamp_us: int = 0
        self._playing = False
        self._current_file: str = ""

    async def start(self) -> None:
        """Start listening for MultiSync packets."""
        loop = asyncio.get_event_loop()
        sock = _create_reuse_socket(self._port, self._bind)
        self._transport, self._protocol = await loop.create_datagram_endpoint(
            lambda: _MultiSyncProtocol(self),
            sock=sock,
        )
        self._running = True
        logger.info(f"MultiSync listener started on {self._bind}:{self._port} (SO_REUSEPORT)")

    async def stop(self) -> None:
        """Stop listening."""
        self._running = False
        if self._transport:
            self._transport.close()
            self._transport = None
        logger.info("MultiSync listener stopped")

    def _handle_packet(self, packet: MultiSyncPacket) -> None:
        """Process received packet."""
        self._last_sync_time = time.time()
        self._last_timestamp_us = packet.timestamp_us

        if packet.command == MultiSyncCommand.PLAY:
            self._playing = True
            if packet.payload:
                self._current_file = packet.payload.decode("utf-8", errors="ignore")
            logger.info(f"FPP PLAY: {self._current_file} @ {packet.timestamp_us/1e6:.3f}s")
        elif packet.command == MultiSyncCommand.PAUSE:
            self._playing = False
            logger.info(f"FPP PAUSE @ {packet.timestamp_us/1e6:.3f}s")
        elif packet.command == MultiSyncCommand.STOP:
            self._playing = False
            self._current_file = ""
            logger.info("FPP STOP")
        elif packet.command == MultiSyncCommand.TIME:
            # Absolute time update
            pass
        elif packet.command == MultiSyncCommand.FILE:
            self._current_file = packet.payload.decode("utf-8", errors="ignore")
            logger.info(f"FPP FILE: {self._current_file}")

        if self._on_packet:
            try:
                self._on_packet(packet)
            except Exception as e:
                logger.error(f"Error in MultiSync callback: {e}")

    @property
    def is_playing(self) -> bool:
        return self._playing

    @property
    def current_file(self) -> str:
        return self._current_file

    @property
    def last_timestamp_us(self) -> int:
        return self._last_timestamp_us

    @property
    def last_sync_age(self) -> float:
        if not self._last_sync_time:
            return 0.0
        age = time.time() - self._last_sync_time
        return age if age > 0 else 0.0


class _MultiSyncProtocol(asyncio.DatagramProtocol):
    """Asyncio protocol for MultiSync UDP."""

    def __init__(self, listener: MultiSyncListener):
        self._listener = listener

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        packet = MultiSyncPacket.parse(data, addr[0])
        if packet:
            self._listener._handle_packet(packet)


class MultiSyncController:
    """Optionally send MultiSync commands to FPP (when mode=control)."""

    def __init__(self, target_host: str = "localhost", port: int = 32320):
        self._target_host = target_host
        self._port = port
        self._transport: Optional[asyncio.DatagramTransport] = None

    async def start(self) -> None:
        loop = asyncio.get_event_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: asyncio.DatagramProtocol(),
            remote_addr=(self._target_host, self._port),
        )

    async def stop(self) -> None:
        if self._transport:
            self._transport.close()

    def _send(self, command: MultiSyncCommand, timestamp_us: int = 0, payload: bytes = b"") -> None:
        if not self._transport:
            return
        # Format: [CMD][TIMESTAMP(8)][SEQ(2)][PAYLOAD]
        seq = int(time.time() * 1000) & 0xFFFF
        data = struct.pack("<BQH", command, timestamp_us, seq) + payload
        self._transport.sendto(data)

    def play(self, filename: str = "", timestamp_us: int = 0) -> None:
        payload = filename.encode("utf-8") if filename else b""
        self._send(MultiSyncCommand.PLAY, timestamp_us, payload)

    def pause(self, timestamp_us: int = 0) -> None:
        self._send(MultiSyncCommand.PAUSE, timestamp_us)

    def stop(self) -> None:
        self._send(MultiSyncCommand.STOP)

    def seek(self, timestamp_us: int) -> None:
        self._send(MultiSyncCommand.SEEK, timestamp_us)

    def sync(self, timestamp_us: int) -> None:
        self._send(MultiSyncCommand.SYNC, timestamp_us)