"""Flash Station main application orchestration."""

import os
import sys
import time
import shutil
import threading
import subprocess
import re
from pathlib import Path
from datetime import datetime

from .bootstrap import check_deps, configure_runtime
from .core.chips import chip_color, chip_to_esptool, is_ch_chip
from .core.settings import (
    APP_CONFIG_FILE,
    BAUD_RATES,
    CONFIG_TOML_URL,
    DEFAULT_CONFIG,
    DEFAULT_SLOTS,
    FIRMWARE_BASE_URL,
    FIRMWARE_CACHE_DIR,
    FLASH_ADDRESS,
    LOG_DIR,
    PROXY_URLS,
    load_config,
    make_default_slots,
    save_config,
)
from .core.toml_config import build_apps, parse_toml
from .infra.remote_config import fetch_config_toml as _fetch_config_toml

check_deps()

import requests
import serial.tools.list_ports
from rich.table import Table
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn, DownloadColumn
from rich.prompt import Prompt, Confirm, IntPrompt
from rich.columns import Columns
from rich.text import Text
from rich.live import Live
from rich.rule import Rule
from rich import box

console = configure_runtime()


def fetch_config_toml(url: str) -> str | None:
    return _fetch_config_toml(url, PROXY_URLS)
def wchisp_find_tool() -> str | None:
    """Return full path to wchisp binary, or None."""
    for p in [Path("wchisp-win-x64") / "wchisp.exe", Path("wchisp.exe")]:
        if p.exists():
            return str(p.resolve())
    for name in ("wchisp-cli", "wchisp"):
        found = shutil.which(name)
        if found:
            return found
    return None


