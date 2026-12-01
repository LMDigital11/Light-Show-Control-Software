"""ESP32 firmware flashing via esptool."""
from __future__ import annotations
import asyncio
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from showctrl.config import settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FlashResult:
    success: bool
    message: str
    output: str = ""


class ESP32Flasher:
    """Flashes ESP32 firmware using esptool.py."""

    def __init__(self, baudrate: int = 921600, before: str = "default_reset", after: str = "hard_reset"):
        self._baudrate = baudrate
        self._before = before
        self._after = after

    async def flash(
        self,
        port: str,
        firmware_path: Path,
        address: int = 0x10000,
        verify: bool = True,
        erase_first: bool = False,
    ) -> FlashResult:
        """Flash firmware to ESP32."""
        if not firmware_path.exists():
            return FlashResult(False, f"Firmware not found: {firmware_path}")

        cmd = [
            "esptool.py",
            "--port", port,
            "--baud", str(self._baudrate),
            "--before", self._before,
            "--after", self._after,
            "write_flash",
            "-z",  # compress
            hex(address),
            str(firmware_path),
        ]

        if erase_first:
            cmd.insert(-2, "--erase-all")

        logger.info(f"Flashing ESP32 on {port}: {' '.join(cmd)}")

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")

            if proc.returncode == 0:
                if verify:
                    verify_result = await self.verify(port, firmware_path, address)
                    if not verify_result.success:
                        return verify_result
                return FlashResult(True, "Flash successful", output)
            else:
                return FlashResult(False, f"esptool exited with {proc.returncode}", output)

        except FileNotFoundError:
            return FlashResult(False, "esptool.py not found. Install with: pip install esptool")
        except Exception as e:
            return FlashResult(False, f"Flash failed: {e}", "")

    async def verify(self, port: str, firmware_path: Path, address: int = 0x10000) -> FlashResult:
        """Verify flashed firmware."""
        cmd = [
            "esptool.py",
            "--port", port,
            "--baud", str(self._baudrate),
            "verify_flash",
            "-z",
            hex(address),
            str(firmware_path),
        ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")

            if proc.returncode == 0:
                return FlashResult(True, "Verify successful", output)
            return FlashResult(False, f"Verify failed (code {proc.returncode})", output)
        except Exception as e:
            return FlashResult(False, f"Verify error: {e}", "")

    async def erase(self, port: str) -> FlashResult:
        """Erase entire flash."""
        cmd = [
            "esptool.py",
            "--port", port,
            "--baud", str(self._baudrate),
            "erase_flash",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")
            if proc.returncode == 0:
                return FlashResult(True, "Erase successful", output)
            return FlashResult(False, f"Erase failed (code {proc.returncode})", output)
        except Exception as e:
            return FlashResult(False, f"Erase error: {e}", "")

    async def get_chip_info(self, port: str) -> FlashResult:
        """Get chip info (model, MAC, flash size)."""
        cmd = [
            "esptool.py",
            "--port", port,
            "--baud", str(self._baudrate),
            "chip_id",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")
            if proc.returncode == 0:
                return FlashResult(True, "Chip info retrieved", output)
            return FlashResult(False, f"Chip info failed (code {proc.returncode})", output)
        except Exception as e:
            return FlashResult(False, f"Chip info error: {e}", "")


async def flash_esp32(
    port: str,
    firmware_path: Path,
    baudrate: int = 921600,
    address: int = 0x10000,
) -> FlashResult:
    """Convenience function for single flash operation."""
    flasher = ESP32Flasher(baudrate=baudrate)
    return await flasher.flash(port, firmware_path, address)