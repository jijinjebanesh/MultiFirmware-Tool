# Flash Station Architecture

Flash Station is package-first.

## Structure

- `flash_station/`
  - Main architecture package.

- `flash_station/app.py`
  - Main application orchestration (menu flow, flashing actions, UI wiring).

- `flash_station/__main__.py`
  - Package CLI entrypoint (`python -m flash_station`).

- `flash_station/bootstrap.py`
  - Runtime bootstrap (`check_deps`, UTF-8 console setup, Rich traceback setup).

- `flash_station/core/settings.py`
  - App constants and config persistence (`load_config`, `save_config`).

- `flash_station/core/toml_config.py`
  - TOML parsing and app/image model building (`parse_toml`, `build_apps`).

- `flash_station/core/chips.py`
  - Chip normalization and presentation helpers.

- `flash_station/infra/remote_config.py`
  - Remote config retrieval with proxy fallback.

## Layers

- `core`: domain and data rules.
- `infra`: external integrations (network/tool boundaries).
- `app`: orchestrates use-cases and terminal UI.

## Run

- `python -m flash_station`