def wchisp_probe_devices(tool_path: str) -> list[dict]:
    """
    Run `wchisp -u probe` and return visible ISP devices:
        [{"index": 0, "desc": "CH591[0x9122]"}, ...]

    This is the ONLY reliable CH device detection method.
    We do NOT use WMIC / pyserial location strings for CH routing.

    Actual wchisp output format (as observed):
        11:12:38 [INFO] Found 1 USB device
        11:12:38 [INFO] Opening USB device #0
        11:12:38 [INFO]         Device #0: CH591[0x9122]
        11:12:38 [INFO] hint: use -d to select a specific device

    We match "Device #N: <desc>" lines, which is the canonical device listing.
    We also handle alternative formats like "[N] <desc>" in case future versions differ.
    """
    devices = []
    if not tool_path:
        return devices
    try:
        proc = subprocess.run(
            [tool_path, "-u", "probe"],
            capture_output=True, text=True, timeout=8,
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for line in out.splitlines():
            line = line.strip()

            # Primary format: "Device #0: CH591[0x9122]"
            # (appears in [INFO] lines with leading whitespace stripped)
            m = re.search(r'Device\s+#(\d+):\s*(.+)', line)
            if m:
                idx  = int(m.group(1))
                desc = m.group(2).strip()
                devices.append({"index": idx, "desc": desc})
                continue

            # Fallback format: "[0] CH591[0x9122]" (no [INFO] prefix)
            # Guard: the bracketed number must NOT be a log-level word
            m = re.match(r'^\[(\d+)\]\s+(.+)', line)
            if m:
                idx  = int(m.group(1))
                desc = m.group(2).strip()
                if not any(x in desc.upper() for x in ("INFO","WARN","ERROR","DEBUG")):
                    devices.append({"index": idx, "desc": desc})

    except Exception:
        pass

    # Deduplicate by index (keep first occurrence)
    seen, unique = set(), []
    for d in devices:
        if d["index"] not in seen:
            seen.add(d["index"]); unique.append(d)
    return unique


# ── CH ISP presence checks (for waiting / driver checks) ─────────────────────

def _ch_isp_via_serial() -> bool:
    try:
        for p in serial.tools.list_ports.comports():
            hwid = (p.hwid or "").lower()
            if "55e0" in hwid and ("4348" in hwid or "1a86" in hwid):
                return True
    except Exception:
        pass
    return False


def _ch_isp_via_wmic() -> bool:
    if sys.platform != "win32":
        return False
    try:
        out = subprocess.check_output(
            ["wmic", "path", "Win32_PnPEntity", "where",
             "(DeviceID like '%VID_4348%' or DeviceID like '%VID_1A86%') "
             "and DeviceID like '%PID_55E0%'",
             "get", "DeviceID"],
            text=True, timeout=5, stderr=subprocess.DEVNULL,
        )
        return "55E0" in out.upper()
    except Exception:
        return False


def ch5xx_isp_present() -> bool:
    """
    Return True if a WCH ISP device is present and accessible.
    Preferred: wchisp -u probe (confirms device visible AND driver OK).
    Fallback: pyserial/WMIC scan (catches device even if driver wrong).
    """
    tool = wchisp_find_tool()
    if tool:
        if wchisp_probe_devices(tool):
            return True
    return _ch_isp_via_serial() or _ch_isp_via_wmic()


def ch5xx_winusb_installed() -> bool:
    if sys.platform != "win32":
        return True
    try:
        out = subprocess.check_output(
            ["wmic", "path", "Win32_PnPEntity",
             "where", "(DeviceID like '%VID_4348%' or DeviceID like '%VID_1A86%') "
                      "and DeviceID like '%PID_55E0%'",
             "get", "Service,DeviceID"],
            text=True, timeout=5, stderr=subprocess.DEVNULL,
        )
        lo = out.lower()
        if any(s in lo for s in ("winusb","libusb","libusbk","wudfrd")):
            return True
        if "55e0" in lo:
            return False
    except Exception:
        pass
    return True


def ch5xx_dtr_pulse(port: str) -> bool:
    import serial as _ser
    try:
        with _ser.Serial(port, 115200, timeout=1) as sp:
            sp.dtr = False; time.sleep(0.05)
            sp.dtr = True;  time.sleep(0.05)
            sp.dtr = False; time.sleep(0.10)
        return True
    except Exception:
        return False


def ch5xx_wait_for_isp(tag: str, log_fn, timeout: int = 30) -> bool:
    log_fn(f"{tag} [CH5xx] Waiting for ISP device (up to {timeout}s)…", "cyan")
    deadline = time.time() + timeout
    last = -1
    while time.time() < deadline:
        if ch5xx_isp_present():
            log_fn(f"{tag} [CH5xx] ISP device detected ✓", "bold green")
            return True
        left = int(deadline - time.time())
        if left != last:
            last = left
            log_fn(f"{tag} [CH5xx] Waiting… {left}s  (hold BOOT + re-plug if needed)", "dim")
        time.sleep(0.4)
    log_fn(f"{tag} [CH5xx] Timed out — ISP device not found", "red")
    return False


# ── ESP port detection (location-based, unchanged) ────────────────────────────

def _wch_isp_usb_locations() -> dict:
    """WMIC location map — used for display only, not CH flash routing."""
    locations = {}
    if sys.platform != "win32":
        return locations
    try:
        out = subprocess.check_output(
            ["wmic", "path", "Win32_PnPEntity",
             "where", "(DeviceID like '%VID_4348%' or DeviceID like '%VID_1A86%') "
                      "and DeviceID like '%PID_55E0%'",
             "get", "DeviceID,Name"],
            text=True, timeout=5, stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("DeviceID"):
                continue
            parts     = line.split(None, 1)
            device_id = parts[0] if parts else ""
            name      = parts[1].strip() if len(parts) > 1 else "WCH ISP"
            if not device_id:
                continue
            loc_out = subprocess.check_output(
                ["wmic","path","Win32_PnPEntity",
                 "where", f"DeviceID='{device_id}'",
                 "get","LocationInformation"],
                text=True, timeout=5, stderr=subprocess.DEVNULL,
            )
            for loc_line in loc_out.splitlines():
                loc_line = loc_line.strip()
                if "Port_#" in loc_line and "Hub_#" in loc_line:
                    pm = re.search(r"Port_#(\d+)", loc_line)
                    hm = re.search(r"Hub_#(\d+)",  loc_line)
                    if pm and hm:
                        loc_key = f"1-{int(hm.group(1))}.{int(pm.group(1))}:x.0"
                        locations[loc_key] = f"WCH ISP ({name})"
    except Exception:
        pass
    return locations


def detect_ports(cfg: dict) -> dict:
    keywords  = cfg.get("usb_keywords", ["USB","CP210"])
    slots_cfg = cfg.get("slots", {})
    result    = {}
    for loc, info in slots_cfg.items():
        num = info["num"]
        result[num] = {
            "port": None, "location": loc,
            "label": info.get("label", f"Slot {num}"),
            "detected": False, "isp_mode": False, "device_index": None,
        }
    # Pass 1 – normal CDC serial (ESP / CH UART)
    for p in serial.tools.list_ports.comports():
        desc = p.description or ""
        if not any(kw.lower() in desc.lower() for kw in keywords):
            continue
        loc = p.location or ""
        if loc in slots_cfg:
            num = slots_cfg[loc]["num"]
            result[num].update({
                "port": p.device, "location": loc,
                "label": slots_cfg[loc].get("label", f"Slot {num}"),
                "detected": True, "isp_mode": False, "device_index": None,
            })
    # Pass 2 – WCH ISP via WMIC (best-effort, display only)
    isp_idx = 0
    for loc, desc in _wch_isp_usb_locations().items():
        if loc in slots_cfg:
            num = slots_cfg[loc]["num"]
            if not result[num]["detected"]:
                result[num].update({
                    "port": "USB_ISP", "location": loc,
                    "label": slots_cfg[loc].get("label", f"Slot {num}"),
                    "detected": True, "isp_mode": True, "device_index": isp_idx,
                })
                isp_idx += 1
    return result


def get_all_ports() -> list:
    return serial.tools.list_ports.comports()


def get_isp_devices_raw() -> list:
    devices = []
    for p in serial.tools.list_ports.comports():
        hwid = (p.hwid or "").lower()
        if "55e0" in hwid and ("4348" in hwid or "1a86" in hwid):
            devices.append({"port": p.device, "desc": p.description, "location": p.location or ""})
    for loc, desc in _wch_isp_usb_locations().items():
        if not any(d["location"] == loc for d in devices):
            devices.append({"port": "USB_ISP", "desc": desc, "location": loc})
    return devices


# ═══════════════════════════════════════════════════════════════════════════════
#  FIRMWARE DOWNLOAD
# ═══════════════════════════════════════════════════════════════════════════════

FIRMWARE_CACHE_DIR.mkdir(parents=True, exist_ok=True)

def firmware_cache_path(url: str) -> Path:
    return FIRMWARE_CACHE_DIR / url.split("/")[-1]

def download_firmware(url: str, force: bool = False) -> Path | None:
    dest = firmware_cache_path(url)
    if dest.exists() and not force:
        console.print(f"  [green]▸ Using cached:[/] [dim]{dest.name}[/] ({fmt_bytes(dest.stat().st_size)})")
        return dest
    filename = url.split("/")[-1]
    for try_url in [url, f"https://corsproxy.io/?{url}", f"https://api.allorigins.win/raw?url={url}"]:
        try:
            with Progress(SpinnerColumn(), TextColumn(f"  [cyan]Downloading[/] [bold]{filename}[/]"),
                          BarColumn(bar_width=30), DownloadColumn(), TimeElapsedColumn(),
                          console=console, transient=True) as prog:
                task = prog.add_task("dl", total=None)
                r = requests.get(try_url, stream=True, timeout=30)
                r.raise_for_status()
                prog.update(task, total=int(r.headers.get("content-length", 0)) or None)
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=16384):
                        f.write(chunk); prog.update(task, advance=len(chunk))
            console.print(f"  [green]✓ Downloaded[/] {filename} ({fmt_bytes(dest.stat().st_size)})")
            return dest
        except Exception:
            dest.unlink(missing_ok=True)
    console.print(f"  [red]✗ Download failed for {filename}[/]")
    return None

def list_firmware_cache() -> list:
    return sorted(FIRMWARE_CACHE_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)

def fmt_bytes(n: int) -> str:
    if n < 1024:    return f"{n} B"
    if n < 1048576: return f"{n/1024:.1f} KB"
    return f"{n/1048576:.2f} MB"


# ═══════════════════════════════════════════════════════════════════════════════
#  FLASH DEVICE
# ═══════════════════════════════════════════════════════════════════════════════

def flash_device(
    port: str,
    slot_num: int,
    firmware_path: Path,
    chip: str,
    baud: int,
    flash_address: str,
    before: str,
    after: str,
    results: dict,
    log_lines: list,
    slot_port: str | None = None,    # CDC port used for DTR ISP trigger
    device_index: int | None = None, # wchisp -d <index>
):
    tag = f"[SLOT {slot_num}]"
    log = lambda msg, style="dim": log_lines.append((msg, style))

    file_ext = firmware_path.suffix.lower()
    is_hex   = file_ext == ".hex"
    is_bin   = file_ext == ".bin"

    import copy
    clean_env = copy.copy(os.environ)
    clean_env.pop("PYTHONPATH", None)
    clean_env["PYTHONNOUSERSITE"] = "1"
    venv_scripts = Path(sys.executable).parent

    # ── CH5xx path ─────────────────────────────────────────────────────────
    if is_ch_chip(chip):
        log(f"{tag} [CH5xx] Chip={chip}  File={firmware_path.name}", "cyan")

        if not is_hex:
            log(f"{tag} [CH5xx] ERROR: CH5xx needs .hex firmware, got {file_ext}", "red")
            results[slot_num] = "failed"; return

        try:
            with open(firmware_path, 'r') as f:
                if not f.readline().strip().startswith(":"):
                    log(f"{tag} [CH5xx] ERROR: Invalid Intel HEX format", "red")
                    results[slot_num] = "failed"; return
        except Exception as e:
            log(f"{tag} [CH5xx] ERROR: Cannot read hex file: {e}", "red")
            results[slot_num] = "failed"; return

        tool = wchisp_find_tool()
        if not tool:
            log(f"{tag} [CH5xx] ERROR: wchisp not found", "red")
            log(f"{tag}   Download: https://github.com/ch32-rs/wchisp/releases", "yellow")
            results[slot_num] = "failed"; return
        log(f"{tag} [CH5xx] Tool: {tool}", "dim")

        if not ch5xx_isp_present():
            if not ch5xx_wait_for_isp(tag, log, timeout=30):
                log(f"{tag} [CH5xx] No ISP device — cannot flash", "red")
                results[slot_num] = "failed"; return
        else:
            log(f"{tag} [CH5xx] ISP device present ✓", "bold green")

        if sys.platform == "win32" and not ch5xx_winusb_installed():
            log(f"{tag} [CH5xx] ⚠ WinUSB/libusbK NOT installed", "bold yellow")
            log(f"{tag}   1. Download Zadig: https://zadig.akeo.ie", "cyan")
            log(f"{tag}   2. Options → List All Devices", "cyan")
            log(f"{tag}   3. Select WCH ISP (4348:55E0 or 1A86:55E0)", "cyan")
            log(f"{tag}   4. Set WinUSB → Install/Replace Driver", "cyan")
            results[slot_num] = "failed"; return

        # Build: wchisp -u [-d N] flash firmware.hex
        cmd = [tool, "-u"]
        if device_index is not None:
            cmd += ["-d", str(device_index)]
            log(f"{tag} [CH5xx] Using device index {device_index}", "dim")
        cmd += ["flash", str(firmware_path)]
        log(f"{tag} [CH5xx] CMD: {' '.join(cmd)}", "yellow")

    # ── ESP path ────────────────────────────────────────────────────────────
    elif is_bin or is_hex:
        log(f"{tag} Starting  port={port}  chip={chip}  baud={baud}", "cyan")
        log(f"{tag} Firmware: {firmware_path.name}", "dim")
        esptool_exe = venv_scripts / ("esptool.exe" if sys.platform == "win32" else "esptool")
        if not esptool_exe.exists():
            esptool_exe = venv_scripts / "esptool"
        if not esptool_exe.exists():
            log(f"{tag} esptool not found in {venv_scripts}", "red")
            results[slot_num] = "failed"; return
        cmd = [str(esptool_exe), "--chip", chip, "--port", port,
               "--baud", str(baud), "--before", before, "--after", after,
               "write_flash", flash_address, str(firmware_path)]
    else:
        log(f"{tag} Unsupported file type: {file_ext}", "red")
        results[slot_num] = "failed"; return

    # ── Run ─────────────────────────────────────────────────────────────────
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=clean_env, cwd=str(venv_scripts),
        )
        for line in proc.stdout:
            l = line.rstrip()
            if not l: continue
            style = "dim"
            if "%" in l or "Writing" in l or "burning" in l.lower(): style = "yellow"
            elif any(x in l for x in ("Hash of data","Leaving","✓")) or "success" in l.lower(): style = "green"
            elif any(x in l.lower() for x in ("winusb","libusb","zadig")): style = "bold yellow"
            elif any(x in l.lower() for x in ("error","failed","fail","os error")): style = "red"
            elif any(x in l for x in ("Connecting","Detecting","Chip is","Found","INFO")): style = "cyan"
            log(f"{tag} {l}", style)
        proc.wait()
        if proc.returncode == 0:
            results[slot_num] = "success"
            log(f"{tag} ✓ FLASH SUCCESSFUL", "bold green")
        else:
            results[slot_num] = "failed"
            full = "\n".join(m for m, _ in log_lines)
            if any(x in full.lower() for x in ("winusb","libusb","zadig","os error 2","cannot find")):
                log(f"{tag} ✗ FAILED — driver or path issue", "bold red")
                log(f"{tag} ══════════════════════════════════════════", "yellow")
                log(f"{tag} 'os error 2' = file not found — check path has no spaces", "yellow")
                log(f"{tag} Driver fix: https://zadig.akeo.ie", "yellow")
                log(f"{tag}   Put device in ISP → Zadig → WCH ISP (4348:55E0) → WinUSB", "cyan")
                log(f"{tag} ══════════════════════════════════════════", "yellow")
            else:
                log(f"{tag} ✗ FLASH FAILED (exit {proc.returncode})", "bold red")
    except Exception as e:
        results[slot_num] = "failed"
        log(f"{tag} ✗ Exception: {e}", "bold red")


