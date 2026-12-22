"""Startet alle Vertretungsplan-Prozesse gleichzeitig mit Auto-Restart."""

import subprocess
import shutil
import sys
import signal
import time
from pathlib import Path

SCRIPTS = [
    ("Schedule-Updates",   "schedule_updates.py"),
    ("Schedule-Roles",     "schedule_roles.py"),
    ("Schedule-Admin",     "schedule_admin.py"),
    ("Schedule-Analytics", "schedule_analytics.py"),
]

BASE_DIR = Path(__file__).parent
STARTUP_DELAY = 5  # Sekunden zwischen den Bot-Starts
RESTART_DELAY = 10  # Sekunden warten vor Neustart
MAX_FAST_RESTARTS = 5  # Max Neustarts innerhalb von FAST_WINDOW
FAST_WINDOW = 60  # Sekunden – Zeitfenster für Crash-Loop-Erkennung


def _find_python() -> str:
    """Findet den venv-Python-Interpreter."""
    for name in ("bin/python", "bin/python3", "Scripts/python.exe"):
        venv_python = BASE_DIR / ".venv" / name
        if venv_python.exists():
            return str(venv_python)
    # Fallback: System-Python (python3 bevorzugt auf Ubuntu)
    python3 = shutil.which("python3")
    if python3:
        return python3
    return sys.executable


class ManagedProcess:
    """Verwaltet einen Subprozess mit Auto-Restart-Logik."""

    def __init__(self, name: str, script: str, python: str) -> None:
        self.name = name
        self.script = script
        self.python = python
        self.proc: subprocess.Popen | None = None
        self._restart_times: list[float] = []
        self._restart_at: float | None = None

    def start(self) -> None:
        path = BASE_DIR / self.script
        try:
            self.proc = subprocess.Popen(
                [self.python, str(path)],
                cwd=str(BASE_DIR),
            )
        except OSError as e:
            print(f"[FEHLER] {self.name} konnte nicht starten: {e}")
            self.proc = None
            self._restart_at = time.monotonic() + FAST_WINDOW
            return
        self._restart_at = None
        print(f"[START] {self.name} gestartet (PID {self.proc.pid})")

    def check(self) -> None:
        now = time.monotonic()
        if self._restart_at is not None:
            if now >= self._restart_at:
                self.start()
            return
        if self.proc is None:
            return
        ret = self.proc.poll()
        if ret is None:
            return

        print(f"[WARNUNG] {self.name} beendet (Exit-Code {ret})")

        self._restart_times = [t for t in self._restart_times if now - t < FAST_WINDOW]

        if len(self._restart_times) >= MAX_FAST_RESTARTS:
            print(f"[FEHLER] {self.name} crasht wiederholt – neuer Startversuch in {FAST_WINDOW}s")
            self._restart_at = now + FAST_WINDOW
            return

        self._restart_times.append(now)
        print(f"[RESTART] {self.name} wird in {RESTART_DELAY}s neugestartet...")
        self._restart_at = now + RESTART_DELAY

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            print(f"[STOP] {self.name} beendet")


def main() -> None:
    python = _find_python()
    print(f"[INFO] Verwende Python: {python}\n")

    managed: list[ManagedProcess] = []
    for i, (name, script) in enumerate(SCRIPTS):
        path = BASE_DIR / script
        if not path.exists():
            print(f"[WARNUNG] {script} nicht gefunden, überspringe {name}")
            continue
        mp = ManagedProcess(name, script, python)
        mp.start()
        managed.append(mp)
        if i < len(SCRIPTS) - 1:
            time.sleep(STARTUP_DELAY)
            print()

    if not managed:
        print("[FEHLER] Keine Prozesse gestartet.")
        return

    print(f"\n{'─' * 50}")
    print(f"  {len(managed)} Prozesse laufen. Ctrl+C zum Beenden.")
    print(f"{'─' * 50}\n")

    def shutdown(sig, frame):
        print("\n[STOP] Beende alle Prozesse...")
        for mp in managed:
            mp.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    while True:
        for mp in managed:
            mp.check()
        time.sleep(5)


if __name__ == "__main__":
    main()
