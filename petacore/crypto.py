"""Encrypted projects — protection at the cloud-sync level.

The rule that shapes this module: **nothing encrypted ever appears inside
Petacore.** The local project stays ordinary, readable source code; the
encryption happens on the way to Google Drive and is undone on the way back.
What lands in Drive is unreadable to anyone without the password — including
file and folder names — but the developer never sees an encrypted blob in the
Project page, the editor, or anywhere else in the app.

This is built on rclone's `crypt` backend, which wraps the existing Drive
remote:

    petacore-gdrive:            plain Drive access (used by normal projects)
    petacore-crypt-<slug>:      crypt layer on top of the project's folder

Three password strengths are offered, per the product brief:

    pin4      4-digit PIN
    pin8      8-digit PIN
    password  free-form passphrase, up to 4096 characters
"""

import hashlib
import os
import re
import subprocess
import time

from . import pq
from .config import config

MODES = ("none", "pin4", "pin8", "password")
MAX_PASSWORD_LEN = 4096


class CryptoError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Password rules
# --------------------------------------------------------------------------- #
def validate(mode: str, secret: str):
    """Raise CryptoError when the secret doesn't match the chosen mode."""
    secret = secret or ""
    if mode == "pin4":
        if not (secret.isdigit() and len(secret) == 4):
            raise CryptoError("pin4")
    elif mode == "pin8":
        if not (secret.isdigit() and len(secret) == 8):
            raise CryptoError("pin8")
    elif mode == "password":
        if not (1 <= len(secret) <= MAX_PASSWORD_LEN):
            raise CryptoError("password")
    else:
        raise CryptoError("mode")
    return True


def verifier(secret: str) -> str:
    """A salted hash kept locally so a wrong password can be rejected before
    any transfer starts. The password itself is never written to disk."""
    salt = b"petacore-project-encryption-v1"
    return hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"),
                               salt, 200_000).hex()


def check(secret: str, expected: str) -> bool:
    if not expected:
        return True
    import hmac
    return hmac.compare_digest(verifier(secret), expected)