# ═══════════════════════════════════════════════════════════════════════════════
#  LOGGING
# ═══════════════════════════════════════════════════════════════════════════════

LOG_DIR.mkdir(exist_ok=True)

def save_log(app_name: str, lines: list) -> Path:
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = LOG_DIR / f"{ts}_{app_name}.log"
    with open(path, "w", encoding="utf-8") as f:
        for msg, _ in lines:
            f.write(msg + "\n")
    return path


# ═══════════════════════════════════════════════════════════════════════════════
#  UI HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def header():
    console.print()
    console.print(Panel(
        Text.assemble(
            ("⚡ BiBox Launchpad ", "bold cyan"),
            ("— ", "dim"),
            ("Flash Station", "bold white"),
            (" v2.2", "dim"),
        ),
        border_style="cyan", expand=False,
    ))
    console.print()

def rule(title: str = ""):
    console.print(Rule(f"[bold]{title}[/]" if title else "", style="dim cyan"))

def print_slot_table(slot_status: dict):
    t = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
    t.add_column("Slot",     style="bold", justify="center", width=6)
    t.add_column("Label",    width=12)
    t.add_column("Port",     width=14)
    t.add_column("Location", width=18)
    t.add_column("ISP Idx",  justify="center", width=8)
    t.add_column("Status",   justify="center", width=16)
    for num in sorted(slot_status.keys()):
        s   = slot_status[num]
        idx = s.get("device_index")
        if s.get("isp_mode"):
            status = Text("⚡ ISP MODE", style="bold yellow"); port_str = Text("USB_ISP", style="yellow")
        elif s["detected"]:
            status = Text("● DETECTED", style="bold green");  port_str = Text(s["port"], style="green")
        else:
            status = Text("○ NOT FOUND", style="dim");         port_str = Text("—", style="dim")
        t.add_row(
            Text(str(num), style="bold cyan"), Text(s["label"]), port_str,
            Text(s["location"], style="dim"),
            Text(str(idx) if idx is not None else "—", style="yellow" if idx is not None else "dim"),
            status,
        )
    console.print(t)

def print_port_table(ports: list, cfg: dict):
    if not ports:
        console.print("  [dim]No serial ports found.[/]"); return
    keywords = cfg.get("usb_keywords", [])
    t = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
    t.add_column("Device", width=14); t.add_column("Description", width=30)
    t.add_column("Location", width=20); t.add_column("HWID", width=30); t.add_column("Match", width=8, justify="center")
    for p in ports:
        desc    = p.description or ""
        matched = any(kw.lower() in desc.lower() for kw in keywords)
        t.add_row(Text(p.device, style="cyan"), Text(desc[:30], style="white" if matched else "dim"),
                  Text(p.location or "—", style="dim"), Text((p.hwid or "")[:30], style="dim"),
                  Text("✓", style="green") if matched else Text("—", style="dim"))
    console.print(t)

def print_app_table(apps: list):
    t = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
    t.add_column("#", justify="right", width=5, style="dim"); t.add_column("Application", width=22)
    t.add_column("Chipsets", width=26); t.add_column("Images", justify="center", width=8)
    t.add_column("Latest Image", width=55)
    for i, app in enumerate(apps, 1):
        chips  = " ".join(f"[{chip_color(c)}]{c}[/]" for c in app["chipsets"])
        latest = app["images"][-1]["path"] if app["images"] else "—"
        t.add_row(str(i), Text(app["name"], style="bold white"), Text.from_markup(chips),
                  str(len(app["images"])), Text(latest, style="dim", overflow="ellipsis"))
    console.print(t)

def print_image_table(images: list, selected_idx: int = -1):
    t = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
    t.add_column("#", justify="right", width=5, style="dim"); t.add_column("Key / Chip", width=18)
    t.add_column("Path", width=70); t.add_column("", width=12)
    for i, img in enumerate(images, 1):
        is_sel = (i - 1) == selected_idx; is_latest = i == len(images)
        cached = firmware_cache_path(img["url"]).exists()
        t.add_row(
            Text("→" if is_sel else str(i), style="bold cyan" if is_sel else "dim"),
            Text(img["key"],  style="bold cyan" if is_sel else "white"),
            Text(img["path"], style="cyan"      if is_sel else "dim"),
            Text.assemble(("▲ LATEST " if is_latest else ""), ("💾" if cached else "")),
        )
    console.print(t)

def pick_number(prompt: str, lo: int, hi: int, default: int | None = None) -> int:
    while True:
        try:
            raw = Prompt.ask(
                f"  [cyan]{prompt}[/]" + (f" [dim](default {default})[/]" if default is not None else ""),
                default=str(default) if default is not None else ...,
            )
            n = int(raw)
            if lo <= n <= hi:
                return n
            console.print(f"  [red]Enter a number {lo}–{hi}[/]")
        except ValueError:
            console.print(f"  [red]Please enter a number {lo}–{hi}[/]")
        except KeyboardInterrupt:
            if default is not None: return default
            raise

def pick_multi(prompt: str, options: list, default_all: bool = True) -> list:
    console.print(f"\n  [cyan]{prompt}[/]")
    console.print("  [dim]Examples: [bold]1[/]  [bold]1,3,5[/]  [bold]all[/]  [bold]none[/][/]")
    default_str = "all" if default_all else "none"
    raw = Prompt.ask(f"  [cyan]Selection[/] [dim](default={default_str})[/]", default=default_str).strip().lower()
    if raw == "all":  return list(range(len(options)))
    if raw == "none": return []
    result = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            n = int(part) - 1
            if 0 <= n < len(options): result.append(n)
    return result


# ═══════════════════════════════════════════════════════════════════════════════
#  MENU ACTIONS
# ═══════════════════════════════════════════════════════════════════════════════

