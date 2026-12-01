"""MCU communication protocol definitions."""
from __future__ import annotations
import struct
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import IntEnum
from typing import Protocol
import crcmod


# CRC16-CCITT (XModem) for frame integrity
_crc16_func = crcmod.predefined.mkPredefinedCrcFun("xmodem")


class Command(IntEnum):
    """Host-to-MCU commands."""
    # System
    PING = 0x01
    GET_INFO = 0x02
    RESET = 0x03

    # GPIO / Relays
    RELAY_SET = 0x10
    RELAY_GET = 0x11
    RELAY_BLINK = 0x12
    GPIO_SET = 0x13
    GPIO_GET = 0x14
    GPIO_CONFIG = 0x15  # mode: input/output/pwm

    # Servos
    SERVO_SET = 0x20
    SERVO_GET = 0x21
    SERVO_CONFIG = 0x22  # min/max pulse, trim

    # DMX
    DMX_SET = 0x30
    DMX_GET = 0x31
    DMX_CONFIG = 0x32  # universe, start channel, size

    # LED Strips (WS2812, etc.)
    LED_SET = 0x40
    LED_FILL = 0x41
    LED_EFFECT = 0x42
    LED_CONFIG = 0x43  # count, type, pin, brightness

    # Analog / ADC
    ADC_READ = 0x50
    ADC_CONFIG = 0x51

    # Firmware update
    FW_ENTER_BOOT = 0xF0
    FW_BLOCK = 0xF1
    FW_CRC = 0xF2
    FW_VERIFY = 0xF3


class ResponseCode(IntEnum):
    """MCU-to-Host response codes."""
    OK = 0x00
    ERR_UNKNOWN_CMD = 0x01
    ERR_INVALID_PARAM = 0x02
    ERR_CRC = 0x03
    ERR_BUSY = 0x04
    ERR_NOT_SUPPORTED = 0x05
    ERR_FW_INVALID = 0x10
    ERR_FW_CRC = 0x11
    ERR_FW_SIZE = 0x12


@dataclass(slots=True)
class Frame:
    """Protocol frame."""
    cmd: int
    payload: bytes = b""

    def encode(self) -> bytes:
        """Encode frame: [START][LEN][CMD][PAYLOAD][CRC16][END]."""
        start = b"\xAA"
        end = b"\x55"
        length = len(self.payload) + 1  # +1 for cmd byte
        header = struct.pack("<BB", length, self.cmd)
        data = header + self.payload
        crc = struct.pack("<H", _crc16_func(data))
        return start + data + crc + end

    @classmethod
    def decode(cls, data: bytes) -> Frame | None:
        """Decode frame, return None if invalid."""
        if len(data) < 6:
            return None
        if data[0] != 0xAA or data[-1] != 0x55:
            return None
        length = data[1]
        if len(data) != length + 4:  # start + len + cmd + payload + crc(2) + end
            return None
        cmd = data[2]
        payload = data[3:3 + length - 1]
        crc_received = struct.unpack("<H", data[3 + length - 1:3 + length + 1])[0]
        crc_calc = _crc16_func(data[1:3 + length - 1])
        if crc_received != crc_calc:
            return None
        return cls(cmd=cmd, payload=payload)


@dataclass(slots=True)
class Response:
    """Parsed response frame."""
    code: ResponseCode
    payload: bytes = b""

    @classmethod
    def from_frame(cls, frame: Frame) -> Response:
        if not frame.payload:
            return cls(code=ResponseCode.ERR_INVALID_PARAM)
        return cls(code=ResponseCode(frame.payload[0]), payload=frame.payload[1:])


# ---- Payload builders / parsers ----

def relay_set_payload(index: int, state: bool, fade_ms: int = 0) -> bytes:
    return struct.pack("<BBH", index, 1 if state else 0, fade_ms)


def servo_set_payload(index: int, position_us: int, speed_us_per_s: int = 0) -> bytes:
    return struct.pack("<BHH", index, position_us, speed_us_per_s)


def dmx_set_payload(universe: int, start_channel: int, data: bytes) -> bytes:
    return struct.pack("<BHB", universe, start_channel, len(data)) + data


def led_set_payload(index: int, r: int, g: int, b: int, w: int = 0) -> bytes:
    return struct.pack("<BBBBB", index, r, g, b, w)


def led_fill_payload(start: int, count: int, r: int, g: int, b: int, w: int = 0) -> bytes:
    return struct.pack("<HBBBB", start, count, r, g, b, w)


def fw_block_payload(offset: int, data: bytes) -> bytes:
    return struct.pack("<I", offset) + data


def parse_info_payload(payload: bytes) -> dict:
    """Parse GET_INFO response: [fw_major][fw_minor][fw_patch][board_type][uid...]"""
    if len(payload) < 4:
        return {}
    major, minor, patch, board_type = struct.unpack("<BBBB", payload[:4])
    uid = payload[4:].hex() if len(payload) > 4 else ""
    return {
        "firmware_version": f"{major}.{minor}.{patch}",
        "board_type": board_type,
        "uid": uid,
    }


def parse_relay_get_payload(payload: bytes) -> list[bool]:
    """Parse RELAY_GET response: bitmap of states."""
    states = []
    for byte in payload:
        for i in range(8):
            states.append(bool(byte & (1 << i)))
    return states


# ---- Board Type Registry ----

class BoardType(IntEnum):
    """Known board types (reported by MCU)."""
    GENERIC = 0
    ESP32_RELAY_8CH = 1
    ESP32_SERVO_16CH = 2
    ESP32_DMX_2UNIV = 3
    RP2040_RELAY_8CH = 10
    RP2040_SERVO_8CH = 11
    RP2040_DMX_1UNIV = 12
    RP2040_LED_4CH = 13
    CUSTOM = 255


BOARD_CAPABILITIES: dict[BoardType, dict] = {
    BoardType.ESP32_RELAY_8CH: {"relays": 8, "servos": 0, "dmx_universes": 0, "led_strips": 0},
    BoardType.ESP32_SERVO_16CH: {"relays": 0, "servos": 16, "dmx_universes": 0, "led_strips": 0},
    BoardType.ESP32_DMX_2UNIV: {"relays": 0, "servos": 0, "dmx_universes": 2, "led_strips": 0},
    BoardType.RP2040_RELAY_8CH: {"relays": 8, "servos": 0, "dmx_universes": 0, "led_strips": 0},
    BoardType.RP2040_SERVO_8CH: {"relays": 0, "servos": 8, "dmx_universes": 0, "led_strips": 0},
    BoardType.RP2040_DMX_1UNIV: {"relays": 0, "servos": 0, "dmx_universes": 1, "led_strips": 0},
    BoardType.RP2040_LED_4CH: {"relays": 0, "servos": 0, "dmx_universes": 0, "led_strips": 4},
}


# ---- Transport Abstraction ----

class Transport(Protocol):
    """Abstract transport for MCU communication."""

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def send(self, frame: Frame) -> None: ...
    async def receive(self) -> Frame | None: ...
    async def request(self, frame: Frame, timeout: float = 1.0) -> Frame | None: ...
    @property
    def is_connected(self) -> bool: ...
    @property
    def address(self) -> str: ...