# Flash Station

A modular command-line firmware flashing station for ESP32 and WCH CH5xx devices, designed for production and lab workflows.

## Overview

Flash Station provides an interactive terminal UI for:

- Loading app/firmware definitions from remote TOML config
- Detecting connected devices across configured USB hub slots
- Flashing selected slots in serial or parallel mode
- Managing firmware cache and logs
- Supporting both ESP targets (`esptool`) and CH5xx targets (`wchisp`)

## Architecture

The project is package-first and organized by responsibility:

- `flash_station/app.py`  
  Main application orchestration (menus, actions, flashing flow)
- `flash_station/core/`  
  Domain logic (chip mapping, config model, TOML parsing)
- `flash_station/infra/`  
  Integration layer (remote config fetch and external boundaries)
- `flash_station/bootstrap.py`  
  Runtime setup (dependency checks, UTF-8 console config)
- `flash_station/__main__.py`  
  Package entrypoint

## Requirements

- Python 3.10+
- Dependencies:
  - `requests`
  - `pyserial`
  - `rich`

Install:

```bash
pip install requests pyserial rich
```

For CH5xx flashing, install `wchisp` and ensure it is available via one of:

- `./wchisp.exe`
- `./wchisp-win-x64/wchisp.exe`
- System `PATH`

## Run

From this folder (`MultiFirmware Tool`):

```bash
python -m flash_station
```

## Configuration

Runtime settings are stored in `bibox_config.json` and include:

- USB slot mapping and labels
- Baud rate
- Flash behavior (`before_flash`, `after_flash`)
- Config URL and firmware base URL
- Auto-download and parallel flashing preferences

## Logs and Cache

- Logs: `bibox_logs/`
- Firmware cache: OS temp directory (`bibox_firmware_cache`)

## Notes

- CH5xx detection uses `wchisp -u probe` as the source of truth.
- On Windows, proper WinUSB/libusb driver setup is required for CH5xx ISP mode.
- Keep the tool running from this project folder to use local config, logs, and firmware assets consistently.