def action_load_config(cfg: dict) -> list:
    rule("Load Remote Config")
    url = cfg.get("config_url", CONFIG_TOML_URL)
    console.print(f"  Fetching [cyan]{url}[/]…")
    with console.status("[cyan]Downloading config…[/]", spinner="dots"):
        text = fetch_config_toml(url)
    if not text:
        console.print("  [red]✗ Failed to fetch config.[/]"); return []
    try:
        parsed = parse_toml(text)
        apps   = build_apps(parsed, cfg.get("base_url", FIRMWARE_BASE_URL))
        console.print(f"  [green]✓ Loaded {len(apps)} applications[/]")
        return apps
    except Exception as e:
        console.print(f"  [red]✗ Parse error: {e}[/]"); return []

def action_select_app(apps: list) -> dict | None:
    if not apps:
        console.print("  [red]No apps loaded. Use option 1 first.[/]"); return None
    rule("Select Application")
    query    = Prompt.ask("  [cyan]Search[/] [dim](Enter = show all)[/]", default="").strip().lower()
    filtered = [a for a in apps if query in a["name"].lower()] if query else apps[:]
    if not filtered:
        console.print(f"  [yellow]No apps match '{query}'[/]"); return None
    print_app_table(filtered)
    return filtered[pick_number("Select app number", 1, len(filtered)) - 1]

def action_select_image(app: dict) -> dict | None:
    rule(f"Select Firmware Image — {app['name']}")
    chips_str = "  ".join(f"[{chip_color(c)}]{c}[/]" for c in app["chipsets"])
    console.print(f"  Chipsets: {chips_str}\n")
    imgs = app["images"]
    print_image_table(imgs, selected_idx=len(imgs)-1)
    return imgs[pick_number("Select image number", 1, len(imgs), default=len(imgs)) - 1]

def action_download(image: dict, force: bool = False) -> Path | None:
    rule("Download Firmware")
    console.print(f"  URL: [dim]{image['url']}[/]")
    return download_firmware(image["url"], force=force)

def action_scan_ports(cfg: dict) -> dict:
    rule("Port Scan")
    slot_status = detect_ports(cfg)
    detected    = sum(1 for s in slot_status.values() if s["detected"])
    console.print(f"  [bold]{detected}[/] / [bold]{len(slot_status)}[/] slots detected\n")
    print_slot_table(slot_status)

    all_ports = get_all_ports()
    isp_raw   = get_isp_devices_raw()

    console.print(f"\n  [dim]All {len(all_ports)} serial port(s):[/]")
    print_port_table(all_ports, cfg)

    if isp_raw:
        console.print(f"\n  [yellow]⚡ {len(isp_raw)} WCH ISP device(s) visible to OS:[/]")
        t = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
        t.add_column("Port", width=14); t.add_column("Description", width=32); t.add_column("Location", width=20)
        for d in isp_raw:
            t.add_row(Text(d["port"], style="yellow"), Text(d["desc"] or "WCH ISP"),
                      Text(d["location"] or "—", style="dim"))
        console.print(t)

    # ── wchisp probe — authoritative CH device list ────────────────────────
    console.print()
    tool = wchisp_find_tool()
    if tool:
        console.print(f"  [cyan]wchisp probe[/]  [dim]({tool})[/]")
        probed = wchisp_probe_devices(tool)
        if probed:
            console.print(f"  [green]wchisp sees {len(probed)} ISP device(s):[/]")
            pt = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
            pt.add_column("Index", width=7, justify="center"); pt.add_column("Description", width=55)
            for d in probed:
                pt.add_row(Text(str(d["index"]), style="bold yellow"), Text(d["desc"]))
            console.print(pt)
            console.print("  [dim]Index = value used for  wchisp -d N  when multiple boards are connected[/]")
        elif ch5xx_isp_present():
            console.print("  [yellow]ISP device seen by OS but wchisp probe returned nothing.[/]")
            console.print("  [yellow]→ Install WinUSB via Zadig: https://zadig.akeo.ie[/]")
        else:
            console.print("  [dim]No WCH ISP devices found (is board in ISP mode?)[/]")
    else:
        console.print("  [yellow]wchisp not found — CH5xx flashing unavailable[/]")
        console.print("  [dim]Download: https://github.com/ch32-rs/wchisp/releases[/]")

    return slot_status

def action_select_slots(slot_status: dict) -> list:
    detected_nums = sorted(n for n, s in slot_status.items() if s["detected"])
    if not detected_nums:
        console.print("  [yellow]No slots detected. Connect devices and rescan.[/]"); return []
    console.print(f"  [green]{len(detected_nums)} slot(s) detected:[/] {', '.join(str(n) for n in detected_nums)}")
    idxs     = pick_multi("Choose slots to flash", detected_nums, default_all=True)
    selected = [detected_nums[i] for i in idxs if i < len(detected_nums)]
    if selected:
        console.print(f"  [cyan]Selected:[/] {', '.join(str(s) for s in selected)}")
    return selected


def ch_probe_and_pick(tool: str) -> dict | None:
    """
    Run wchisp probe and let the user pick which device(s) to flash.
    Returns a flash-ready slot dict keyed by wchisp device index, or None on abort.

    Single device  → picked automatically (no prompt).
    Multiple       → user chooses by index.
    None found     → user can choose to try anyway (auto-detect, no -d flag).
    """
    probed = wchisp_probe_devices(tool)

    if not probed:
        console.print("  [yellow]wchisp probe found no devices.[/]")
        console.print("  [dim]Make sure board is in ISP mode and WinUSB driver is installed.[/]")
        if not Confirm.ask("  Flash anyway (wchisp will auto-detect, no -d flag)?", default=True):
            return None
        return {0: {"port": "USB_ISP", "label": "CH ISP (auto)", "detected": True,
                    "isp_mode": True, "device_index": None, "location": "", "desc": "auto-detect"}}

    if len(probed) == 1:
        d = probed[0]
        console.print(f"  [green]Single device → index {d['index']}:[/] {d['desc']}")
        return {d["index"]: {"port": "USB_ISP", "label": f"CH ISP #{d['index']}",
                             "detected": True, "isp_mode": True,
                             "device_index": d["index"], "location": "", "desc": d["desc"]}}

    # Multiple devices
    console.print(f"  [yellow]{len(probed)} ISP devices found:[/]")
    pt = Table(box=box.SIMPLE_HEAVY, border_style="dim", show_header=True, padding=(0,1))
    pt.add_column("Index", width=7, justify="center"); pt.add_column("Description", width=55)
    for d in probed:
        pt.add_row(Text(str(d["index"]), style="bold yellow"), Text(d["desc"]))
    console.print(pt)
    console.print()
    raw = Prompt.ask(
        "  [cyan]Which index(es) to flash?[/] [dim](e.g. 0  or  0,1  or  all)[/]",
        default="all",
    ).strip().lower()
    if raw == "all":
        chosen = [d["index"] for d in probed]
    else:
        avail  = {d["index"]: d for d in probed}
        chosen = []
        for part in raw.split(","):
            part = part.strip()
            if part.isdigit() and int(part) in avail:
                chosen.append(int(part))
        if not chosen:
            console.print("  [red]No valid indexes selected.[/]"); return None

    result = {}
    for d in probed:
        if d["index"] in chosen:
            result[d["index"]] = {
                "port": "USB_ISP", "label": f"CH ISP #{d['index']}",
                "detected": True, "isp_mode": True,
                "device_index": d["index"], "location": "", "desc": d["desc"],
            }
    return result


