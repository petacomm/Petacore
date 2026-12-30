"""Backups of a project to a Nextcloud server, over WebDAV.

The server this was written for sits behind two locks, and both are always
on. The first is a client certificate: without one the server drops the
connection during the TLS handshake, before a single byte of HTTP is
exchanged, so a missing certificate looks like a cut cable unless someone
tells it apart. The second is the ordinary Nextcloud login, made with an
*app password* — never the account's real password, which would also stop
working the day two-factor sign-in is turned on.

What reaches the server is ciphertext and nothing else. A backup is the
project packed into a tar stream, sealed on this computer with AES-256-GCM
under a key that Argon2id derives from a password only the user knows. The
server holds a file it cannot read; losing that password loses the backups,
and the interface says so where the password is set.

    <folder the user chose>/<project>/2026-12-10 14.51.02.petabak

Three secrets are involved and all three live in the desktop keyring
(`secrets.py`) or nowhere: the app password, the backup password, and the
passphrase that keeps the certificate's private key encrypted on disk. None
of them is ever written to config.json, passed on a command line, put into
an exception or printed. Errors leave this module as short codes
(`NextcloudError("quota")`) that the pages turn into sentences.

Server certificates are always verified against the system's trust store,
with the host name checked, over TLS 1.2 or 1.3. There is deliberately no
switch to turn that off: a backup that can be redirected to whoever answers
is worse than no backup.

Nothing is destroyed here either. A restore keeps every file it overwrites
in the same local backup folder a Drive pull uses, a new certificate moves
the old one aside instead of deleting it, and the only backups ever removed
from the server are the ones beyond the limit the user set themselves.
"""

import base64
import datetime
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import struct
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET

from . import pq, secrets
from .config import DATA_DIR, config

DEFAULT_SERVER = "https://dataops.kotechsoft.com"

STORE = os.path.join(DATA_DIR, "nextcloud")
KEY_FILE = os.path.join(STORE, "client.key")
CERT_FILE = os.path.join(STORE, "client.crt")
# A request waiting for the administrator to sign it. Kept apart from the
# working pair, so asking for a new certificate never breaks the old one
# before the new one has arrived.
NEW_KEY_FILE = os.path.join(STORE, "request.key")
CSR_FILE = os.path.join(STORE, "request.csr")
# Certificates and keys that were replaced, each in a dated folder. Still
# encrypted, never sent anywhere — kept only because nothing is thrown away.
OLD = os.path.join(STORE, "replaced")
# A sealed backup waits here until the server has all of it, so an upload
# that was cut short can carry on with the very same bytes.
OUTBOX = os.path.join(STORE, "outbox")
INBOX = os.path.join(STORE, "inbox")

SECRET_APP = "nc_app_password"
SECRET_KEY = "nc_key_pass"
SECRET_BACKUP = "nc_backup_password"

# Nextcloud's chunked upload (v2) takes pieces between 5 MB and 5 GB, the
# last one excepted. 20 MB is small enough that an interruption costs
# seconds, large enough that the per-chunk overhead does not show.
CHUNK = 20 * 1024 * 1024
# A file this size or smaller goes up in a single PUT.
SINGLE = CHUNK
TIMEOUT = 60
# Putting a few gigabytes back together on the server is not instant.
ASSEMBLE_TIMEOUT = 900

SUFFIX = ".petabak"
_IDENT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}$")
MAX_FOLDER = 200

# The sealed format. A fixed header, then the plaintext in 1 MiB segments,
# each sealed on its own with AES-256-GCM. The nonce is a random prefix plus
# the segment's number, and every segment's associated data carries the
# header, its number and whether it is the last — so segments cannot be
# swapped, dropped, reordered or cut off at the end without the open failing.
MAGIC = b"PCNCBAK1"
SEGMENT = 1024 * 1024
TAG = 16
# Argon2id: three passes over 64 MiB, four lanes — a second or less here,
# expensive enough per guess that the password is the real protection.
ARGON = (3, 64 * 1024, 4)
_HEADER = struct.Struct(">IIII")
HEADER_LEN = len(MAGIC) + _HEADER.size + 16 + 8

# What a backup leaves out: build noise that is recreated anyway, Petacore's
# own working folders, and anything that holds a credential. Credentials
# never leave the computer, encrypted or not (see debbuild.SECRET_PATTERNS).
SKIP_DIRS = {".git", ".petacore", "__pycache__", "node_modules", ".venv",
             ".petacore-backups"}


class NextcloudError(Exception):
    """A failure with a short code, never with a secret in it."""


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def device() -> str:
    """This computer's name, as it appears in the certificate request and
    the default backup folder."""
    name = (config.get("nc_device") or "").strip()
    if name:
        return name
    from .gdrive import _host
    return _host()


def check_server(url: str) -> str:
    """An https:// address and nothing else: no user name, no password, no
    query. Returns it without a trailing slash."""
    url = (url or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username
            or parts.password or parts.query or parts.fragment
            or any(c in url for c in "\r\n\t ")):
        raise NextcloudError("bad-server")
    return url


def check_folder(folder: str) -> list:
    """The backup folder as path segments. A segment may be any name the
    user likes, but never "." or "..", never a control character, and the
    whole path stays under the user's own files."""
    text = (folder or "").replace("\\", "/")
    if len(text) > MAX_FOLDER:
        raise NextcloudError("bad-folder")
    segments = [s.strip() for s in text.split("/") if s.strip()]
    for segment in segments:
        if segment in (".", "..") or any(ord(c) < 32 or ord(c) == 127
                                         for c in segment):
            raise NextcloudError("bad-folder")
    if not segments:
        raise NextcloudError("bad-folder")
    return segments


ROOT_FOLDER = "Petacomm Petacore"
# Petacore's own corner inside the folder, as on Drive: never a project.
SYSTEM_FOLDER = ".petacore"
# The encrypted dated backups, next to the live copies they were made from.
SEALED_FOLDER = "encrypted"


def folder() -> str:
    """The one folder in the user's Nextcloud that holds everything of
    Petacore's, as the user sees it: "Petacomm Petacore"."""
    chosen = (config.get("nc_folder") or "").strip().strip("/")
    return chosen or ROOT_FOLDER


def check_project(name: str) -> str:
    from . import gdrive
    try:
        return gdrive.check_name(name)
    except gdrive.DriveError:
        raise NextcloudError("bad-name")


def _safe_id(ident: str) -> str:
    if not isinstance(ident, str) or not _IDENT.match(ident):
        raise NextcloudError("bad-id")
    return ident


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H.%M.%S")


