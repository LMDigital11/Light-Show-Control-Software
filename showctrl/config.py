"""Configuration management for showctrl."""
from pathlib import Path
from typing import Literal
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class MCPConfig(BaseSettings):
    """Microcontroller transport configuration."""
    model_config = SettingsConfigDict(env_prefix="SHOWCTRL_MCU_")

    # USB settings
    usb_baudrate: int = 115200
    usb_scan_interval: float = 2.0  # seconds
    usb_vid_pid_allowlist_str: str = Field(
        default="10c4:ea60,1a86:7523,2341:0042,2e8a:0005,303a:1001,2e8a:0003"
    )

    @property
    def usb_vid_pid_allowlist(self) -> list[str]:
        return [s.strip() for s in self.usb_vid_pid_allowlist_str.split(",") if s.strip()]

    # ESP-NOW settings
    espnow_enabled: bool = True
    espnow_interface: str = "wlan0"  # or "wlan1" for separate radio
    espnow_channel: int = 1
    espnow_broadcast_mac: str = "ff:ff:ff:ff:ff:ff"
    espnow_bridge_mac: str = ""  # MAC of ESP32 acting as UART bridge (optional)

    # MQTT fallback (optional)
    mqtt_enabled: bool = False
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_topic_prefix: str = "showctrl"


class SyncConfig(BaseSettings):
    """FPP MultiSync configuration."""
    model_config = SettingsConfigDict(env_prefix="SHOWCTRL_SYNC_")

    listen_port: int = 32320
    bind_address: str = "0.0.0.0"
    mode: Literal["listen", "control"] = "listen"  # listen only, or also send commands to FPP
    fpp_host: str = "localhost"
    fpp_api_port: int = 80
    fpp_api_user: str = "fpp"
    fpp_api_password: str = "falcon"


class FlashConfig(BaseSettings):
    """Firmware flashing configuration."""
    model_config = SettingsConfigDict(env_prefix="SHOWCTRL_FLASH_")

    firmware_dir: Path = Path("/opt/showctrl/firmware")
    esptool_baud: int = 921600
    esptool_before: str = "default_reset"
    esptool_after: str = "hard_reset"


class WebConfig(BaseSettings):
    """Web UI configuration."""
    model_config = SettingsConfigDict(env_prefix="SHOWCTRL_WEB_")

    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    websocket_ping_interval: float = 20.0


class LoggingConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHOWCTRL_LOG_")

    level: str = "INFO"
    format: str = "json"  # or "console"


class Settings(BaseSettings):
    """Main settings container."""
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    mcu: MCPConfig = Field(default_factory=MCPConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    flash: FlashConfig = Field(default_factory=FlashConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    log: LoggingConfig = Field(default_factory=LoggingConfig)

    # Device registry (can also be loaded from separate YAML)
    devices_file: Path = Path("/home/fpp/.config/showctrl/devices.yaml")


settings = Settings()