def action_flash(
    slot_status: dict,
    selected_slots: list,
    firmware_path: Path,
    app: dict | None,
    cfg: dict,
):
    rule("⚡ Flash")

    # ── Chip selection ────────────────────────────────────────────────────
    if app:
        chipsets = app["chipsets"]; app_name = app["name"]
    else:
        possible_chips = [
            "ESP32","ESP32-S3","ESP32-H2","ESP32-C2","ESP32-C3","ESP32-C6",
            "CH591","CH592","CH572",
        ]
        console.print("  [cyan]Custom firmware mode — select target chip:[/]\n")
        for i, c in enumerate(possible_chips, 1):
            console.print(f"    [{i}] {c}")
        console.print()
        chipsets = [possible_chips[pick_number("Select chip", 1, len(possible_chips), default=1) - 1]]
        app_name = "Custom Firmware"

    chip       = chip_to_esptool(chipsets, cfg.get("chip_override", ""))
    baud       = int(cfg.get("baud_rate", 460800))
    flash_addr = cfg.get("flash_address", "0x0")
    before     = cfg.get("before_flash", "default_reset")
    after      = cfg.get("after_flash",  "hard_reset")
    parallel   = cfg.get("parallel_flash", True)
    ch_mode    = is_ch_chip(chip)

    # ── CH5xx preparation ─────────────────────────────────────────────────
    if ch_mode:
        tool = wchisp_find_tool()
        if not tool:
            console.print("  [red]wchisp not found — cannot flash CH chips.[/]")
            console.print("  [dim]Download: https://github.com/ch32-rs/wchisp/releases[/]")
            return

        # Try DTR trigger on any CDC port before we enter ISP mode
        for num in selected_slots:
            p = slot_status.get(num, {}).get("port")
            if p and p != "USB_ISP":
                console.print(f"  [cyan]DTR ISP trigger on {p}…[/]")
                ok = ch5xx_dtr_pulse(p)
                console.print(f"  [green]✓ DTR sent[/]" if ok else "  [yellow]DTR failed — trigger ISP manually[/]")
                break

        already_isp = any(
            slot_status.get(n, {}).get("isp_mode") for n in selected_slots
        ) or ch5xx_isp_present()

        if not already_isp:
            console.print()
            console.print(Panel(
                Text.assemble(
                    ("⚠️  Put the board into ISP / bootloader mode\n\n", "bold yellow"),
                    ("Normal mode:  VID:PID  B1B0:8055  ← NOT this\n", "dim"),
                    ("ISP mode:     VID:PID  4348:55E0  or  1A86:55E0  ← need this\n\n", "dim"),
                    ("Steps:\n", "dim"),
                    ("  1. Unplug USB\n", "cyan"),
                    ("  2. Hold BOOT\n", "cyan"),
                    ("  3. Plug USB in\n", "cyan"),
                    ("  4. Release BOOT\n", "cyan"),
                    ("  5. Confirm below ↓\n\n", "cyan"),
                    ("Tip: if device disappears on BOOT release → install Zadig driver\n", "dim"),
                    ("while holding BOOT, BEFORE releasing it.\n", "yellow"),
                ),
                border_style="yellow", padding=(1, 2),
            ))
        else:
            console.print(f"  [green]✓ ISP device already present[/]")
        console.print()

        # ── KEY CHANGE: wchisp probe drives the slot list ─────────────────
        # We do NOT use slot_status / USB location matching for CH.
        # wchisp is the only reliable source.
        console.print("  [cyan]Probing via wchisp…[/]")
        probe_result = ch_probe_and_pick(tool)
        if probe_result is None:
            console.print("  [dim]Aborted.[/]"); return

        slot_status    = probe_result
        selected_slots = sorted(probe_result.keys())

    # ── Summary ───────────────────────────────────────────────────────────
    t = Table(box=box.SIMPLE, border_style="dim", show_header=False, padding=(0,1))
    t.add_column(width=18, style="dim"); t.add_column(width=46)
    t.add_row("Application", Text(app_name, style="bold cyan" if app else "bold yellow"))
    t.add_row("Firmware",    Text(firmware_path.name))
    t.add_row("Chip",        Text(chip, style=chip_color(chip)))
    if ch_mode:
        t.add_row("Flash mode",  Text("wchisp -u  (USB ISP)", style="yellow"))
        t.add_row("Sequencing",  Text("Sequential (always for CH)", style="dim"))
        dev_map = "  ".join(
            f"[idx={slot_status[n]['device_index']}] {slot_status[n].get('desc','')[:30]}"
            if slot_status[n]["device_index"] is not None
            else "[auto-detect]"
            for n in selected_slots
        )
        t.add_row("Devices", Text(dev_map or "auto", style="yellow"))
    else:
        t.add_row("Baud",    Text(str(baud)))
        t.add_row("Address", Text(flash_addr))
        t.add_row("Slots",   Text(", ".join(str(s) for s in selected_slots), style="green"))
        t.add_row("Mode",    Text("Parallel" if parallel else "Sequential", style="yellow"))
    console.print(t)

    if not Confirm.ask("  [yellow]Proceed with flash?[/]", default=True):
        console.print("  [dim]Aborted.[/]"); return

    results       = {}
    log_lines     = []
    start_time    = time.time()
    slot_progress = {n: {"status": "waiting"} for n in selected_slots}

    def run_sequential():
        for num in selected_slots:
            s = slot_status[num]
            slot_progress[num]["status"] = "flashing"
            flash_device(s["port"], num, firmware_path, chip, baud, flash_addr,
                         before, after, results, log_lines,
                         slot_port=None, device_index=s.get("device_index"))

    def run_parallel():
        threads = []
        for num in selected_slots:
            s  = slot_status[num]
            slot_progress[num]["status"] = "flashing"
            th = threading.Thread(
                target=flash_device,
                args=(s["port"], num, firmware_path, chip, baud, flash_addr,
                      before, after, results, log_lines, None, s.get("device_index")),
                daemon=True,
            )
            th.start(); threads.append(th)
        for th in threads: th.join()

    console.print()
    with Live(console=console, refresh_per_second=10) as live:
        def render():
            lines = []
            for num in selected_slots:
                r   = results.get(num)
                st  = slot_progress[num]["status"]
                icon  = "✓" if r == "success" else "✗" if r == "failed" else "⟳" if st == "flashing" else "○"
                style = ("bold green" if r == "success" else "bold red" if r == "failed"
                         else "yellow" if st == "flashing" else "dim")
                s   = slot_status[num]
                idx = s.get("device_index")
                idx_t = f" [idx={idx}]" if idx is not None else " [auto]"
                lines.append(Text.assemble(
                    f"  {icon} ", style,
                    (s.get("label", f"Slot {num}") + " ", "bold"),
                    (s["port"], "cyan"), (idx_t, "yellow"),
                    (f"  [{r}]" if r else "  [flashing…]" if st == "flashing" else "  [waiting]", "dim"),
                ))
            output = lines + [Text("")]
            for msg, s in log_lines[-8:]:
                output.append(Text(f"  {msg}", style=s, overflow="ellipsis"))
            from rich.console import Group
            return Group(*output)

        use_parallel = (not ch_mode) and parallel
        flash_thread = threading.Thread(
            target=run_parallel if use_parallel else run_sequential, daemon=True
        )
        flash_thread.start()
        while flash_thread.is_alive():
            live.update(render()); time.sleep(0.1)
        live.update(render())

    elapsed = time.time() - start_time
    console.print(); rule("Results")

    ok   = [n for n, r in results.items() if r == "success"]
    fail = [n for n, r in results.items() if r == "failed"]

    res_t = Table(box=box.SIMPLE_HEAVY, border_style="dim", padding=(0,1))
    res_t.add_column("Slot/Idx", width=10, justify="center")
    res_t.add_column("Port",     width=14)
    res_t.add_column("Device",   width=35)
    res_t.add_column("Result",   width=14)
    for num in selected_slots:
        r     = results.get(num, "unknown")
        color = "green" if r == "success" else "red"
        icon  = "✓" if r == "success" else "✗"
        s     = slot_status[num]
        res_t.add_row(
            Text(str(num), style="bold"), Text(s["port"] or "—", style="dim"),
            Text(s.get("desc", s.get("label",""))[:35], style="dim"),
            Text(f"{icon} {r.upper()}", style=f"bold {color}"),
        )
    console.print(res_t)
    console.print(f"  [dim]Elapsed: {elapsed:.1f}s[/]")
    if ok:   console.print(f"  [bold green]✓ {len(ok)} device(s) flashed[/]")
    if fail: console.print(f"  [bold red]✗ {len(fail)} device(s) failed[/]")

    log_path = save_log(app_name, log_lines)
    console.print(f"  [dim]Log: {log_path}[/]")
    if fail or Confirm.ask("  Show full flash log?", default=False):
        console.print()
        for msg, style in log_lines:
            console.print(f"  {msg}", style=style)


