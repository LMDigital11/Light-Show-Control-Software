"""Firmware flashing module."""
from .esp32 import flash_esp32, ESP32Flasher, FlashResult
from .rp2040 import flash_rp2040, RP2040Flasher
from .detector import (
    detect_mcu_type,
    list_all_mcus,
    MCUType,
    MCUInfo,
)

__all__ = [
    "flash_esp32",
    "ESP32Flasher",
    "FlashResult",
    "flash_rp2040",
    "RP2040Flasher",
    "detect_mcu_type",
    "list_all_mcus",
    "MCUType",
    "MCUInfo",
]