"""Start only the locally pinned XM desktop profile from Friday's worker."""
import os
from pathlib import Path
import subprocess
import time

if __package__:
    from .mt5_adapter import Blocked, fingerprint, running_demo
else:
    from mt5_adapter import Blocked, fingerprint, running_demo


def checked_path(config, directory):
    exe = Path(config["terminal"])
    if (not exe.is_absolute() or exe.name.lower() != "terminal64.exe"
            or not exe.is_file() or config["server"] != "XMGlobal-MT5 10"):
        raise Blocked("terminal configuration not verified")
    origins = [p.parent for p in directory.glob("*/origin.txt")
               if Path(p.read_text(encoding="utf-16").strip().rstrip("\0")) == exe.parent]
    if len(origins) != 1:
        raise Blocked("ambiguous terminal profile")
    profile = origins[0] / "config" / "common.ini"
    values = {}
    common = False
    for line in profile.read_text(encoding="utf-16").splitlines():
        if line.strip().startswith("["):
            common = line.strip().lower() == "[common]"
        key, sep, value = line.partition("=")
        key = key.strip().lower()
        if common and sep and key in ("login","server"):
            if key in values:
                raise Blocked("ambiguous saved profile")
            values[key] = value.strip()
    login = values.get("login","")
    if (not login.isascii() or not login.isdecimal() or fingerprint(login)!=config["login_sha256"]
            or values.get("server") != config["server"]):
        raise Blocked("saved terminal account mismatch")
    return exe


def terminal_present():
    result = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",
        "$ErrorActionPreference='Stop'; @(Get-Process | Where-Object ProcessName -eq terminal64).Count"],
        stdin=subprocess.DEVNULL,capture_output=True,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or not result.stdout.strip().isdigit():
        raise Blocked("terminal process check unavailable")
    return int(result.stdout)>0


def launch(exe):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE
    env = {k:v for k,v in os.environ.items()
           if not k.upper().startswith(("FOREX_","FRIDAY_"))}
    return subprocess.Popen([str(exe)],cwd=exe.parent,env=env,startupinfo=startup,
                            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)


def ensure_terminal(config, stop):
    if terminal_present():
        running_demo(config)
        return "already_running"
    exe = checked_path(config,Path(os.environ["APPDATA"])/"MetaQuotes"/"Terminal")
    if stop.is_set() or terminal_present():
        raise Blocked("terminal startup interrupted")
    process = launch(exe)
    deadline = time.monotonic()+40
    while time.monotonic()<deadline and not stop.wait(1):
        if process.poll() is not None:
            break
        try:
            pid = running_demo(config)
        except Blocked:
            continue
        if pid != process.pid:
            raise Blocked("unexpected terminal process")
        return "started"
    raise Blocked("terminal demo session not verified")