# ═══════════════════════════════════════════════════════════════════════════════
#  SETTINGS / SLOT EDITOR
# ═══════════════════════════════════════════════════════════════════════════════

def action_edit_slots(cfg: dict) -> dict:
    rule("Edit Slot Configuration")
    slots   = cfg.get("slots", {})
    old_hub = int(cfg.get("usb_hub_slot", 1))
    console.print(f"  [bold]USB Hub Slot:[/] currently [cyan]{old_hub}[/]")
    new_hub = IntPrompt.ask("  [cyan]USB hub slot number[/]", default=old_hub)
    if new_hub != old_hub:
        cfg["usb_hub_slot"] = new_hub; slots = make_default_slots(new_hub)
        console.print(f"  [green]✓ Hub updated to {new_hub}[/]")
    console.print()
    while True:
        console.print("\n  [bold]Current slots:[/]")
        items = sorted(slots.items(), key=lambda x: x[1]["num"])
        for i, (loc, info) in enumerate(items, 1):
            console.print(f"    [dim]{i:2d}.[/] [cyan]{info['num']:>3}[/] | {info.get('label','—'):12} | [dim]{loc}[/]")
        console.print("\n  [cyan]a[/]dd  [cyan]e[/]dit  [cyan]d[/]elete  [cyan]r[/]eset  [cyan]b[/]ack")
        choice = Prompt.ask("  [cyan]>[/]", default="b").strip().lower()
        if choice == "b": break
        elif choice == "a":
            loc   = Prompt.ask("  [cyan]USB Location[/] (e.g. 1-1.3:x.0)").strip()
            num   = IntPrompt.ask("  [cyan]Slot number[/]")
            label = Prompt.ask(f"  [cyan]Label[/]", default=f"Slot {num}").strip()
            slots[loc] = {"num": num, "label": label}; console.print(f"  [green]✓ Added slot {num}[/]")
        elif choice == "e":
            n = pick_number("Entry # to edit", 1, len(items))
            loc, info = items[n-1]
            new_loc   = Prompt.ask(f"  [cyan]USB Location[/]", default=loc).strip()
            new_num   = IntPrompt.ask(f"  [cyan]Slot number[/]", default=info["num"])
            new_label = Prompt.ask(f"  [cyan]Label[/]", default=info.get("label","")).strip()
            if new_loc != loc: del slots[loc]
            slots[new_loc] = {"num": new_num, "label": new_label}; console.print("  [green]✓ Updated[/]")
        elif choice == "d":
            n = pick_number("Entry # to delete", 1, len(items))
            loc, info = items[n-1]
            if Confirm.ask(f"  Delete slot {info['num']} ({loc})?", default=False):
                del slots[loc]; console.print("  [green]✓ Deleted[/]")
        elif choice == "r":
            if Confirm.ask("  Reset all slots to defaults?", default=False):
                slots = dict(DEFAULT_SLOTS); console.print("  [green]✓ Reset[/]")
    cfg["slots"] = slots; save_config(cfg)
    console.print("  [green]✓ Slot config saved[/]"); return cfg

def action_edit_settings(cfg: dict) -> dict:
    rule("Settings")
    console.print("\n  [bold]Flash Settings[/]")
    cfg["baud_rate"] = int(Prompt.ask(
        f"  [cyan]Baud rate[/]  [dim]({'/'.join(str(b) for b in BAUD_RATES)})[/]",
        default=str(cfg.get("baud_rate", 460800))))
    cfg["flash_address"] = Prompt.ask("  [cyan]Flash address[/]", default=cfg.get("flash_address","0x0")).strip()
    cfg["chip_override"] = Prompt.ask("  [cyan]Chip override[/] [dim](blank=auto)[/]", default=cfg.get("chip_override","")).strip()
    console.print("\n  [bold]Before/After Flash[/]")
    console.print("  Before: default_reset | no_reset | no_reset_no_sync")
    cfg["before_flash"] = Prompt.ask("  [cyan]Before flash[/]", default=cfg.get("before_flash","default_reset")).strip()
    console.print("  After:  hard_reset | soft_reset | no_reset")
    cfg["after_flash"]  = Prompt.ask("  [cyan]After flash[/]",  default=cfg.get("after_flash","hard_reset")).strip()
    console.print("\n  [bold]Config URLs[/]")
    cfg["config_url"] = Prompt.ask("  [cyan]Config TOML URL[/]", default=cfg.get("config_url", CONFIG_TOML_URL)).strip()
    cfg["base_url"]   = Prompt.ask("  [cyan]Firmware base URL[/]", default=cfg.get("base_url", FIRMWARE_BASE_URL)).strip()
    console.print("\n  [bold]USB Keywords[/]")
    cfg["usb_keywords"] = [k.strip() for k in Prompt.ask(
        "  [cyan]Keywords (comma-separated)[/]",
        default=", ".join(cfg.get("usb_keywords", ["USB","CP210"]))).split(",") if k.strip()]
    console.print("\n  [bold]Behaviour[/]")
    cfg["auto_download"]  = Confirm.ask("  [cyan]Auto-download firmware on app select?[/]", default=cfg.get("auto_download", True))
    cfg["parallel_flash"] = Confirm.ask("  [cyan]Parallel flash for ESP chips?[/] [dim](CH always sequential)[/]", default=cfg.get("parallel_flash", True))
    save_config(cfg); console.print("\n  [green]✓ Settings saved[/]"); return cfg

def action_cache_manager():
    rule("Firmware Cache")
    files = list_firmware_cache()
    if not files: console.print("  [dim]Cache is empty.[/]"); return
    total = sum(f.stat().st_size for f in files)
    console.print(f"  [bold]{len(files)}[/] file(s)  [dim]{fmt_bytes(total)} total[/]\n")
    t = Table(box=box.SIMPLE_HEAVY, border_style="dim", padding=(0,1))
    t.add_column("#", width=5, style="dim", justify="right"); t.add_column("Filename", width=55)
    t.add_column("Size", width=12, justify="right"); t.add_column("Cached", width=20)
    for i, f in enumerate(files, 1):
        mtime = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        t.add_row(str(i), Text(f.name), Text(fmt_bytes(f.stat().st_size), style="cyan"), Text(mtime, style="dim"))
    console.print(t)
    console.print("\n  [cyan]d[/]elete one  [cyan]c[/]lear all  [cyan]b[/]ack")
    choice = Prompt.ask("  [cyan]>[/]", default="b").strip().lower()
    if choice == "d":
        n = pick_number("File # to delete", 1, len(files))
        if Confirm.ask(f"  Delete {files[n-1].name}?", default=False):
            files[n-1].unlink(); console.print("  [green]✓ Deleted[/]")
    elif choice == "c":
        if Confirm.ask("  Clear entire cache?", default=False):
            for f in files: f.unlink()
            console.print("  [green]✓ Cache cleared[/]")

def action_quick_flash(apps: list, cfg: dict):
    if not apps:
        console.print("  [red]Load config first (option 1).[/]")
        return

    app = action_select_app(apps)
    if not app:
        return

    image = action_select_image(app)
    if not image:
        return

    cached = firmware_cache_path(image["url"])
    fw = cached if cached.exists() else action_download(image)
    if not fw:
        return

    chip = chip_to_esptool(app["chipsets"], cfg.get("chip_override", ""))

    # CH5xx path: do NOT depend on slot scan
    if is_ch_chip(chip):
        action_flash({}, [], fw, app, cfg)
        return

    # ESP path: keep normal slot flow
    slot_status = action_scan_ports(cfg)
    selected = action_select_slots(slot_status)
    if not selected:
        console.print("  [yellow]No slots selected.[/]")
        return
    action_flash(slot_status, selected, fw, app, cfg)

