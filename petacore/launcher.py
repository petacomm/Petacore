"""Starts Petacore and restarts it when a setting needs a fresh window.

There is one interface, the GNOME (GTK4/libadwaita) one; it runs on any
desktop. An older install may still carry ui = kde in its config or --kde
on a desktop shortcut; both are simply ignored, so such a machine
opens the only interface there is instead of failing.
"""

import os
import shutil
import subprocess
import threading
import sys

from .config import config


def pkexec_available() -> bool:
    return shutil.which("pkexec") is not None


def install_packages(packages):
    """Install packages from inside the running app: pkexec pops the
    desktop's normal password prompt, then apt runs with it. Returns
    (success, output) — never raises."""
    if not pkexec_available():
        return False, "pkexec-missing"
    try:
        subprocess.run(["pkexec", "apt-get", "update"],
                       capture_output=True, text=True, timeout=120)
        proc = subprocess.run(
            ["pkexec", "apt-get", "install", "-y"] + packages,
            capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "apt-get failed").strip()
    return True, proc.stdout


def relaunch():
    """Restart Petacore.

    A detached child process is spawned and this one exits. Replacing the
    process in place (os.exec*) is unreliable while GTK still holds a
    display connection — the app could simply close instead of reopening.
    """
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        [package_root] + ([existing] if existing else []))
    # Drop toolkit overrides so the new window starts clean.
    for var in ("GTK_THEME", "GDK_BACKEND"):
        env.pop(var, None)

    log_file = os.path.join(
        os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
        "petacore", "restart.log")
    try:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
    except OSError:
        log_file = os.devnull

    # A single-instance app (GTK's GApplication) would hand the new process straight back to the still-running old one,
    # which then exits immediately — so the restart has to happen *after*
    # this instance is gone. A tiny detached helper waits for that.
    helper = (
        "import os, subprocess, sys, time\n"
        "parent, logfile = int(sys.argv[1]), sys.argv[2]\n"
        "deadline = time.time() + 15\n"
        "while time.time() < deadline:\n"
        "    try:\n"
        "        os.kill(parent, 0)\n"
        "    except OSError:\n"
        "        break\n"
        "    time.sleep(0.15)\n"
        "time.sleep(0.4)\n"
        "log = open(logfile, 'w')\n"
        "subprocess.Popen([sys.executable, '-m', 'petacore.launcher'],\n"
        "                 stdout=log, stderr=log,\n"
        "                 start_new_session=True)\n"
    )

    try:
        subprocess.Popen(
            [sys.executable, "-c", helper, str(os.getpid()), log_file],
            env=env, cwd=package_root, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False

    try:
        from . import sandbox
        sandbox.destroy_all()
    except Exception:
        pass
    threading.Timer(0.3, lambda: os._exit(0)).start()
    return True


def relaunch_current():
    """Restart Petacore, used after a language change so every label is
    rebuilt from scratch."""
    return relaunch()


def main():
    from .main import main as gtk_main
    return gtk_main()


if __name__ == "__main__":
    sys.exit(main())
