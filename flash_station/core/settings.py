import json
import tempfile
from pathlib import Path

CONFIG_TOML_URL = "https://yudurobotics.github.io/bibox-launchpad/config/config.toml"
FIRMWARE_BASE_URL = "https://embedded.plode.org/v2/bins/"
APP_CONFIG_FILE = Path("bibox_config.json")
FIRMWARE_CACHE_DIR = Path(tempfile.gettempdir()) / "bibox_firmware_cache"
LOG_DIR = Path("bibox_logs")
BAUD_RATES = [115200, 230400, 460800, 921600]
FLASH_ADDRESS = "0x0"

PROXY_URLS = [
    "{url}",
    "https://api.allorigins.win/raw?url={url}",
    "https://corsproxy.io/?{url}",
]


def make_default_slots(hub: int = 1) -> dict:
    return {f"1-{hub}.{i}:x.0": {"num": i, "label": f"Slot {i}"} for i in range(1, 11)}


DEFAULT_SLOTS = make_default_slots(1)

DEFAULT_CONFIG = {
    "slots": DEFAULT_SLOTS,
    "baud_rate": 460800,
    "flash_address": "0x0",
    "chip_override": "",
    "before_flash": "default_reset",
    "after_flash": "hard_reset",
    "config_url": CONFIG_TOML_URL,
    "base_url": FIRMWARE_BASE_URL,
    "usb_keywords": ["USB", "CP210", "CH340", "FTDI", "Silicon"],
    "auto_download": True,
    "parallel_flash": True,
    "usb_hub_slot": 1,
}


def load_config() -> dict:
    if APP_CONFIG_FILE.exists():
        try:
            with open(APP_CONFIG_FILE) as f:
                saved = json.load(f)
            cfg = {**DEFAULT_CONFIG, **saved}
            hub = int(cfg.get("usb_hub_slot", 1))
            cfg["slots"] = {**make_default_slots(hub), **saved.get("slots", {})}
            return cfg
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    with open(APP_CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