def action_show_logs():
    rule("Flash Logs")
    logs = sorted(LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not logs: console.print("  [dim]No logs found.[/]"); return
    t = Table(box=box.SIMPLE_HEAVY, border_style="dim", padding=(0,1))
    t.add_column("#", width=5, style="dim", justify="right"); t.add_column("File", width=45)
    t.add_column("Size", width=10, justify="right"); t.add_column("Date", width=20)
    for i, f in enumerate(logs, 1):
        mtime = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        t.add_row(str(i), Text(f.name), Text(fmt_bytes(f.stat().st_size), style="dim"), Text(mtime, style="dim"))
    console.print(t)
    choice = Prompt.ask("\n  [cyan]View log # (Enter = back)[/]", default="").strip()
    if choice.isdigit():
        n = int(choice)
        if 1 <= n <= len(logs):
            console.print()
            for line in logs[n-1].read_text(encoding="utf-8").splitlines():
                if "✓" in line or "SUCCESS" in line.upper(): console.print(f"  [green]{line}[/]")
                elif "✗" in line or "FAIL" in line.upper() or "ERROR" in line.upper(): console.print(f"  [red]{line}[/]")
                elif "%" in line or "Writing" in line: console.print(f"  [yellow]{line}[/]")
                elif line.startswith("[SLOT"): console.print(f"  [cyan]{line}[/]")
                else: console.print(f"  [dim]{line}[/]")


# ── Live Sensor Dashboard ──────────────────────────────────────────────────────
def action_dashboard(cfg: dict):
    import serial as _serial
    rule("Live Sensor Dashboard")
    slot_status = detect_ports(cfg)
    detected    = {n: s for n, s in slot_status.items() if s["detected"]}
    if not detected:
        console.print("  [yellow]No devices detected.[/]")
        Prompt.ask("  [dim]Press Enter[/]", default=""); return
    console.print(f"  Connecting to [cyan]{len(detected)}[/] device(s)… [dim](Ctrl+C to exit)[/]\n")
    handles = {}
    for num, s in sorted(detected.items()):
        try:
            h = _serial.Serial(s["port"], 115200, timeout=0.05)
            handles[num] = h; console.print(f"  [green]✓[/] Slot {num} — {s['port']}")
        except Exception as e:
            console.print(f"  [red]✗[/] Slot {num} — {s['port']}: {e}")
    if not handles:
        console.print("  [red]Could not open any ports.[/]")
        Prompt.ask("  [dim]Press Enter[/]", default=""); return

    dev_state = {num: {"label": slot_status[num]["label"], "port": slot_status[num]["port"],
                       "pa1":0,"pb1":0,"pc1":0,"mic":"---","prox":0,
                       "gest":"NONE","ble":"---","r":0,"g":0,"b":0,"raw":"","err":"","lines":0}
                 for num in handles}

    def parse_line(line, state):
        try:
            for key, pat in [("pa1",r"PA:(\d+)"),("pb1",r"PB:(\d+)"),("pc1",r"PC:(\d+)"),
                              ("prox",r"prox=(\d+)"),("r",r"R:(\d+)"),("g",r"G:(\d+)"),("b",r"B:(\d+)")]:
                m = re.search(pat, line)
                if m: state[key] = int(m.group(1))
            for key, pat in [("mic",r"MIC:(\w+)"),("gest",r"gest=(\w+)"),("ble",r"BLE:(\w+)")]:
                m = re.search(pat, line)
                if m: state[key] = m.group(1)
            state["lines"] += 1; state["err"] = ""
        except Exception as e:
            state["err"] = str(e)

    def bar(val, maxv, width=8):
        filled = max(0, min(width, int(round(val/maxv*width)) if maxv else 0))
        return "█"*filled + "░"*(width-filled)

    def adc_color(v): return "dim" if v<500 else "green" if v<2000 else "yellow" if v<3500 else "red"
    def prox_color(v): return "dim" if v<20 else "yellow" if v<80 else "red"
    def mic_color(s): return {"OK":"green","IDL":"dim","HI!":"red"}.get(s,"dim")
    def ble_color(s): return "green" if s=="OK" else "red" if s=="ERR" else "dim"

    def render_dashboard():
        from rich.console import Group
        from rich.columns import Columns as RC
        NL = "\n"
        panels = []
        for num in sorted(handles.keys()):
            st = dev_state[num]; t = Text()
            t.append(f" Slot {num}  ","bold cyan"); t.append(f"{st['port']}  {st['lines']} lines{NL}","dim")
            t.append("-"*22+NL,"dim")
            for name, v in [("PORT A",st["pa1"]),("PORT B",st["pb1"]),("PORT C",st["pc1"])]:
                c = adc_color(v); t.append(f" {name}  ","dim"); t.append(f"{v:>4} ","dim"); t.append(bar(v,4095)+NL,c)
            t.append("-"*22+NL,"dim")
            t.append(" MIC     ","dim"); t.append({"OK":"ACTIVE","IDL":"IDLE  ","HI!":"FAULT "}.get(st["mic"],st["mic"])+NL,mic_color(st["mic"]))
            prox=st["prox"]; c=prox_color(prox)
            t.append(" PROX    ","dim"); t.append(f"{prox:>3} ",c); t.append(bar(prox,255)+NL,c)
            g=st["gest"]; t.append(" GESTURE ","dim"); t.append(g.ljust(6)+NL,"cyan" if g!="NONE" else "dim")
            t.append("-"*22+NL,"dim")
            r,g,b=st["r"],st["g"],st["b"]
            t.append(" RGB     ","dim"); t.append("R:","dim"); t.append(f"{r:>3}","red")
            t.append(" G:","dim"); t.append(f"{g:>3}","green"); t.append(" B:","dim"); t.append(f"{b:>3}{NL}","cyan")
            lum=r+g+b; sw=("bold red" if r>g and r>b else "bold green" if g>r and g>b else "bold cyan" if b>r and b>g else "bold white")
            t.append(" COLOUR  ","dim"); t.append("██████"+NL,sw if lum>10 else "dim")
            t.append("-"*22+NL,"dim"); t.append(" BLE     ","dim"); t.append(st["ble"]+NL,ble_color(st["ble"]))
            if st["err"]: t.append(f" ERR {st['err'][:16]}{NL}","red")
            panels.append(Panel(t,width=28,border_style="cyan" if st["lines"]>0 else "dim",padding=(0,0)))
        rows = []
        row  = []
        for p in panels:
            row.append(p)
            if len(row)==4: rows.append(RC(row,equal=True)); row=[]
        if row: rows.append(RC(row,equal=True))
        ts    = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        title = Text.assemble(("PEECEE Sensor Dashboard  ","bold cyan"),(ts,"dim"),("  [Ctrl+C to exit]","dim"))
        return Group(title,Text(""),*rows)

    linebuf = {num: b"" for num in handles}
    try:
        with Live(console=console, refresh_per_second=8, screen=False) as live:
            while True:
                for num, h in handles.items():
                    try:
                        chunk = h.read(256)
                        if chunk:
                            linebuf[num] += chunk
                            while b"\n" in linebuf[num]:
                                line, linebuf[num] = linebuf[num].split(b"\n",1)
                                decoded = line.decode("utf-8",errors="replace").strip()
                                if decoded: dev_state[num]["raw"]=decoded; parse_line(decoded,dev_state[num])
                    except Exception as e:
                        dev_state[num]["err"] = str(e)[:30]
                live.update(render_dashboard()); time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        for h in handles.values():
            try: h.close()
            except: pass
        console.print("\n  [dim]Dashboard closed.[/]")


# ── Custom Firmware ────────────────────────────────────────────────────────────
def find_firmware_files() -> list:
    files = []
    try:
        for f in Path.cwd().rglob("*"):
            if f.is_file() and f.suffix.lower() in (".bin",".hex"): files.append(f)
    except Exception: pass
    for d in [Path.cwd()/"firmware", Path.cwd()/"bin", Path.cwd()/"build", FIRMWARE_CACHE_DIR]:
        if d.exists():
            for f in d.glob("*"):
                if f.is_file() and f.suffix.lower() in (".bin",".hex") and f not in files:
                    files.append(f)
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)