def _ident_time(ident: str) -> float:
    try:
        return datetime.datetime.strptime(
            ident, "%Y-%m-%d %H.%M.%S").timestamp()
    except ValueError:
        return 0.0


# --------------------------------------------------------------------------- #
# Secrets — the keyring or nowhere
# --------------------------------------------------------------------------- #
def _keep_secret(key: str, value: str):
    """Put a secret in the keyring, or refuse. There is no fallback file:
    a client key's passphrase or an app password written to disk in the
    clear would undo the point of having them."""
    if not secrets.available():
        raise NextcloudError("no-keyring")
    if not secrets.store(key, value):
        raise NextcloudError("no-keyring")


def _secret(key: str) -> str:
    return secrets.retrieve(key) or ""


def _key_passphrase(create=False) -> bytes:
    value = _secret(SECRET_KEY)
    if not value and create:
        value = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        _keep_secret(SECRET_KEY, value)
    if not value:
        raise NextcloudError("no-keyring")
    return value.encode("ascii")


# --------------------------------------------------------------------------- #
# The client certificate
# --------------------------------------------------------------------------- #
def _private(path: str, data: bytes):
    """Write a file only its owner can read, from the very first byte."""
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    try:
        os.chmod(STORE, 0o700)
    except OSError:
        pass
    tmp = path + ".tmp"
    handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _seal_key(key) -> bytes:
    """The private key as PEM, encrypted with the keyring's passphrase.
    The unencrypted form exists only in memory."""
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(_key_passphrase(create=True)))


def _public(key) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo)


def create_request(name: str = "") -> str:
    """Make a new key on this computer and a certificate request for it.

    The key is ECDSA P-256 and never leaves this machine: it is written
    encrypted, owner-only, and the passphrase that opens it is in the
    keyring. What the administrator receives is the request (CSR), which
    holds only the public half. Returns the request as PEM text.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    common = re.sub(r"[^\w .@-]+", "", (name or device()).strip())[:60]
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([
               x509.NameAttribute(NameOID.COMMON_NAME,
                                  common or "petacore")]))
           .sign(key, hashes.SHA256()))
    from cryptography.hazmat.primitives import serialization
    pem = csr.public_bytes(serialization.Encoding.PEM)
    _private(NEW_KEY_FILE, _seal_key(key))
    _private(CSR_FILE, pem)
    return pem.decode("ascii")


def request_pem() -> str:
    try:
        with open(CSR_FILE, encoding="ascii") as f:
            return f.read()
    except OSError:
        return ""


def save_request(dest: str) -> str:
    """Copy the waiting request to a file the user picked, to send on."""
    pem = request_pem()
    if not pem:
        raise NextcloudError("no-request")
    with open(dest, "w", encoding="ascii") as f:
        f.write(pem)
    return dest


def _load_certs(data: bytes):
    from cryptography import x509
    try:
        if b"-----BEGIN" in data:
            return x509.load_pem_x509_certificates(data)
        return [x509.load_der_x509_certificate(data)]
    except ValueError:
        raise NextcloudError("cert-bad")


def _load_key(path: str, password: str = ""):
    from cryptography.hazmat.primitives import serialization
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        raise NextcloudError("cert-bad")
    secret = password.encode("utf-8") if password else None
    try:
        if b"-----BEGIN" in data:
            return serialization.load_pem_private_key(data, secret)
        return serialization.load_der_private_key(data, secret)
    except TypeError:
        # encrypted and no password given, or a password for a plain key
        raise NextcloudError("key-password")
    except ValueError:
        raise NextcloudError("key-password" if secret else "cert-bad")


def _install(key, certs):
    """Make this key and certificate the working pair, moving any earlier
    pair aside first."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    if not certs:
        raise NextcloudError("cert-bad")
    if not isinstance(key, (ec.EllipticCurvePrivateKey, rsa.RSAPrivateKey)):
        raise NextcloudError("cert-bad")
    if _public(certs[0]) != _public(key):
        raise NextcloudError("cert-mismatch")
    sealed = _seal_key(key)
    if os.path.exists(CERT_FILE) or os.path.exists(KEY_FILE):
        # Its own folder every time, even twice in one second: moving a
        # pair onto an earlier one would silently replace it.
        aside = os.path.join(OLD, _stamp())
        n = 1
        while os.path.exists(aside):
            n += 1
            aside = os.path.join(OLD, f"{_stamp()} ({n})")
        os.makedirs(aside, mode=0o700)
        for path in (CERT_FILE, KEY_FILE):
            if os.path.exists(path):
                shutil.move(path, os.path.join(aside, os.path.basename(path)))
    chain = b"".join(c.public_bytes(serialization.Encoding.PEM)
                     for c in certs)
    _private(KEY_FILE, sealed)
    _private(CERT_FILE, chain)


def import_certificate(cert_path: str, key_path: str = "",
                       key_password: str = ""):
    """Take in a signed certificate.

    Without a key file it must be the answer to this computer's own
    request, and is paired with the key made for it. With one, the key is
    read (with its password, if it has one) and kept encrypted like a key
    made here. The password is used once and not kept.
    """
    try:
        with open(cert_path, "rb") as f:
            certs = _load_certs(f.read())
    except OSError:
        raise NextcloudError("cert-bad")
    if key_path:
        key = _load_key(key_path, key_password)
    else:
        if not os.path.exists(NEW_KEY_FILE):
            raise NextcloudError("no-request")
        key = _load_key(NEW_KEY_FILE, _key_passphrase().decode("ascii"))
    _install(key, certs)
    if not key_path:
        # the request is answered; the key now lives on as KEY_FILE
        for path in (NEW_KEY_FILE, CSR_FILE):
            try:
                os.remove(path)
            except OSError:
                pass
    return certificate_info()


def import_p12(path: str, password: str = ""):
    """Take in a PKCS#12 bundle (.p12 / .pfx): key, certificate and any
    chain, opened with the password the administrator gave."""
    from cryptography.hazmat.primitives.serialization import pkcs12
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        raise NextcloudError("cert-bad")
    import warnings
    try:
        # Browsers' own stores (NSS: Firefox, Chromium, Brave) export BER
        # rather than DER; cryptography reads it and says so on stderr,
        # which means nothing to the user.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            key, cert, extra = pkcs12.load_key_and_certificates(
                data, password.encode("utf-8") if password else None)
    except (ValueError, TypeError):
        raise NextcloudError("p12-password")
    if key is None or cert is None:
        raise NextcloudError("cert-bad")
    _install(key, [cert] + list(extra or []))
    return certificate_info()


