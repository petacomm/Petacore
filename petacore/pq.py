"""Post-quantum encryption for everything that carries the user's files.

Someone who records a transfer today could open it years from now, once a
quantum computer can undo the key exchange it began with. The ciphers
themselves (AES-256, XSalsa20, ChaCha20) are not the weak spot; the key
exchange is. So every connection should agree on its key with a hybrid such
as X25519MLKEM768: the classical exchange and ML-KEM together, safe as long
as either one holds.

Each road out of Petacore reaches that differently:

  * Python's own TLS (Nextcloud, GitHub's API, VirusTotal) offers it by
    itself from OpenSSL 3.5 on. What was agreed is read from the server's
    answer - see `watch`.
  * rclone (Google Drive) is a Go program, and Go turns the hybrid off for
    programs written before Go 1.24, which the rclone in Debian and Ubuntu
    is. `go_env` turns it back on.
  * git over HTTPS uses GnuTLS on Debian and Ubuntu, built without ML-KEM.
    Nothing Petacore passes to git can change that, so it is said.
  * ssh, scp and rsync are first allowed the hybrids only; the older
    exchange is used when the server knows no other (`remote`, `repo`).

The other side has a say too. When it does not know the hybrid the transfer
still goes, over today's encryption, and `record` lets the window say so.
That was the user's choice: a warning, not a stop.
"""

import os
import socket
import struct
import subprocess
import tempfile
import time

# TLS 1.3 key exchange groups that hold against a quantum computer.
GROUPS = {0x11EB: "SecP256r1MLKEM768", 0x11EC: "X25519MLKEM768",
          0x11ED: "SecP384r1MLKEM1024", 0x0200: "MLKEM512",
          0x0201: "MLKEM768", 0x0202: "MLKEM1024"}
_KEY_SHARE = 51
# A ServerHello with this "random" only asks the client to try again.
_RETRY = bytes.fromhex("cf21ad74e59a6111be1d8c021e65b891"
                       "c2a211167abb8c5e079e09e2c8a8339c")

# What the last connection to each service agreed on: True for post-quantum.
seen = {}
_listeners = []


# --------------------------------------------------------------------------- #
# Keeping count, and saying so
# --------------------------------------------------------------------------- #
def service_of(host: str) -> str:
    """The name the user knows a server by."""
    host = (host or "").lower().rstrip(".")
    for ending, name in (("github.com", "GitHub"),
                         ("googleapis.com", "Google Drive"),
                         ("virustotal.com", "VirusTotal")):
        if host == ending or host.endswith("." + ending):
            return name
    return host


def record(service: str, strong):
    """Note how a connection turned out. None means nobody could tell, and
    then nothing is claimed either way."""
    if not service or strong is None:
        return
    seen[service] = bool(strong)
    if not strong:
        for listener in list(_listeners):
            listener(service)


def listen(listener):
    """`listener(service)` is called, from whatever thread the transfer runs
    on, each time a connection turns out not to be post-quantum."""
    if listener not in _listeners:
        _listeners.append(listener)


def unlisten(listener):
    if listener in _listeners:
        _listeners.remove(listener)


# --------------------------------------------------------------------------- #
# Python's own TLS
# --------------------------------------------------------------------------- #
def _extensions(data: bytes, at: int) -> dict:
    out, end = {}, at + 2 + struct.unpack(">H", data[at:at + 2])[0]
    at += 2
    while at + 4 <= end:
        kind, size = struct.unpack(">HH", data[at:at + 4])
        out[kind] = data[at + 4:at + 4 + size]
        at += 4 + size
    return out


def agreed_group(hello: bytes):
    """The key exchange group in a ServerHello: its number, 0 when there is
    none (TLS 1.2 and older), None when it only asks for another try."""
    if hello[6:38] == _RETRY:
        return None
    at = 38 + 1 + hello[38] + 2 + 1         # session id, cipher, compression
    if at + 2 > len(hello):
        return 0
    share = _extensions(hello, at).get(_KEY_SHARE, b"")
    return struct.unpack(">H", share[:2])[0] if len(share) >= 2 else 0


def watch(ctx, service: str = ""):
    """Have every connection made with this context recorded.

    Python before 3.15 has no call that tells the agreed group, but it can
    show the handshake messages, and the server's first one names it. Only
    that message is looked at. Verification is not touched in any way, and a
    Python without this hook simply records nothing.
    """
    def saw(conn, direction, _version, content, kind, data):
        try:
            if direction != "read" or int(content) != 22 or int(kind) != 2:
                return
            group = agreed_group(bytes(data))
            if group is not None:
                record(service or service_of(conn.server_hostname),
                       group in GROUPS)
        except Exception:            # noqa: BLE001 - never break a transfer
            return
    try:
        ctx._msg_callback = saw
    except (AttributeError, TypeError):
        pass
    return ctx


