"""The installation notice: Petacore tells Petacomm, once, that it was
installed.

What is sent — and this is all of it:

    id        a random number made for this purpose only (not the hostname,
              not the hardware, not the machine id used for Drive)
    version   "1.1 Beta 3"
    ui        "gnome" (versions before 1.1 Beta 3 could also send "kde")
    language  the interface language, e.g. "tr"
    os        the distribution and its version, e.g. "Ubuntu 26.04"

No user name, e-mail, project, file or path ever goes with it. To keep
the server's numbers honest it also carries a solved puzzle: Petacore asks
the server for a signed challenge and spends about a second finding a
number whose hash starts with enough zero bits (proof of work). That costs
a real installation nothing, and makes thousands of forged ones expensive. It is sent
over HTTPS, at most once: after a success it never runs again, and after a
few failed tries (offline, server down) it gives up for good. It never
shows an error and never slows Petacore down. It can be turned off in the
first-start wizard and in Settings, and turning it off before it was sent
means it is never sent.
"""

import json
import threading
import urllib.error
import urllib.request
import uuid

from . import __version__

BASE = "https://heartbeat.kotechsoft.com"
ENDPOINT = BASE + "/v1/install"
CHALLENGE = BASE + "/v1/challenge"
MAX_BITS = 24                    # never accept a puzzle harder than this
MAX_TRIES = 3
TIMEOUT = 8


def _os_name():
    """"Ubuntu 26.04" from /etc/os-release — nothing more specific."""
    fields = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                key, _sep, value = line.strip().partition("=")
                fields[key] = value.strip().strip('"')
    except OSError:
        return "Linux"
    name = fields.get("NAME", "Linux")
    version = fields.get("VERSION_ID", "")
    return f"{name} {version}".strip()[:60]


def payload():
    from .config import config
    hid = config.get("heartbeat_id")
    if not hid:
        hid = uuid.uuid4().hex
        config.set("heartbeat_id", hid)
    return {
        "id": hid,
        "version": __version__,
        "ui": "gnome",
        "language": config.get("language") or "en",
        "os": _os_name(),
    }


def due():
    from .config import config
    return (config.get("heartbeat_enabled")
            and not config.get("heartbeat_sent")
            and int(config.get("heartbeat_tries") or 0) < MAX_TRIES
            and not config.get("first_run"))


def _headers():
    return {"User-Agent": "Petacore/" + __version__.replace(" ", "-"),
            "Accept": "application/json"}


def _leading_zero_bits(digest):
    bits = 0
    for byte in digest:
        if byte == 0:
            bits += 8
            continue
        return bits + 8 - byte.bit_length()
    return bits


def solve(challenge, install_id, bits):
    """The smallest nonce whose SHA-256 starts with `bits` zero bits."""
    import hashlib
    prefix = f"{challenge}:{install_id}:".encode()
    nonce = 0
    while True:
        digest = hashlib.sha256(prefix + str(nonce).encode()).digest()
        if _leading_zero_bits(digest) >= bits:
            return str(nonce)
        nonce += 1


def _get_challenge():
    req = urllib.request.Request(CHALLENGE, headers=_headers())
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = json.loads(resp.read(512).decode("utf-8"))
    challenge, bits = str(data["challenge"]), int(data["bits"])
    if not (1 <= bits <= MAX_BITS) or len(challenge) > 200:
        raise ValueError("unexpected challenge")
    return challenge, bits


def send():
    """One attempt. True when the server accepted it."""
    from .config import config
    if not ENDPOINT.startswith("https://"):
        return False
    config.set("heartbeat_tries", int(config.get("heartbeat_tries") or 0) + 1)
    try:
        notice = payload()
        challenge, bits = _get_challenge()
        notice["challenge"] = challenge
        notice["nonce"] = solve(challenge, notice["id"], bits)
        req = urllib.request.Request(
            ENDPOINT, data=json.dumps(notice).encode("utf-8"), method="POST",
            headers=dict(_headers(), **{"Content-Type": "application/json"}))
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            ok = 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        ok = False
    if ok:
        config.set("heartbeat_sent", True)
    return ok


def send_once_in_background():
    """Called when the window opens. Does nothing unless it is due."""
    if not due():
        return
    threading.Thread(target=send, daemon=True).start()