def action_select_custom_firmware() -> Path | None:
    rule("Select Custom Firmware")
    files = find_firmware_files()
    if not files:
        console.print("  [yellow]No .bin or .hex files found.[/]")
        raw = Prompt.ask("  Enter path manually (Enter to skip)", default="").strip()
        if raw:
            p = Path(raw)
            if p.exists() and p.suffix.lower() in (".bin",".hex"):
                console.print(f"  [green]✓ Selected:[/] {p.absolute()}"); return p
            console.print(f"  [red]✗ Not found or invalid: {p}[/]")
        return None
    console.print(f"  Found {len(files)} firmware file(s):\n")
    t = Table(box=box.SIMPLE, border_style="dim", show_header=True, padding=(0,1))
    t.add_column("#", width=3, style="cyan"); t.add_column("Filename", width=40)
    t.add_column("Type", width=6, style="dim"); t.add_column("Size", width=12, justify="right", style="dim")
    t.add_column("Modified", width=20, style="dim")
    for i, f in enumerate(files, 1):
        ftype = f.suffix.upper()[1:]
        t.add_row(str(i), f.name, Text(ftype, style="cyan" if ftype=="HEX" else "green"),
                  f"{f.stat().st_size/1048576:.2f} MB",
                  datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"))
    console.print(t); console.print()
    selected = files[pick_number("Select firmware file", 1, len(files), default=1) - 1]
    console.print(f"  [green]✓ Selected:[/] {selected.absolute()}"); return selected


# ═══════════════════════════════════════════════════════════════════════════════
#  MAIN MENU
# ═══════════════════════════════════════════════════════════════════════════════

def main_menu(apps: list, cfg: dict):
    app_state      = {"app": None, "image": None, "firmware": None, "custom_fw": None}
    slot_status    = {}
    selected_slots = []

    def status_line():
        parts = []
        if apps: parts.append(Text.assemble(("Apps: ","dim"),(str(len(apps)),"cyan")))
        if app_state["app"]:
            parts.append(Text.assemble(("App: ","dim"),(app_state["app"]["name"],"bold cyan")))
        elif app_state["custom_fw"]:
            parts.append(Text.assemble(("Custom FW: ","dim"),(app_state["custom_fw"].name,"bold yellow")))
        if app_state["firmware"] or app_state["custom_fw"]:
            parts.append(Text.assemble(("FW: ","dim"),("✓","green")))
        det = sum(1 for s in slot_status.values() if s["detected"]) if slot_status else 0
        parts.append(Text.assemble(("Slots: ","dim"),(str(det),"green" if det else "dim")))
        if selected_slots:
            parts.append(Text.assemble(("Selected: ","dim"),(str(len(selected_slots)),"yellow")))
        return Columns(parts, padding=(0,3))

    while True:
        console.clear(); header(); console.print(status_line()); console.print()
        rule("Main Menu")
        options = [
            ("1","Load / Reload Config",   "Fetch app list from remote TOML"),
            ("2","Select Application",     "Browse and choose an app to flash"),
            ("3","Select Firmware Image",  "Choose which image variant to use"),
            ("4","Download Firmware",      "Download selected firmware to cache"),
            ("5","Scan Ports",             "Detect devices + run wchisp probe"),
            ("6","Select Slots",           "Choose which ESP slots to flash"),
            ("7","⚡ FLASH",               "Flash now"),
            ("─","",""),
            ("8","Custom Firmware",        "Select a local .bin/.hex file to flash"),
            ("Q","Quick Flash",            "All steps in one guided flow"),
            ("─","",""),
            ("S","Slot Config",            "Edit USB location → slot mappings"),
            ("E","Settings",               "Baud rate, chip, URLs, behaviour…"),
            ("C","Firmware Cache",         "Manage downloaded firmware files"),
            ("L","Flash Logs",             "View previous flash session logs"),
            ("D","Sensor Dashboard",       "Live per-device sensor monitor"),
            ("─","",""),
            ("X","Exit",""),
        ]
        for key, label, desc in options:
            if key == "─": console.print(f"  [dim]{'─'*50}[/]"); continue
            console.print(Text.assemble(
                "  [",(key,"bold cyan"),("]  ","dim"),
                (label.ljust(26),"white" if key!="X" else "dim"),
                (f"  {desc}","dim"),
            ))
        console.print()
        choice = Prompt.ask("  [cyan]>[/]").strip().upper()

        if choice == "1":
            apps[:] = action_load_config(cfg)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "2":
            a = action_select_app(apps)
            if a:
                app_state.update(app=a, image=None, firmware=None)
                console.print(f"  [green]✓ Selected:[/] {a['name']}")
                if cfg.get("auto_download", True):
                    img = a["images"][-1]; app_state["image"] = img
                    cached = firmware_cache_path(img["url"])
                    if not cached.exists():
                        fw = download_firmware(img["url"])
                        if fw: app_state["firmware"] = fw
                    else:
                        app_state["firmware"] = cached
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "3":
            if not app_state["app"]: console.print("  [yellow]Select an app first (option 2).[/]")
            else:
                img = action_select_image(app_state["app"])
                if img: app_state["image"]=img; app_state["firmware"]=None; console.print(f"  [green]✓ Image:[/] {img['key']}")
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "4":
            if not app_state["image"]: console.print("  [yellow]Select an image first (option 3).[/]")
            else:
                force = Confirm.ask("  Force re-download?", default=False)
                fw = action_download(app_state["image"], force=force)
                if fw: app_state["firmware"] = fw
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "5":
            slot_status = action_scan_ports(cfg)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "6":
            if not slot_status: slot_status = detect_ports(cfg)
            selected_slots = action_select_slots(slot_status)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "7":
            fw = app_state["firmware"] or app_state["custom_fw"]
            if not fw: console.print("  [red]Select/download firmware first (3-4 or 8).[/]")
            elif not slot_status: console.print("  [red]Scan ports first (5).[/]")
            elif not selected_slots: console.print("  [red]Select slots first (6).[/]")
            else: action_flash(slot_status, selected_slots, fw, app_state.get("app"), cfg)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "8":
            fw = action_select_custom_firmware()
            if fw:
                app_state.update(custom_fw=fw, firmware=fw, app=None, image=None)
                console.print(f"  [green]✓ Custom firmware:[/] {fw.name}")
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "Q":
            action_quick_flash(apps, cfg)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "S":
            cfg = action_edit_slots(cfg)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "E":
            cfg = action_edit_settings(cfg)
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "C":
            action_cache_manager()
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "L":
            action_show_logs()
            Prompt.ask("  [dim]Press Enter[/]", default="")
        elif choice == "D":
            action_dashboard(cfg)
        elif choice == "X":
            console.print("\n  [dim]Goodbye.[/]\n"); break
        else:
            console.print("  [dim]Unknown option.[/]"); time.sleep(0.5)


# ═══════════════════════════════════════════════════════════════════════════════
#  ENTRY
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    cfg  = load_config()
    apps = []
    console.clear(); header()

    import serial as _sc
    serial_loc = getattr(_sc, "__file__", "") or ""
    venv_dir   = str(Path(sys.executable).parent.parent).lower()
    if serial_loc and venv_dir not in serial_loc.lower():
        console.print("[bold red]WARNING:[/] Rogue 'serial' module detected!")
        console.print(f"  Found at: [yellow]{serial_loc}[/]")
        console.print("  This is NOT your venv's pyserial — esptool will break.")
        console.print(f"  [bold]Fix:[/] delete [yellow]{Path(serial_loc).parent}[/]\n")

    console.print("  [dim]Loading remote config…[/]")
    apps = action_load_config(cfg)
    if not apps:
        console.print("  [yellow]Could not load remote config. Reload from menu (option 1).[/]")
    console.print()

    try:
        main_menu(apps, cfg)
    except KeyboardInterrupt:
        console.print("\n\n  [dim]Interrupted. Goodbye.[/]\n")
        sys.exit(0)

if __name__ == "__main__":
    main()