def urlopen(request, timeout):
    """urllib's urlopen with the same checks as always, and watched."""
    import ssl
    import urllib.request
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return urllib.request.urlopen(request, timeout=timeout,
                                  context=watch(ctx))


# --------------------------------------------------------------------------- #
# rclone and git: programs that make their own connections
# --------------------------------------------------------------------------- #
def go_env(env=None) -> dict:
    """The environment for a Go program, with the hybrid exchange on."""
    env = dict(os.environ if env is None else env)
    kept = [part for part in env.get("GODEBUG", "").split(",")
            if part and not part.startswith("tlsmlkem=")]
    env["GODEBUG"] = ",".join(kept + ["tlsmlkem=1"])
    return env


def _client_groups(conn):
    """The groups a client sent a key for in its ClientHello."""
    def take(count):
        data = b""
        while len(data) < count:
            more = conn.recv(count - len(data))
            if not more:
                raise EOFError
            data += more
        return data
    hello = b""
    while len(hello) < 4 or len(hello) < 4 + int.from_bytes(hello[1:4],
                                                            "big"):
        hello += take(struct.unpack(">H", take(5)[3:])[0])
    at = 38 + 1 + hello[38]                                     # session id
    at += 2 + struct.unpack(">H", hello[at:at + 2])[0]          # ciphers
    at += 1 + hello[at]                                         # compression
    share = _extensions(hello, at).get(_KEY_SHARE, b"")
    groups, at = [], 2
    while at + 4 <= len(share):
        group, size = struct.unpack(">HH", share[at:at + 4])
        groups.append(group)
        at += 4 + size
    return groups


_offers = {}


def offers(tool: str, timeout: float = 6):
    """Does the installed `tool` offer a post-quantum key exchange?

    Asked of the program itself rather than guessed from version numbers:
    it is pointed at a port on this computer, its first message is read, and
    the connection is closed. Nothing leaves the machine. None when the
    program is missing or never called.
    """
    if tool in _offers:
        return _offers[tool]
    result = None
    with socket.create_server(("127.0.0.1", 0)) as server, \
            tempfile.TemporaryDirectory(prefix="petacore-pq-") as empty:
        url = f"https://127.0.0.1:{server.getsockname()[1]}/"
        env = dict(go_env(), NO_PROXY="127.0.0.1", no_proxy="127.0.0.1",
                   GIT_TERMINAL_PROMPT="0")
        command = {
            "rclone": ["rclone", "lsd", ":webdav:", "--webdav-url", url,
                       "--config", os.path.join(empty, "none"),
                       "--retries", "1", "--low-level-retries", "1"],
            "git": ["git", "ls-remote", url + "x.git"]}[tool]
        try:
            proc = subprocess.Popen(command, cwd=empty, env=env,
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            return None
        try:
            server.settimeout(0.2)
            until = time.monotonic() + timeout
            while time.monotonic() < until:
                try:
                    conn, _address = server.accept()
                except socket.timeout:
                    if proc.poll() is not None:
                        break
                    continue
                with conn:
                    conn.settimeout(3)
                    result = any(g in GROUPS for g in _client_groups(conn))
                break
        except (OSError, EOFError, struct.error, IndexError):
            result = None
        finally:
            proc.kill()
            proc.wait()
    if result is not None:
        _offers[tool] = result
    return result


def record_drive():
    """After a Drive transfer. Google's servers take the hybrid, so it comes
    down to whether this computer's rclone offers it."""
    record("Google Drive", offers("rclone"))


def record_git(url: str):
    """After git has talked to an https remote. GitHub's own answer, when
    its API has been called, counts as well: both ends have to agree."""
    from urllib.parse import urlsplit
    parts = urlsplit((url or "").strip())
    if parts.scheme != "https" or not parts.hostname:
        return                          # ssh agrees on its own exchange
    service = service_of(parts.hostname)
    ready = offers("git")
    if ready and service in seen:
        ready = seen[service]
    record(service, ready)


# --------------------------------------------------------------------------- #
# ssh
# --------------------------------------------------------------------------- #
def ssh_refused(message: str) -> bool:
    """Did ssh stop because the server knows none of the exchanges it was
    allowed? That happens before anyone is asked to log in."""
    return "no matching key exchange" in (message or "").lower()