def certificate_info() -> dict:
    """What the page shows about the certificate.

    state: "none" (nothing yet), "pending" (a request is waiting for its
    certificate) or "ready". A ready certificate can still have a request
    waiting next to it — that is the renewal case.
    """
    info = {"state": "none", "subject": "", "expires": 0, "expired": False,
            "pending": os.path.exists(NEW_KEY_FILE)
            and os.path.exists(CSR_FILE)}
    if os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE):
        try:
            with open(CERT_FILE, "rb") as f:
                cert = _load_certs(f.read())[0]
            from cryptography.x509.oid import NameOID
            names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            info["subject"] = names[0].value if names else ""
            until = cert.not_valid_after_utc.timestamp()
            info["expires"] = until
            info["expired"] = until < time.time()
            info["state"] = "ready"
        except (OSError, NextcloudError, ValueError):
            info["state"] = "none"
    elif info["pending"]:
        info["state"] = "pending"
    return info


def tls_context(client_cert: bool = True) -> ssl.SSLContext:
    """The one way this module opens a connection.

    The server is verified against the system's trust store and its name is
    checked; only TLS 1.2 and 1.3 are offered. Nothing in Petacore can
    loosen that — there is no setting that skips the check.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
    if client_cert:
        if not (os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)):
            raise NextcloudError("no-cert")
        passphrase = _key_passphrase()
        try:
            ctx.load_cert_chain(CERT_FILE, KEY_FILE,
                                password=lambda: passphrase)
        except (ssl.SSLError, OSError):
            raise NextcloudError("cert-bad")
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return pq.watch(ctx, "Nextcloud")


# --------------------------------------------------------------------------- #
# The account
# --------------------------------------------------------------------------- #
def account() -> dict:
    return {"server": config.get("nc_server") or DEFAULT_SERVER,
            "user": config.get("nc_user") or "",
            "signed_in": bool(config.get("nc_user") and _secret(SECRET_APP))}


def save_account(server: str, user: str, app_password: str):
    """Keep the sign-in. The app password goes to the keyring, the address
    and the user name to the settings file."""
    server = check_server(server)
    user = (user or "").strip()
    if not user or any(c in user for c in "/\\:\r\n") or not app_password:
        raise NextcloudError("no-account")
    _keep_secret(SECRET_APP, app_password)
    config.set("nc_server", server)
    config.set("nc_user", user)


def sign_out():
    secrets.clear(SECRET_APP)
    config.set("nc_user", "")


def has_backup_password() -> bool:
    return bool(_secret(SECRET_BACKUP))


def set_backup_password(password: str):
    if not password:
        raise NextcloudError("no-password")
    _keep_secret(SECRET_BACKUP, password)


# --------------------------------------------------------------------------- #
# Talking to the server
# --------------------------------------------------------------------------- #
# Things that go wrong before the server has said anything at all. When the
# TCP connection was made and then dropped like this, the server has looked
# at the client certificate and refused it — that is how this server says
# no. Everything that stops the connection from being made at all is the
# network's doing, and is reported as such.
_DROPS = (ssl.SSLError, ConnectionResetError, ConnectionAbortedError,
          BrokenPipeError, http.client.RemoteDisconnected,
          http.client.BadStatusLine, EOFError)
_TLS_VERSION = ("WRONG_VERSION_NUMBER", "UNSUPPORTED_PROTOCOL",
                "PROTOCOL_VERSION", "NO_PROTOCOLS_AVAILABLE")

_STATUS = {401: "auth", 403: "forbidden", 404: "not-found", 423: "locked",
           507: "quota", 495: "client-cert", 496: "client-cert"}


def _status_error(status: int, body: bytes = b"") -> NextcloudError:
    code = _STATUS.get(status)
    if code:
        return NextcloudError(code)
    if status == 400 and b"SSL certificate" in body[:2000]:
        # nginx's own page when it is set to ask rather than to drop
        return NextcloudError("client-cert")
    if status >= 500:
        return NextcloudError("server")
    return NextcloudError("protocol")


class _Body:
    """A slice of a file, read in blocks by http.client, counted as it goes."""

    def __init__(self, handle, offset, length, counted=None):
        self.handle = handle
        self.left = length
        self.counted = counted
        handle.seek(offset)

    def read(self, size=65536):
        if self.left <= 0:
            return b""
        data = self.handle.read(min(size, self.left, 1 << 20))
        self.left -= len(data)
        if self.counted is not None:
            self.counted(len(data))
        return data


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body


class Client:
    """One account on one server. Holds the app password in memory only,
    and says nothing about it when printed."""

    def __init__(self, server=None, user=None, app_password=None,
                 timeout=TIMEOUT, client_cert=True):
        acct = account()
        self.server = check_server(server or acct["server"])
        parts = urllib.parse.urlsplit(self.server)
        self.host = parts.hostname
        self.port = parts.port or 443
        self.prefix = parts.path.rstrip("/")
        self.user = user if user is not None else acct["user"]
        self._password = (app_password if app_password is not None
                          else _secret(SECRET_APP))
        self.timeout = timeout
        self._ctx = tls_context(client_cert)
        # Set once the server has answered anything at all: from then on
        # the certificate is known to be good, and a dropped connection is
        # the network's doing rather than a refusal.
        self.proved = False

    def __repr__(self):
        return f"<nextcloud.Client {self.host}>"

    # -- addresses ------------------------------------------------------------
    def _origin(self):
        port = "" if self.port == 443 else f":{self.port}"
        return f"https://{self.host}{port}"

    def files_path(self, segments=()):
        if not self.user:
            raise NextcloudError("no-account")
        parts = ["remote.php", "dav", "files", self.user] + list(segments)
        return self.prefix + "/" + "/".join(
            urllib.parse.quote(p, safe="") for p in parts)

    def uploads_path(self, upload_id, name=""):
        parts = ["remote.php", "dav", "uploads", self.user, upload_id]
        if name:
            parts.append(name)
        return self.prefix + "/" + "/".join(
            urllib.parse.quote(p, safe="") for p in parts)

    def absolute(self, path):
        return self._origin() + path

    # -- one exchange ---------------------------------------------------------
    def request(self, method, path, body=None, headers=None, auth=True,
                timeout=None, sink=None, counted=None, length=None):
        """Send one request on a fresh connection and return the answer.

        `sink`, when given, is called with the status and the headers and
        may return a file to stream the body into rather than keep it in
        memory — so the caller decides, from what the server actually
        answered, whether to append to a partial download or start over. Failures leave as NextcloudError with a short code;
        the underlying exception's text, which might quote a header, is
        never carried along.
        """
        head = {"User-Agent": f"Petacore ({device()})",
                "OCS-APIRequest": "true"}
        if auth:
            if not (self.user and self._password):
                raise NextcloudError("no-account")
            token = base64.b64encode(
                f"{self.user}:{self._password}".encode("utf-8")).decode()
            head["Authorization"] = "Basic " + token
        head.update(headers or {})
        if length is not None:
            head["Content-Length"] = str(length)
        elif isinstance(body, (bytes, bytearray)):
            head["Content-Length"] = str(len(body))
        elif body is None and method in ("PUT", "POST", "PROPFIND", "MKCOL",
                                         "MOVE", "DELETE"):
            head["Content-Length"] = "0"
        stage = "connect"
        conn = None
        try:
            raw = socket.create_connection((self.host, self.port),
                                           timeout=timeout or self.timeout)
            stage = "handshake"
            sock = self._ctx.wrap_socket(raw, server_hostname=self.host)
            stage = "exchange"
            conn = http.client.HTTPSConnection(
                self.host, self.port, context=self._ctx,
                timeout=timeout or self.timeout)
            conn.sock = sock
            conn.request(method, path, body=body, headers=head)
            reply = conn.getresponse()
            self.proved = True
            stage = "body"
            headers = {k.lower(): v for k, v in reply.getheaders()}
            target = sink(reply.status, headers) if sink is not None else None
            if target is not None:
                with target:
                    while True:
                        block = reply.read(1 << 16)
                        if not block:
                            break
                        target.write(block)
                        if counted is not None:
                            counted(len(block))
                data = b""
            else:
                data = reply.read(64 * 1024 * 1024)
            return Response(reply.status, headers, data)
        except ssl.SSLCertVerificationError:
            raise NextcloudError("server-cert") from None
        except socket.gaierror:
            raise NextcloudError("unreachable") from None
        except (socket.timeout, TimeoutError):
            raise NextcloudError("unreachable" if stage == "connect"
                                 else "timeout") from None
        except _DROPS as error:
            if stage == "connect":
                raise NextcloudError("unreachable") from None
            if isinstance(error, ssl.SSLError) and any(
                    word in str(getattr(error, "reason", "") or "")
                    for word in _TLS_VERSION):
                raise NextcloudError("tls") from None
            if not self.proved and stage != "body":
                raise NextcloudError("client-cert") from None
            raise NextcloudError("interrupted") from None
        except OSError:
            if stage == "connect":
                raise NextcloudError("unreachable") from None
            raise NextcloudError("client-cert" if not self.proved
                                 else "interrupted") from None
        except http.client.HTTPException:
            # a reply cut off half-way (IncompleteRead and the like)
            raise NextcloudError("interrupted") from None
        finally:
            if conn is not None:
                conn.close()

    def call(self, method, path, expect, **kw):
        reply = self.request(method, path, **kw)
        if reply.status not in expect:
            raise _status_error(reply.status, reply.body)
        return reply

    # -- WebDAV ---------------------------------------------------------------
    _PROPS = (b'<?xml version="1.0"?>'
              b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
              b'<d:prop><d:getcontentlength/><d:getlastmodified/>'
              b'<d:resourcetype/><oc:checksums/><d:quota-used-bytes/>'
              b'<d:quota-available-bytes/></d:prop></d:propfind>')

    def propfind(self, path, depth=1):
        """The entries at a path, the path itself first."""
        reply = self.call("PROPFIND", path, (207,), body=self._PROPS,
                          headers={"Depth": str(depth),
                                   "Content-Type": "application/xml"})
        return _multistatus(reply.body)

    def mkcol(self, segments):
        """Make every missing folder along the way; one that is already
        there is left as it is."""
        for n in range(1, len(segments) + 1):
            reply = self.request("MKCOL", self.files_path(segments[:n]))
            if reply.status not in (201, 405):
                raise _status_error(reply.status, reply.body)

    def quota(self):
        root = self.propfind(self.files_path(), depth=0)[0]
        return {"used": root.get("used"), "free": root.get("free")}

    def delete(self, path):
        self.call("DELETE", path, (200, 204, 404))


def _multistatus(body: bytes):
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise NextcloudError("protocol")
    entries = []
    for resp in root.findall("{DAV:}response"):
        href = urllib.parse.unquote(resp.findtext("{DAV:}href") or "")
        entry = {"href": href, "name": href.rstrip("/").rsplit("/", 1)[-1],
                 "dir": False, "size": 0, "checksums": "", "used": None,
                 "free": None}
        for stat in resp.findall("{DAV:}propstat"):
            if " 200 " not in (stat.findtext("{DAV:}status") or "") + " ":
                continue
            prop = stat.find("{DAV:}prop")
            if prop is None:
                continue
            kind = prop.find("{DAV:}resourcetype")
            if kind is not None and kind.find("{DAV:}collection") is not None:
                entry["dir"] = True
            for tag, field in (("{DAV:}getcontentlength", "size"),
                               ("{DAV:}quota-used-bytes", "used"),
                               ("{DAV:}quota-available-bytes", "free")):
                text = prop.findtext(tag)
                if text and text.strip().lstrip("-").isdigit():
                    entry[field] = int(text)
            sums = prop.find("{http://owncloud.org/ns}checksums")
            if sums is not None:
                entry["checksums"] = " ".join(
                    (c.text or "") for c in sums.iter() if c.text).strip()
        entries.append(entry)
    return entries


def test_connection(server=None, user=None, app_password=None) -> dict:
    """What the user's own curl test does: a PROPFIND of their files with
    the certificate and the app password. Returns the quota when it works."""
    client = Client(server, user, app_password)
    entries = client.propfind(client.files_path(), depth=1)
    root = entries[0] if entries else {}
    return {"used": root.get("used"), "free": root.get("free")}


# --------------------------------------------------------------------------- #
# Login Flow v2 — getting an app password without typing one
# --------------------------------------------------------------------------- #
class LoginFlow:
    def __init__(self, login, endpoint, token):
        self.login = login
        self.endpoint = endpoint
        self._token = token

    def __repr__(self):
        return "<nextcloud.LoginFlow>"


def _same_host(url: str, server: str) -> bool:
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(server)
    return (a.scheme == "https" and a.hostname == b.hostname
            and (a.port or 443) == (b.port or 443))


def login_flow_start(server=None) -> LoginFlow:
    """Ask the server for a sign-in page. The user approves Petacore there,
    in their browser, and the server hands over an app password for it.

    Both addresses the server answers with must be on the server's own
    host: a reply that sends the browser, or the poll, anywhere else is
    refused.
    """
    client = Client(server, user="", app_password="")
    reply = client.call("POST", client.prefix + "/index.php/login/v2",
                        (200,), auth=False)
    try:
        data = json.loads(reply.body)
        login = data["login"]
        endpoint = data["poll"]["endpoint"]
        token = data["poll"]["token"]
    except (ValueError, KeyError, TypeError):
        raise NextcloudError("protocol")
    if not (_same_host(login, client.server)
            and _same_host(endpoint, client.server)):
        raise NextcloudError("login-host")
    return LoginFlow(login, endpoint, token)


def login_flow_poll(flow: LoginFlow, server=None):
    """None while the user has not approved yet; the user name and app
    password once they have — which are then saved, never shown."""
    client = Client(server, user="", app_password="")
    path = urllib.parse.urlsplit(flow.endpoint).path
    body = urllib.parse.urlencode({"token": flow._token}).encode("ascii")
    reply = client.request("POST", path, body=body, auth=False, headers={
        "Content-Type": "application/x-www-form-urlencoded"})
    if reply.status == 404:
        return None
    if reply.status != 200:
        raise _status_error(reply.status, reply.body)
    try:
        data = json.loads(reply.body)
        user, password = data["loginName"], data["appPassword"]
    except (ValueError, KeyError, TypeError):
        raise NextcloudError("protocol")
    save_account(server or client.server, user, password)
    return user


# --------------------------------------------------------------------------- #
# Sealing: AES-256-GCM under an Argon2id key
# --------------------------------------------------------------------------- #
def _derive(password: str, salt: bytes, params) -> bytes:
    try:
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    except ImportError:
        # python3-cryptography before 44 has no Argon2id; a weaker key
        # derivation in its place would quietly weaken every backup.
        raise NextcloudError("crypto-missing") from None
    iterations, memory, lanes = params
    return Argon2id(salt=salt, length=32, iterations=iterations,
                    lanes=lanes, memory_cost=memory).derive(
                        password.encode("utf-8"))


class SealWriter:
    """A file-like object: what is written to it reaches `out` sealed."""

    def __init__(self, out, password, params=ARGON):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if not password:
            raise NextcloudError("no-password")
        salt, self.prefix = os.urandom(16), os.urandom(8)
        self.header = (MAGIC + _HEADER.pack(*params, SEGMENT) + salt
                       + self.prefix)
        self.aead = AESGCM(_derive(password, salt, params))
        self.out = out
        self.buffer = bytearray()
        self.counter = 0
        self.written = 0
        self.sha1 = hashlib.sha1()
        self._emit(self.header)

    def _emit(self, data):
        self.out.write(data)
        self.sha1.update(data)
        self.written += len(data)

    def _seal(self, block, final):
        nonce = self.prefix + struct.pack(">I", self.counter)
        aad = self.header + struct.pack(">IB", self.counter, int(final))
        self._emit(self.aead.encrypt(nonce, bytes(block), aad))
        self.counter += 1

    def write(self, data):
        self.buffer += data
        # Always hold one full segment back: whether it is the last one is
        # only known once more data arrives or the writer is closed.
        while len(self.buffer) > SEGMENT:
            self._seal(self.buffer[:SEGMENT], False)
            del self.buffer[:SEGMENT]
        return len(data)

    def close(self):
        self._seal(self.buffer, True)
        self.buffer = bytearray()

    def flush(self):
        pass


class OpenReader:
    """The other direction: read the plaintext of a sealed stream."""

    def __init__(self, src, password):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.src = src
        self.header = src.read(HEADER_LEN)
        if len(self.header) != HEADER_LEN or not self.header.startswith(MAGIC):
            raise NextcloudError("corrupt")
        iterations, memory, lanes, segment = _HEADER.unpack(
            self.header[len(MAGIC):len(MAGIC) + _HEADER.size])
        # The header came from the server: refuse anything that would make
        # opening it a way to exhaust this computer.
        if not (1 <= iterations <= 16 and 8 * lanes <= memory <= 1 << 20
                and 1 <= lanes <= 16 and 1024 <= segment <= 16 << 20):
            raise NextcloudError("corrupt")
        salt = self.header[len(MAGIC) + _HEADER.size:][:16]
        self.prefix = self.header[-8:]
        self.segment = segment
        self.aead = AESGCM(_derive(password, salt, (iterations, memory,
                                                    lanes)))
        self.counter = 0
        self.pending = src.read(segment + TAG)
        self.plain = b""
        self.done = False

    def _next(self):
        from cryptography.exceptions import InvalidTag
        block = self.pending
        self.pending = self.src.read(self.segment + TAG)
        final = not self.pending
        nonce = self.prefix + struct.pack(">I", self.counter)
        aad = self.header + struct.pack(">IB", self.counter, int(final))
        try:
            plain = self.aead.decrypt(nonce, block, aad)
        except InvalidTag:
            raise NextcloudError("bad-password" if self.counter == 0
                                 else "corrupt") from None
        except ValueError:
            raise NextcloudError("corrupt") from None
        self.counter += 1
        self.done = final
        return plain

    def read(self, size=-1):
        while not self.done and (size < 0 or len(self.plain) < size):
            self.plain += self._next()
        if size < 0:
            size = len(self.plain)
        data, self.plain = self.plain[:size], self.plain[size:]
        return data


def seal_file(src, dst, password):
    """Seal one file (used by the tests and by nothing that keeps a
    plaintext copy)."""
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        writer = SealWriter(fout, password)
        shutil.copyfileobj(fin, writer, SEGMENT)
        writer.close()


def open_file(src, dst, password):
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        shutil.copyfileobj(OpenReader(fin, password), fout, SEGMENT)


# --------------------------------------------------------------------------- #
# Packing a project
# --------------------------------------------------------------------------- #
def _credential(name: str) -> bool:
    import fnmatch
    from .debbuild import SECRET_ALLOW, SECRET_PATTERNS
    return name not in SECRET_ALLOW and any(
        fnmatch.fnmatch(name, pattern) for pattern in SECRET_PATTERNS)


def _walk(project_path: str):
    """Every file a backup takes, and the credential files it leaves out."""
    take, left = [], []
    for base, dirs, files in os.walk(project_path):
        kept = []
        for d in sorted(dirs):
            if d in SKIP_DIRS or os.path.islink(os.path.join(base, d)):
                continue
            if d == "target" and os.path.isfile(
                    os.path.join(base, "Cargo.toml")):
                # Rust's build output: rebuilt by cargo, and often tens of
                # gigabytes — sending it would fill the server for nothing.
                # Only beside a Cargo.toml, so a folder of the user's own
                # that happens to be called "target" still goes.
                continue
            if _credential(d):
                left.append(os.path.relpath(os.path.join(base, d),
                                            project_path))
                continue
            kept.append(d)
        dirs[:] = kept
        for name in sorted(files):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, project_path)
            if _credential(name):
                left.append(rel)
            elif os.path.isfile(full) and not os.path.islink(full):
                take.append(rel)
    return take, left


def measure(project_path: str) -> dict:
    take, left = _walk(project_path)
    size = 0
    for rel in take:
        try:
            size += os.path.getsize(os.path.join(project_path, rel))
        except OSError:
            pass
    return {"files": len(take), "bytes": size, "left_out": left}


def _pack(project_path: str, password: str, dest: str, progress=None):
    """Seal the project straight into `dest`. The tar stream goes through
    the sealer as it is produced — no plaintext copy ever touches the disk.
    """
    take, left = _walk(project_path)
    if not take:
        raise NextcloudError("empty")
    total = sum(os.path.getsize(os.path.join(project_path, r))
                for r in take) or 1
    done = [0]
    handle = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "wb") as out:
        writer = SealWriter(out, password)
        with tarfile.open(fileobj=writer, mode="w|gz") as tar:
            for rel in take:
                full = os.path.join(project_path, rel)
                try:
                    tar.add(full, arcname=rel, recursive=False)
                    done[0] += os.path.getsize(full)
                except OSError:
                    continue          # vanished while packing: not fatal
                if progress:
                    progress(done[0] / total)
        writer.close()
    return {"files": len(take), "left_out": left, "size": writer.written,
            "sha1": writer.sha1.hexdigest()}


# --------------------------------------------------------------------------- #
# Uploading, with resume
# --------------------------------------------------------------------------- #
def _state_path(project_path: str) -> str:
    digest = hashlib.sha1(os.path.realpath(project_path)
                          .encode("utf-8")).hexdigest()[:16]
    return os.path.join(OUTBOX, digest + ".json")


def pending(project_path: str):
    """A backup of this project that was sealed but not fully uploaded, or
    None. Its sealed file is still here, so it can carry on exactly where
    it stopped."""
    try:
        with open(_state_path(project_path), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    if not os.path.isfile(state.get("file", "")):
        return None
    return state


def _save_state(project_path, state):
    os.makedirs(OUTBOX, mode=0o700, exist_ok=True)
    tmp = _state_path(project_path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, _state_path(project_path))


def _forget(project_path, state):
    for path in (state.get("file", ""), _state_path(project_path)):
        try:
            os.remove(path)
        except OSError:
            pass


def _chunks(size):
    count = max(1, -(-size // CHUNK))
    return [(f"{i + 1:05d}", i * CHUNK, min(CHUNK, size - i * CHUNK))
            for i in range(count)]


def _upload(client, project_path, state, progress=None):
    """Send the sealed file, skipping whatever the server already has."""
    remote = client.files_path(state["remote"])
    destination = client.absolute(remote)
    size = state["size"]
    sent = [0]

    def counted(n):
        sent[0] += n
        if progress:
            progress(min(1.0, sent[0] / max(size, 1)))

    with open(state["file"], "rb") as handle:
        if size <= SINGLE:
            # If-None-Match: a backup with this name already there is
            # never overwritten
            client.call("PUT", remote, (201, 204),
                        body=_Body(handle, 0, size, counted), length=size,
                        headers={"If-None-Match": "*",
                                 "OC-Checksum": "SHA1:" + state["sha1"],
                                 "Content-Type": "application/octet-stream"})
            return
        have = {}
        if state.get("upload_id"):
            try:
                for entry in client.propfind(
                        client.uploads_path(state["upload_id"]))[1:]:
                    have[entry["name"]] = entry["size"]
            except NextcloudError as error:
                if str(error) != "not-found":
                    raise
                state["upload_id"] = ""     # expired on the server
        if not state.get("upload_id"):
            state["upload_id"] = "petacore-" + uuid.uuid4().hex
            client.call("MKCOL", client.uploads_path(state["upload_id"]),
                        (201,), headers={"Destination": destination})
            _save_state(project_path, state)
        common = {"Destination": destination, "OC-Total-Length": str(size)}
        for name, offset, length in _chunks(size):
            if have.get(name) == length:
                counted(length)
                continue
            client.call("PUT", client.uploads_path(state["upload_id"], name),
                        (201, 204), body=_Body(handle, offset, length, counted),
                        length=length, headers=dict(
                            common, **{"Content-Type":
                                       "application/octet-stream"}))
        reply = client.request(
            "MOVE", client.uploads_path(state["upload_id"], ".file"),
            timeout=ASSEMBLE_TIMEOUT,
            headers=dict(common, **{"OC-Checksum": "SHA1:" + state["sha1"],
                                    "Overwrite": "F"}))
        if reply.status not in (201, 204):
            # A MOVE whose answer was lost the first time leaves nothing
            # to move the second; the file being there in full means done.
            if reply.status != 404 or not _arrived(client, remote, state):
                raise _status_error(reply.status, reply.body)


def _arrived(client, remote, state) -> bool:
    try:
        entry = client.propfind(remote, depth=0)[0]
    except NextcloudError:
        return False
    return entry["size"] == state["size"]


def _verify(client, remote, state):
    """After the upload: the server must hold exactly as many bytes as were
    sent, and, where it reports a SHA-1 of its own, the same one."""
    try:
        entry = client.propfind(remote, depth=0)[0]
    except NextcloudError as error:
        if str(error) == "not-found":
            raise NextcloudError("verify")
        raise
    if entry["size"] != state["size"]:
        raise NextcloudError("verify")
    match = re.search(r"SHA1:([0-9a-fA-F]{40})", entry.get("checksums", ""))
    if match and match.group(1).lower() != state["sha1"]:
        raise NextcloudError("verify")


# --------------------------------------------------------------------------- #
# Backups: make, list, prune, restore
# --------------------------------------------------------------------------- #
def _project_segments(project_name):
    return check_folder(folder()) + [SYSTEM_FOLDER, SEALED_FOLDER,
                                     check_project(project_name)]


def backup(project_path, project_name, password=None, progress=None,
           client=None) -> dict:
    """Seal the project, upload it and check what arrived.

    An earlier backup of this project that was cut short is carried on
    first instead; a fresh one is only made when there is nothing waiting.
    """
    if not os.path.isdir(project_path):
        raise NextcloudError("no-folder")
    client = client or Client()
    report = progress or (lambda f: None)
    state = pending(project_path)
    if state is None:
        password = password or _secret(SECRET_BACKUP)
        if not password:
            raise NextcloudError("no-password")
        # Ask the server first: a certificate or password problem shows up
        # in a second, not after minutes of packing.
        segments = _project_segments(project_name)
        client.mkcol(segments)
        # Named after the second it was taken; two in the same second wait
        # for the next one rather than ever landing on the same name.
        taken = {b["id"] for b in list_backups(project_name, client)}
        ident = _stamp()
        while ident in taken:
            time.sleep(0.25)
            ident = _stamp()
        os.makedirs(OUTBOX, mode=0o700, exist_ok=True)
        sealed = os.path.join(OUTBOX, uuid.uuid4().hex + SUFFIX)
        try:
            packed = _pack(project_path, password,
                           sealed, lambda f: report(0.25 * f))
        except BaseException:
            try:
                os.remove(sealed)
            except OSError:
                pass
            raise
        state = {"project_path": os.path.realpath(project_path),
                 "project_name": project_name, "ident": ident,
                 "remote": segments + [ident + SUFFIX], "file": sealed,
                 "size": packed["size"], "sha1": packed["sha1"],
                 "files": packed["files"], "left_out": len(packed["left_out"]),
                 "upload_id": "", "time": time.time()}
        _save_state(project_path, state)
    else:
        client.mkcol(state["remote"][:-1])
    free = client.quota().get("free")
    if isinstance(free, int) and 0 <= free < state["size"]:
        raise NextcloudError("quota")
    _upload(client, project_path, state, lambda f: report(0.25 + 0.73 * f))
    _verify(client, client.files_path(state["remote"]), state)
    _forget(project_path, state)
    _note_backup(state)
    report(0.99)
    removed = 0
    try:
        removed = prune(project_name, client=client, keep_ident=state["ident"])
    except NextcloudError:
        pass                            # the backup itself is safe
    report(1.0)
    return {"ident": state["ident"], "size": state["size"],
            "files": state.get("files", 0),
            "left_out": state.get("left_out", 0), "removed": removed}


def _note_backup(state):
    """Remember when this project was last backed up and how it looked
    then, so the schedule makes the next one only once something changed."""
    from . import ncsync
    path = state["project_path"]
    for project in config.get("projects"):
        if os.path.realpath(project.get("path") or "") == path:
            config.set_project_field(project["path"], "nc_backup_at",
                                     time.time())
            config.set_project_field(project["path"], "nc_backup_mark",
                                     ncsync.mark(path))


def discard_pending(project_path, client=None):
    """Give up on a backup that was cut short: its sealed file here and the
    pieces already on the server. Nothing of the user's is involved — the
    project itself and every finished backup stay as they are."""
    state = pending(project_path)
    if state is None:
        return
    if state.get("upload_id"):
        try:
            client = client or Client()
            client.delete(client.uploads_path(state["upload_id"]))
        except NextcloudError:
            pass                        # the server tidies these itself
    _forget(project_path, state)


def list_backups(project_name, client=None):
    """The finished backups of a project, newest first."""
    client = client or Client()
    try:
        entries = client.propfind(
            client.files_path(_project_segments(project_name)))[1:]
    except NextcloudError as error:
        if str(error) == "not-found":
            return []
        raise
    found = []
    for entry in entries:
        name = entry["name"]
        if entry["dir"] or not name.endswith(SUFFIX):
            continue
        ident = name[:-len(SUFFIX)]
        if not _IDENT.match(ident):
            continue
        found.append({"id": ident, "time": _ident_time(ident),
                      "bytes": entry["size"]})
    found.sort(key=lambda b: b["id"], reverse=True)
    return found


def remove(project_name, ident, client=None):
    """Delete one backup, asked for by the user (Nextcloud keeps it in its
    own trash bin for a while after)."""
    client = client or Client()
    client.delete(client.files_path(_project_segments(project_name)
                                    + [_safe_id(ident) + SUFFIX]))


def prune(project_name, client=None, keep_ident=None, now=None) -> int:
    """Apply the user's own limit: the newest N, or the last N days.

    Both limits at 0 (the default) keep everything. The newest backup and
    the one just made are kept whatever the limits say — a retention rule
    must never be able to leave a project with no backup at all.
    """
    count = int(config.get("nc_keep_count") or 0)
    days = int(config.get("nc_keep_days") or 0)
    if count <= 0 and days <= 0:
        return 0
    client = client or Client()
    items = list_backups(project_name, client)
    now = now or time.time()
    gone = 0
    for index, item in enumerate(items):
        if index == 0 or item["id"] == keep_ident:
            continue
        too_many = count > 0 and index >= count
        too_old = days > 0 and item["time"] and \
            now - item["time"] > days * 86400
        if too_many or too_old:
            remove(project_name, item["id"], client)
            gone += 1
    return gone


def _merge(staging, project_path, ident):
    """Lay the restored files over the project, keeping every file they
    replace. Files the project has and the backup does not are left alone."""
    from . import gdrive
    real_root = os.path.realpath(project_path)
    keep = os.path.join(gdrive._local_backups(project_path), gdrive._stamp())
    kept = 0
    written = 0
    for base, _dirs, files in os.walk(staging):
        for name in files:
            src = os.path.join(base, name)
            rel = os.path.relpath(src, staging)
            dst = os.path.join(project_path, rel)
            parent = os.path.realpath(os.path.dirname(dst))
            # a symlink in the project must not carry a restore outside it
            if parent != real_root and not parent.startswith(real_root
                                                             + os.sep):
                continue
            if os.path.lexists(dst):
                if os.path.isdir(dst) and not os.path.islink(dst):
                    continue
                if os.path.isfile(dst) and _same(src, dst):
                    continue
                aside = os.path.join(keep, rel)
                os.makedirs(os.path.dirname(aside), exist_ok=True)
                shutil.move(dst, aside)
                kept += 1
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            written += 1
    if kept:
        gdrive._write_sidecar(keep, {"kind": "restore",
                                     "from": f"Nextcloud {ident}",
                                     "time": time.time()})
    return {"written": written, "kept": kept,
            "backup_dir": keep if kept else ""}


def _same(a, b) -> bool:
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x, y = fa.read(1 << 16), fb.read(1 << 16)
            if x != y:
                return False
            if not x:
                return True


def restore(project_path, project_name, ident, password=None, progress=None,
            client=None) -> dict:
    """Bring a backup down, open it here and put it back over the project.

    The download is resumable (a part file is kept until it is complete),
    the size is checked against the server's before opening, and every
    segment is authenticated while it is opened — a wrong password or a
    damaged file stops the restore before anything in the project changes.
    """
    ident = _safe_id(ident)
    if not os.path.isdir(project_path):
        raise NextcloudError("no-folder")
    password = password or _secret(SECRET_BACKUP)
    if not password:
        raise NextcloudError("no-password")
    client = client or Client()
    report = progress or (lambda f: None)
    remote = client.files_path(_project_segments(project_name)
                               + [ident + SUFFIX])
    expected = client.propfind(remote, depth=0)[0]["size"]
    os.makedirs(INBOX, mode=0o700, exist_ok=True)
    tag = hashlib.sha1(f"{os.path.realpath(project_path)}|{ident}"
                       .encode("utf-8")).hexdigest()[:16]
    part = os.path.join(INBOX, tag + SUFFIX + ".part")
    have = os.path.getsize(part) if os.path.exists(part) else 0
    if have > expected:
        os.remove(part)
        have = 0
    got = [have]

    def counted(n):
        got[0] += n
        report(0.7 * got[0] / max(expected, 1))

    def sink(status, headers):
        # Carry on from where the last attempt stopped only when the server
        # answers with exactly that range; a whole file starts over.
        if status == 206 and headers.get("content-range", "").startswith(
                f"bytes {have}-"):
            return open(part, "ab")
        if status == 200:
            got[0] = 0
            return open(part, "wb")
        return None

    if have < expected:
        reply = client.request(
            "GET", remote, sink=sink, counted=counted,
            headers={"Range": f"bytes={have}-"} if have else {})
        if reply.status not in (200, 206):
            raise _status_error(reply.status, reply.body)
    if os.path.getsize(part) != expected:
        raise NextcloudError("verify")
    staging = tempfile.mkdtemp(prefix="restore-", dir=INBOX)
    try:
        with open(part, "rb") as src:
            reader = OpenReader(src, password)
            try:
                with tarfile.open(fileobj=reader, mode="r|gz") as tar:
                    tar.extractall(staging, filter="data")
            except (tarfile.TarError, EOFError, OSError, ValueError):
                raise NextcloudError("corrupt") from None
        report(0.85)
        result = _merge(staging, project_path, ident)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    os.remove(part)
    report(1.0)
    result["ident"] = ident
    return result


# --------------------------------------------------------------------------- #
# Work that outlives the page
#
# A backup of a large project is minutes of packing and uploading. Like a
# site archive, it is held here, so changing page or project does not stop
# it, and a page built later picks up its progress.
# --------------------------------------------------------------------------- #
class Job:
    def __init__(self, kind, project_path, project_name, ident="",
                 password=None):
        self.kind = kind                # "backup" or "restore"
        self.path = project_path
        self.project = project_name
        self.ident = ident
        self._password = password
        self.percent = 0
        self.done = False
        self.error = None
        self.result = None

    def __repr__(self):
        return f"<nextcloud.Job {self.kind}>"


_jobs = {}
_jobs_lock = threading.Lock()


def _key(project_path):
    return os.path.realpath(project_path or "")


def _work(job):
    def progress(fraction):
        job.percent = int(max(0.0, min(1.0, fraction)) * 100)
    try:
        if job.kind == "restore":
            job.result = restore(job.path, job.project, job.ident,
                                 password=job._password, progress=progress)
        else:
            job.result = backup(job.path, job.project,
                                password=job._password, progress=progress)
    except NextcloudError as error:
        job.error = error
    except Exception as error:          # noqa: BLE001 - reported, not raised
        # Only the kind of failure travels on; its text might hold a path,
        # never a secret, but there is no reason to risk it.
        job.error = NextcloudError("other:" + type(error).__name__)
    finally:
        job._password = None
        job.done = True


def start(kind, project_path, project_name, ident="", password=None) -> Job:
    """Begin a backup or a restore and return at once. One at a time per
    project: asking again while one runs gives back the one running."""
    with _jobs_lock:
        running = _jobs.get(_key(project_path))
        if running is not None and not running.done:
            return running
        job = Job(kind, project_path, project_name, ident, password)
        _jobs[_key(project_path)] = job
    threading.Thread(target=_work, args=(job,), daemon=True).start()
    return job


def job_for(project_path):
    job = _jobs.get(_key(project_path))
    return job if job is not None and not job.done else None


def busy() -> bool:
    return any(not job.done for job in list(_jobs.values()))


def ready() -> bool:
    """Everything needed to make a backup is in place."""
    return (certificate_info()["state"] == "ready"
            and account()["signed_in"])


# The codes above, for the pages: each one becomes one translated sentence.
MESSAGES = {
    "client-cert": "nc_err_client_cert", "unreachable": "nc_err_unreachable",
    "server-cert": "nc_err_server_cert", "tls": "nc_err_tls",
    "timeout": "nc_err_timeout", "interrupted": "nc_err_interrupted",
    "auth": "nc_err_auth", "forbidden": "nc_err_forbidden",
    "not-found": "nc_err_not_found", "locked": "nc_err_locked",
    "quota": "nc_err_quota", "server": "nc_err_server",
    "protocol": "nc_err_protocol", "no-cert": "nc_err_no_cert",
    "cert-bad": "nc_err_cert_bad", "cert-mismatch": "nc_err_cert_mismatch",
    "key-password": "nc_err_key_password",
    "p12-password": "nc_err_p12_password", "no-request": "nc_err_no_request",
    "no-keyring": "nc_err_no_keyring", "no-account": "nc_err_no_account",
    "bad-server": "nc_err_bad_server", "bad-folder": "nc_err_bad_folder",
    "bad-name": "drive_bad_name", "bad-id": "nc_err_bad_id",
    "no-password": "nc_err_no_password", "bad-password": "nc_err_bad_password",
    "corrupt": "nc_err_corrupt", "verify": "nc_err_verify",
    "empty": "nc_err_empty", "no-folder": "nc_err_no_folder",
    "login-host": "nc_err_login_host", "login-timeout": "nc_err_login_timeout",
    "crypto-missing": "nc_err_crypto_missing",
    "encrypted": "nc_err_encrypted", "bad-path": "nc_err_bad_path",
}


def message_key(error) -> str:
    """The translation key for a failure; one sentence the user can act on."""
    return MESSAGES.get(str(error), "nc_err_other")
