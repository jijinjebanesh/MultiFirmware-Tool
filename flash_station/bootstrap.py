import io
import os
import sys

from rich.console import Console
from rich.traceback import install as install_tb


def check_deps() -> None:
    missing = []
    for pip_name, import_name in [("requests", "requests"), ("pyserial", "serial"), ("rich", "rich")]:
        try:
            __import__(import_name)
        except ImportError:
            missing.append(pip_name)
    if missing:
        print(f"Missing packages: {', '.join(missing)}")
        print(f"Run: pip install {' '.join(missing)}")
        sys.exit(1)


def configure_runtime() -> Console:
    install_tb(show_locals=False)

    if sys.platform == "win32":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
        os.environ["PYTHONUTF8"] = "1"

    return Console(highlight=False)
