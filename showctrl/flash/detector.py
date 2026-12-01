"""MCU type detection for automatic flash method selection."""
from __future__ import annotations
import asyncio
import logging
import subprocess
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from showctrl.mcu.usb_transport import USBDevice

logger = logging.getLogger(__name__)


class MCUType(Enum):
    UNKNOWN = "unknown"
    ESP32 = "esp32"
    ESP32_S2 = "esp32-s2"
    ESP32_S3 = "esp32-s3"
    ESP32_C3 = "esp32-c3"
    RP2040 = "rp2040"
    RP2350 = "rp2350"
    ARDUINO_AVR = "arduino-avr"
    ARDUINO_SAMD = "arduino-samd"
    STM32 = "stm32"


# VID:PID -> MCUType mapping
VID_PID_MAP = {
    # Espressif
    (0x303A, 0x1001): MCUType.ESP32_S2,  # ESP32-S2
    (0x303A, 0x1002): MCUType.ESP32_S2,
    (0x303A, 0x4001): MCUType.ESP32_S3,  # ESP32-S3
    (0x10C4, 0xEA60): MCUType.ESP32,     # CP2102 on ESP32 dev boards
    (0x1A86, 0x7523): MCUType.ESP32,     # CH340 on ESP32 dev boards
    # Raspberry Pi
    (0x2E8A, 0x0005): MCUType.RP2040,    # RP2040 CDC
    (0x2E8A, 0x000A): MCUType.RP2350,    # RP2350 CDC
    (0x2E8A, 0x0003): MCUType.RP2040,    # RP2040 BOOTSEL (mass storage)
    # Arduino
    (0x2341, 0x0042): MCUType.ARDUINO_AVR,    # Uno
    (0x2341, 0x0043): MCUType.ARDUINO_AVR,    # Mega
    (0x2341, 0x8053): MCUType.ARDUINO_SAMD,   # Zero
    (0x2341, 0x004D): MCUType.ARDUINO_SAMD,   # MKR
    # STM32
    (0x0483, 0x374B): MCUType.STM32,    # STM32 DFU
    (0x0483, 0xDF11): MCUType.STM32,    # STM32 DFU
}


@dataclass(slots=True)
class MCUInfo:
    mcu_type: MCUType
    port: str
    vid: int
    pid: int
    serial: str = ""
    manufacturer: str = ""
    product: str = ""
    flash_method: str = ""
    firmware_path: str = ""


def detect_mcu_type(device: USBDevice) -> MCUInfo:
    """Detect MCU type from USB device info."""
    mcu_type = VID_PID_MAP.get((device.vid, device.pid), MCUType.UNKNOWN)

    # Determine flash method
    flash_method = ""
    if mcu_type in (MCUType.ESP32, MCUType.ESP32_S2, MCUType.ESP32_S3, MCUType.ESP32_C3):
        flash_method = "esptool"
    elif mcu_type in (MCUType.RP2040, MCUType.RP2350):
        if device.pid == 0x0003:  # BOOTSEL mode
            flash_method = "uf2"
        else:
            flash_method = "uf2"  # can trigger BOOTSEL via serial
    elif mcu_type in (MCUType.ARDUINO_AVR, MCUType.ARDUINO_SAMD):
        flash_method = "bossac"  # or avrdude
    elif mcu_type == MCUType.STM32:
        flash_method = "dfu-util"

    return MCUInfo(
        mcu_type=mcu_type,
        port=device.port,
        vid=device.vid,
        pid=device.pid,
        serial=device.serial_number,
        manufacturer=device.manufacturer,
        product=device.product,
        flash_method=flash_method,
    )


async def detect_mcu_via_serial(port: str) -> MCUInfo:
    """Try to identify MCU by querying it over serial."""
    # Try our protocol first
    try:
        import serial_asyncio
        import serial
        from showctrl.mcu.protocol import Command, Frame, Response, ResponseCode, parse_info_payload

        reader, writer = await serial_asyncio.open_serial_connection(
            url=port, baudrate=115200
        )

        # Send GET_INFO
        frame = Frame(cmd=Command.GET_INFO)
        writer.write(frame.encode())
        await writer.drain()

        # Read response
        data = await asyncio.wait_for(reader.read(256), timeout=2.0)
        writer.close()
        await writer.wait_closed()

        # Parse
        # Simple frame parsing
        if data and data[0] == 0xAA:
            resp_frame = Frame.decode(data)
            if resp_frame:
                resp = Response.from_frame(resp_frame)
                if resp.code == ResponseCode.OK:
                    info = parse_info_payload(resp.payload)
                    board_type = info.get("board_type", 0)
                    # Map board type to MCU type
                    if board_type in (1, 2, 3):  # ESP32 boards
                        mcu_type = MCUType.ESP32
                        flash_method = "esptool"
                    elif board_type in (10, 11, 12, 13):  # RP2040 boards
                        mcu_type = MCUType.RP2040
                        flash_method = "uf2"
                    else:
                        mcu_type = MCUType.UNKNOWN
                        flash_method = ""

                    return MCUInfo(
                        mcu_type=mcu_type,
                        port=port,
                        vid=0, pid=0,
                        flash_method=flash_method,
                    )
    except Exception as e:
        logger.debug(f"Serial detection failed for {port}: {e}")

    # Fallback: try esptool chip_id
    try:
        proc = await asyncio.create_subprocess_exec(
            "esptool.py", "--port", port, "chip_id",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode == 0:
            output = stdout.decode()
            if "ESP32" in output:
                return MCUInfo(
                    mcu_type=MCUType.ESP32,
                    port=port,
                    vid=0, pid=0,
                    flash_method="esptool",
                )
    except Exception:
        pass

    return MCUInfo(mcu_type=MCUType.UNKNOWN, port=port, vid=0, pid=0)


async def list_all_mcus() -> list[MCUInfo]:
    """List all detected MCUs on USB."""
    import serial.tools.list_ports

    results = []
    for port_info in serial.tools.list_ports.comports():
        if port_info.vid is None or port_info.pid is None:
            continue
        device = USBDevice(
            port=port_info.device,
            vid=port_info.vid,
            pid=port_info.pid,
            serial_number=port_info.serial_number or "",
            manufacturer=port_info.manufacturer or "",
            product=port_info.product or "",
        )
        info = detect_mcu_type(device)
        # Try serial detection for unknowns
        if info.mcu_type == MCUType.UNKNOWN:
            serial_info = await detect_mcu_via_serial(port_info.device)
            if serial_info.mcu_type != MCUType.UNKNOWN:
                info = serial_info
        results.append(info)
    return results