# --------------------------------------------------------------------------- #
# Project settings
# --------------------------------------------------------------------------- #
def slug(project_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", project_name).strip("-").lower()


def mode_for(project) -> str:
    return (project or {}).get("encrypt_mode") or "none"


def is_encrypted(project) -> bool:
    return mode_for(project) != "none"


def enable(project_path: str, mode: str, secret: str):
    validate(mode, secret)
    config.set_project_field(project_path, "encrypt_mode", mode)
    config.set_project_field(project_path, "encrypt_check", verifier(secret))


def disable(project_path: str):
    config.set_project_field(project_path, "encrypt_mode", "none")
    config.set_project_field(project_path, "encrypt_check", "")


# --------------------------------------------------------------------------- #
# rclone crypt remote
# --------------------------------------------------------------------------- #
def _rclone(args, timeout=120, check_rc=True, env=None, stdin=None):
    try:
        proc = subprocess.run(["rclone"] + args, capture_output=True,
                              text=True, timeout=timeout,
                              env=pq.go_env(env),
                              input=stdin)
    except FileNotFoundError:
        raise CryptoError("rclone-missing")
    except subprocess.TimeoutExpired:
        raise CryptoError("timeout")
    if check_rc and proc.returncode != 0:
        raise CryptoError((proc.stderr or proc.stdout or "rclone failed")
                          .strip()[-300:])
    return proc.stdout


def obscure(secret: str) -> str:
    """rclone stores passwords lightly obfuscated; this is its own encoder.
    The password goes in on standard input — on the command line any user
    of the machine could read it from the process list."""
    return _rclone(["obscure", "-"], timeout=30, stdin=secret).strip()


def crypt_remote(project_name: str) -> str:
    # rclone finds a remote defined in the environment by its upper-cased
    # name, and an environment variable cannot hold a dash.
    return "petacore_crypt_" + slug(project_name).replace("-", "_")


# Where an encrypted upload keeps what it replaced: inside the project's own
# encrypted folder, so the backups are as unreadable as the project. rclone
# allows a backup folder inside the destination only when a filter keeps
# the sync away from it, hence the matching exclude.
CRYPT_BACKUPS = ".petacore-backups"


def _crypt_env(project_name: str, secret: str):
    """The crypt layer for this project, described in the environment of the
    one rclone process that needs it. Nothing is written to rclone.conf and
    nothing appears on a command line; the environment of a process is
    readable by its owner only."""
    from . import gdrive
    name = crypt_remote(project_name).upper()
    env = dict(os.environ)
    env.update({
        f"RCLONE_CONFIG_{name}_TYPE": "crypt",
        f"RCLONE_CONFIG_{name}_REMOTE": gdrive.project_root(project_name),
        f"RCLONE_CONFIG_{name}_PASSWORD": obscure(secret),
        # file *and* directory names are encrypted, so the Drive listing
        # reveals nothing about the project
        f"RCLONE_CONFIG_{name}_FILENAME_ENCRYPTION": "standard",
        f"RCLONE_CONFIG_{name}_DIRECTORY_NAME_ENCRYPTION": "true",
    })
    return env


def forget_crypt_remote(project_name: str):
    """Older versions wrote the crypt layer into rclone.conf for the length
    of a transfer; remove one a crash may have left behind."""
    old = f"petacore-crypt-{slug(project_name)}"
    _rclone(["config", "delete", old], timeout=30, check_rc=False)


def _filters():
    from . import gdrive
    args = ["--exclude", f"/{CRYPT_BACKUPS}/**"]
    for pattern in gdrive.EXCLUDES:
        args += ["--exclude", pattern]
    return args


# --------------------------------------------------------------------------- #
# Encrypted transfer
# --------------------------------------------------------------------------- #
def can_open(project_name: str, secret: str) -> bool:
    """True when the password really decrypts the project on Drive."""
    env = _crypt_env(project_name, secret)
    try:
        _rclone(["lsjson", f"{crypt_remote(project_name)}:",
                 "--max-depth", "1"], timeout=120, env=env)
        return True
    except CryptoError:
        return False


def push(project_path: str, project_name: str, secret: str, progress=None):
    """Upload the project to Drive through the crypt layer.

    The local folder is untouched; only the copy in Drive is encrypted.
    Whatever the upload replaces or removes on Drive is kept, encrypted, in
    the project's own backups folder, and Drive notes that this computer
    sent the latest copy — the same as an ordinary upload.
    """
    from . import gdrive
    gdrive.ensure_folder()
    forget_crypt_remote(project_name)
    remote = crypt_remote(project_name)
    env = _crypt_env(project_name, secret)
    backup = f"{remote}:{CRYPT_BACKUPS}/{gdrive._stamp()} · {gdrive._host()}"
    args = ["sync", project_path, f"{remote}:", "--create-empty-src-dirs",
            "--backup-dir", backup] + _filters()
    if progress is None:
        _rclone(args, timeout=3600, env=env)
    else:
        _stream(args, progress, env=env)
    gdrive._after_transfer(project_path, project_name, sent=True)
    return f"{gdrive.DRIVE_FOLDER}/{project_name}"


def pull(project_path: str, project_name: str, secret: str, progress=None):
    """Download and decrypt into a local folder — what lands on disk is
    plain, readable source, never an encrypted blob. As with an ordinary
    pull, whatever it replaces or removes here goes into this computer's
    backups first, and .git and the other excluded folders stay as they
    are."""
    from . import gdrive
    gdrive.ensure_folder()
    forget_crypt_remote(project_name)
    state = gdrive.remote_state(project_name)
    env = _crypt_env(project_name, secret)
    backup = os.path.join(gdrive._local_backups(project_path),
                          gdrive._stamp())
    os.makedirs(project_path, exist_ok=True)
    args = ["sync", f"{crypt_remote(project_name)}:", project_path,
            "--create-empty-src-dirs", "--backup-dir", backup] + _filters()
    if progress is None:
        _rclone(args, timeout=3600, env=env)
    else:
        _stream(args, progress, env=env)
    if os.path.isdir(backup):
        gdrive._write_sidecar(backup, {
            "kind": "pull", "from": (state or {}).get("host", ""),
            "time": time.time()})
    gdrive._after_transfer(project_path, project_name, sent=False,
                           state=state)
    return state or {}


def _stream(args, progress, env=None):
    args = list(args) + ["--stats", "500ms", "--stats-one-line", "-v"]
    try:
        proc = subprocess.Popen(["rclone"] + args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True,
                                env=pq.go_env(env))
    except FileNotFoundError:
        raise CryptoError("rclone-missing")
    tail = []
    pct = re.compile(r"(\d{1,3})%")
    for line in proc.stderr:
        tail.append(line.strip())
        del tail[:-8]
        m = pct.search(line)
        if m:
            try:
                progress(min(100, int(m.group(1))))
            except Exception:
                pass
    proc.wait(timeout=60)
    if proc.returncode != 0:
        raise CryptoError("\n".join(tail)[-300:] or "rclone failed")
