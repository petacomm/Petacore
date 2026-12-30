"""Projects kept in step with Nextcloud — the live copy beside the backups.

When the user picks Nextcloud instead of Google Drive, this is what Drive's
sync becomes. Everything sits in one folder of the user's own Nextcloud:

    <folder>/                       "Petacomm Petacore" unless chosen otherwise
    ├── <Project A>/                the project as this computer last sent it
    ├── <Project B>/
    └── .petacore/                  Petacore's own corner — never a project
        ├── state/<project>.json    who sent it last, when, and every file
        ├── backups/<project>/<date · computer>/   what an upload replaced
        ├── encrypted/<project>/<date>.petabak     the sealed dated backups
        ├── documents/<project>/    the plans and the public signing keys
        └── archives/<project>/<date · label>/     dated copies of a website

The live copy is plain files, openable in Nextcloud's own web page and its
desktop client; the dated backups (nextcloud.backup) are sealed. A project
the user chose to encrypt is never copied in the clear — it travels only as
sealed backups.

Nothing is ever destroyed. An upload moves what it replaces or removes into
.petacore/backups first (a server-side MOVE, so it costs nothing); bringing
a newer copy in moves what it replaces on this computer into the same local
backups the Drive sync uses, where the Backups window lists them.

The state file carries the size and SHA-1 of every file the sender had. It
is what lets this module work without listing the server folder by folder,
which Nextcloud makes slow; it is also untrusted input from the server, so
every path in it is checked before it touches the disk.
"""
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .config import config
from . import nextcloud as nc
from .nextcloud import NextcloudError

MIRROR = os.path.join(nc.STORE, "mirror")
# Four requests at a time: each one is its own TLS handshake, and a project
# of a few hundred small files would otherwise spend minutes shaking hands.
WORKERS = 4
# Names that must never come in from the server, whatever the state file
# says: a planted .git folder or file would have git run someone else's
# hooks the next time Petacore looks at the project.
_REFUSED = nc.SKIP_DIRS | {".git"}


# --------------------------------------------------------------------------- #
# What the project looks like here
# --------------------------------------------------------------------------- #
def _sha1(path):
    digest = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _manifest_path(project_path):
    real = os.path.realpath(project_path)
    return os.path.join(MIRROR,
                        hashlib.sha1(real.encode("utf-8")).hexdigest() + ".json")


def _load_manifest(project_path):
    """What this computer and Nextcloud last agreed on: the state's rev and
    every file's size, time and SHA-1 at that moment."""
    try:
        with open(_manifest_path(project_path), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"rev": "", "files": {}}


def _save_manifest(project_path, rev, files):
    os.makedirs(MIRROR, mode=0o700, exist_ok=True)
    target = _manifest_path(project_path)
    tmp = target + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"rev": rev, "files": files, "time": time.time()}, f)
    os.replace(tmp, target)


def scan(project_path, known=None):
    """{relative path: [size, mtime, sha1]} for every file the live copy
    carries — the same files a backup takes, credential files left out.
    A file whose size and time match `known` keeps the SHA-1 noted there,
    so only what changed is read."""
    known = known or {}
    take, _left = nc._walk(project_path)
    files = {}
    for rel in take:
        full = os.path.join(project_path, rel)
        try:
            st = os.stat(full)
        except OSError:
            continue
        before = known.get(rel)
        if before and before[0] == st.st_size and \
                abs(before[1] - st.st_mtime) < 0.001 and before[2]:
            files[rel] = [st.st_size, st.st_mtime, before[2]]
            continue
        try:
            files[rel] = [st.st_size, st.st_mtime, _sha1(full)]
        except OSError:
            continue
    return files


def mark(project_path) -> str:
    """A fingerprint of the project's files and their times: equal marks
    mean nothing changed in between."""
    take, _left = nc._walk(project_path)
    digest = hashlib.sha256()
    for rel in take:
        try:
            st = os.stat(os.path.join(project_path, rel))
        except OSError:
            continue
        digest.update(f"{rel}\0{st.st_size}\0{int(st.st_mtime)}\n"
                      .encode("utf-8"))
    return digest.hexdigest()[:32]


# The mark of a project that has no files to send.
NO_FILES = hashlib.sha256().hexdigest()[:32]


def changed_here(project_path) -> bool:
    """Has anything in the project changed since it was last in step?"""
    known = _load_manifest(project_path)["files"]
    if not known:
        return True
    take, _left = nc._walk(project_path)
    if set(take) != set(known):
        return True
    for rel in take:
        try:
            st = os.stat(os.path.join(project_path, rel))
        except OSError:
            return True
        size, mtime, sha1 = known[rel]
        if st.st_size != size:
            return True
        if abs(st.st_mtime - mtime) >= 0.001:
            # touched, perhaps without a change: the content decides
            try:
                if _sha1(os.path.join(project_path, rel)) != sha1:
                    return True
            except OSError:
                return True
    return False


# --------------------------------------------------------------------------- #
# Paths on the server
# --------------------------------------------------------------------------- #
def _root():
    return nc.check_folder(nc.folder())


def _project(name):
    return _root() + [nc.check_project(name)]


def _state_segments(name):
    return _root() + [nc.SYSTEM_FOLDER, "state",
                      nc.check_project(name) + ".json"]


def _backup_segments(name, stamp):
    return _root() + [nc.SYSTEM_FOLDER, "backups", nc.check_project(name),
                      stamp]


# The plans and the public keys: small documents Petacore keeps for a
# project. On Drive they sit beside the project; here they live in
# Petacore's own corner, because the live copy is a mirror of the project
# folder and anything else in it would be put aside as a removed file.
DOCUMENTS = {"petacore-updates.json", "petacore-public-keys.json"}


def _document_segments(name, filename):
    if filename not in DOCUMENTS:
        raise NextcloudError("bad-path")
    return _root() + [nc.SYSTEM_FOLDER, "documents",
                      nc.check_project(name), filename]


def put_json(project_name, filename, payload, client=None):
    """Keep one of the project's documents on Nextcloud. Plans are merged
    with what is there before they are sent, and the keys are only the
    public halves of what this computer holds, so the copy is replaced in
    place — as on Drive."""
    client = client or nc.Client()
    segments = _document_segments(project_name, filename)
    client.mkcol(segments[:-1])
    body = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    client.call("PUT", client.files_path(segments), (201, 204), body=body,
                headers={"Content-Type": "application/json"})
    return "/".join(segments)


def push_public_keys(project_name, client=None):
    """The public halves of the signing keys, kept with the project's other
    documents. The private keys never leave this computer."""
    from .gdrive import public_keys_payload
    payload = public_keys_payload()
    put_json(project_name, "petacore-public-keys.json", payload, client)
    return len(payload["keys"])


def get_json(project_name, filename, client=None):
    """One of the project's documents, or None when there is none yet."""
    client = client or nc.Client()
    reply = client.request("GET", client.files_path(
        _document_segments(project_name, filename)))
    if reply.status == 404:
        return None
    if reply.status != 200:
        raise nc._status_error(reply.status, reply.body)
    try:
        return json.loads(reply.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise NextcloudError("protocol")


def check_rel(rel) -> list:
    """A relative path from the server as safe segments, or "bad-path".
    Nothing absolute, no "." or "..", no control character, and none of
    the folders Petacore never carries."""
    if not isinstance(rel, str) or not rel or len(rel) > 4096 \
            or rel.startswith("/") or "\\" in rel:
        raise NextcloudError("bad-path")
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", "..") or part in _REFUSED or any(
                ord(c) < 32 or ord(c) == 127 for c in part):
            raise NextcloudError("bad-path")
    return parts


def _stamp():
    from .gdrive import _host
    return f"{nc._stamp()} · {_host()}"


# --------------------------------------------------------------------------- #
# The state note
# --------------------------------------------------------------------------- #
def remote_state(name, client=None):
    """Who sent the project last, when, and which files — None if no
    computer ever sent it."""
    client = client or nc.Client()
    reply = client.request("GET", client.files_path(_state_segments(name)))
    if reply.status == 404:
        return None
    if reply.status != 200:
        raise nc._status_error(reply.status, reply.body)
    try:
        state = json.loads(reply.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise NextcloudError("protocol")
    if not isinstance(state, dict) or not isinstance(state.get("rev"), str) \
            or not isinstance(state.get("files"), dict):
        raise NextcloudError("protocol")
    files = {}
    for rel, entry in state["files"].items():
        if not (isinstance(entry, list) and len(entry) == 2
                and isinstance(entry[0], int) and entry[0] >= 0
                and isinstance(entry[1], str)
                and re.fullmatch(r"[0-9a-f]{40}", entry[1])):
            raise NextcloudError("protocol")
        check_rel(rel)
        files[rel] = entry
    state["files"] = files
    return state


def _write_state(client, name, files):
    from .gdrive import _host, machine_id
    state = {"rev": uuid.uuid4().hex, "machine": machine_id(),
             "host": _host(), "time": time.time(),
             "files": {rel: [v[0], v[2]] for rel, v in files.items()}}
    segments = _state_segments(name)
    client.mkcol(segments[:-1])
    body = json.dumps(state).encode("utf-8")
    client.call("PUT", client.files_path(segments), (201, 204), body=body,
                headers={"Content-Type": "application/json"})
    return state


def _note(project_path, rev):
    for project in config.get("projects"):
        if os.path.realpath(project.get("path") or "") == \
                os.path.realpath(project_path):
            config.set_project_field(project["path"], "nc_rev", rev)
            config.set_project_field(project["path"], "nc_synced_at",
                                     time.time())


def _encrypted(project_path):
    from . import crypto
    for project in config.get("projects"):
        if os.path.realpath(project.get("path") or "") == \
                os.path.realpath(project_path):
            return crypto.is_encrypted(project)
    return False


def _fresh_keep(client, name):
    """The backups folder for this upload. Named after the second and the
    computer, as on Drive; two uploads in the same second get "(2)", so one
    never lands on the other's kept files."""
    base = _stamp()
    taken = set()
    try:
        for entry in client.propfind(client.files_path(
                _backup_segments(name, base)[:-1]))[1:]:
            taken.add(entry["name"])
    except NextcloudError as error:
        if str(error) != "not-found":
            raise
    stamp, n = base, 2
    while stamp in taken:
        stamp = f"{base} ({n})"
        n += 1
    return _backup_segments(name, stamp)


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #
class _Folders:
    """MKCOL each folder once per run, from whichever thread needs it."""

    def __init__(self, client):
        self.client = client
        self.made = set()
        self.lock = threading.Lock()

    def ensure(self, segments):
        key = tuple(segments)
        with self.lock:
            if key in self.made:
                return
            self.client.mkcol(list(segments))
            for n in range(1, len(segments) + 1):
                self.made.add(tuple(segments[:n]))


def _put(client, src, segments, size, sha1, counted):
    """Send one file. Never over something unknown: If-None-Match makes the
    server refuse rather than overwrite, and the caller then moves the
    stranger aside first."""
    remote = client.files_path(segments)
    headers = {"If-None-Match": "*", "OC-Checksum": "SHA1:" + sha1,
               "Content-Type": "application/octet-stream"}
    with open(src, "rb") as handle:
        if size <= nc.SINGLE:
            reply = client.request("PUT", remote,
                                   body=nc._Body(handle, 0, size, counted),
                                   length=size, headers=headers)
            if reply.status in (201, 204):
                return True
            if reply.status == 412:
                return False
            raise nc._status_error(reply.status, reply.body)
        upload = "petacore-" + uuid.uuid4().hex
        destination = client.absolute(remote)
        client.call("MKCOL", client.uploads_path(upload), (201,),
                    headers={"Destination": destination})
        common = {"Destination": destination, "OC-Total-Length": str(size)}
        for chunk, offset, length in nc._chunks(size):
            client.call("PUT", client.uploads_path(upload, chunk), (201, 204),
                        body=nc._Body(handle, offset, length, counted),
                        length=length, headers=dict(
                            common, **{"Content-Type":
                                       "application/octet-stream"}))
        reply = client.request(
            "MOVE", client.uploads_path(upload, ".file"),
            timeout=nc.ASSEMBLE_TIMEOUT,
            headers=dict(common, **{"OC-Checksum": "SHA1:" + sha1,
                                    "Overwrite": "F"}))
        if reply.status in (201, 204):
            return True
        try:
            client.delete(client.uploads_path(upload))
        except NextcloudError:
            pass
        if reply.status == 412:
            return False
        raise nc._status_error(reply.status, reply.body)


def _aside(client, folders, segments, keep_segments):
    """Move one file on the server into the backups, if it is there."""
    folders.ensure(keep_segments[:-1])
    reply = client.request(
        "MOVE", client.files_path(segments),
        headers={"Destination": client.absolute(
            client.files_path(keep_segments)), "Overwrite": "F"})
    if reply.status in (201, 204, 404):
        return reply.status != 404
    raise nc._status_error(reply.status, reply.body)


def _pool(jobs, work):
    """Run `work` over `jobs` a few at a time, each worker with its own
    connection; the first failure stops the rest and is raised."""
    if not jobs:
        return
    errors = []
    lock = threading.Lock()
    local = threading.local()

    def run(job):
        if errors:
            return
        if not hasattr(local, "client"):
            local.client = nc.Client()
        try:
            work(local.client, job)
        except BaseException as error:  # noqa: BLE001 - re-raised below
            with lock:
                errors.append(error)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(run, jobs))
    if errors:
        raise errors[0]


def push(project_path, project_name, progress=None, client=None) -> dict:
    """Make the live copy on Nextcloud match this computer.

    Only files that differ from what the server holds are sent. Whatever
    an upload replaces or removes there is moved into .petacore/backups
    first, so the step can always be undone from Nextcloud.
    """
    if not os.path.isdir(project_path):
        raise NextcloudError("no-folder")
    if _encrypted(project_path):
        raise NextcloudError("encrypted")
    client = client or nc.Client()
    report = progress or (lambda f: None)
    target = _project(project_name)
    mine = _load_manifest(project_path)
    files = scan(project_path, mine["files"])
    there = remote_state(project_name, client)
    there_files = (there or {}).get("files", {})
    send = sorted(rel for rel, v in files.items()
                  if rel not in there_files or there_files[rel][1] != v[2])
    gone = sorted(rel for rel in there_files if rel not in files)
    total = sum(files[rel][0] for rel in send) or 1
    sent = [0]
    lock = threading.Lock()

    def counted(n):
        with lock:
            sent[0] += n
            report(min(0.97, 0.97 * sent[0] / total))

    folders = _Folders(client)
    folders.ensure(target)
    keep = _fresh_keep(client, project_name)
    moved = [0]

    def keep_aside(c, rel):
        if _aside(c, folders, target + check_rel(rel), keep + check_rel(rel)):
            with lock:
                moved[0] += 1

    def send_one(c, rel):
        parts = check_rel(rel)
        folders.ensure(target + parts[:-1])
        size, _mtime, sha1 = files[rel]
        src = os.path.join(project_path, rel)
        if rel in there_files:
            keep_aside(c, rel)
        if not _put(c, src, target + parts, size, sha1, counted):
            # something the state did not know about: kept, then replaced
            keep_aside(c, rel)
            if not _put(c, src, target + parts, size, sha1, counted):
                raise NextcloudError("locked")

    _pool(send, send_one)
    _pool(gone, keep_aside)
    state = _write_state(client, project_name, files)
    _save_manifest(project_path, state["rev"], files)
    _note(project_path, state["rev"])
    report(1.0)
    return {"sent": len(send), "removed": len(gone), "kept": moved[0],
            "rev": state["rev"], "where": "/".join(target)}


def sent_message(result):
    """The i18n key that says what a push did: files sent, files only put
    aside, or nothing at all — so the user is never told "sent" about an
    upload that found nothing new, nor left guessing when it did."""
    if result.get("sent"):
        return "nc_sync_done", result["sent"]
    if result.get("removed"):
        return "nc_sync_removed", result["removed"]
    return "nc_sync_same", 0


# --------------------------------------------------------------------------- #
# Bringing in
# --------------------------------------------------------------------------- #
def _inside(root, path):
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def pull(project_path, project_name, progress=None, client=None,
         reason="pull") -> dict:
    """Bring the live copy from Nextcloud into this computer.

    A file replaced here, or one the sender removed, is moved into the
    project's local backups — never deleted. Files only this computer has,
    and that the server never had, are left where they are.
    """
    if _encrypted(project_path):
        raise NextcloudError("encrypted")
    client = client or nc.Client()
    report = progress or (lambda f: None)
    state = remote_state(project_name, client)
    if state is None:
        raise NextcloudError("not-found")
    os.makedirs(project_path, exist_ok=True)
    root = os.path.realpath(project_path)
    mine = _load_manifest(project_path)
    here = scan(project_path, mine["files"])
    theirs = state["files"]
    fetch = sorted(rel for rel, (size, sha1) in theirs.items()
                   if rel not in here or here[rel][2] != sha1)
    # removed there and still as it was when last in step here
    drop = sorted(rel for rel, v in mine["files"].items()
                  if rel not in theirs and rel in here
                  and here[rel][2] == v[2])
    from . import gdrive
    keep = base = os.path.join(gdrive._local_backups(project_path),
                               gdrive._stamp())
    n = 2
    while os.path.lexists(keep):        # never over an earlier pull's files
        keep = f"{base} ({n})"
        n += 1
    inbox = tempfile.mkdtemp(prefix="pull-", dir=_inbox())
    total = sum(theirs[rel][0] for rel in fetch) or 1
    got = [0]
    lock = threading.Lock()
    kept = [0]

    def counted(n):
        with lock:
            got[0] += n
            report(min(0.97, 0.97 * got[0] / total))

    def set_aside(rel):
        here_path = os.path.join(project_path, rel)
        if not os.path.lexists(here_path):
            return
        aside = os.path.join(keep, rel)
        with lock:
            os.makedirs(os.path.dirname(aside), exist_ok=True)
            shutil.move(here_path, aside)
            kept[0] += 1

    target = _project(project_name)

    def fetch_one(c, rel):
        parts = check_rel(rel)
        dest = os.path.join(project_path, *parts)
        with lock:
            _make_parent(root, dest)
        if os.path.isdir(dest) and not os.path.islink(dest):
            raise NextcloudError("bad-path")
        part = os.path.join(inbox, uuid.uuid4().hex)
        c.call("GET", c.files_path(target + parts), (200,),
               sink=lambda status, headers: open(part, "wb")
               if status == 200 else None, counted=counted)
        set_aside(rel)
        shutil.move(part, dest)

    try:
        _pool(fetch, fetch_one)
    finally:
        shutil.rmtree(inbox, ignore_errors=True)
    for rel in drop:
        set_aside(rel)
    if kept[0]:
        gdrive._write_sidecar(keep, {"kind": reason,
                                     "from": state.get("host", ""),
                                     "time": time.time()})
    files = scan(project_path, here)
    _save_manifest(project_path, state["rev"], files)
    _note(project_path, state["rev"])
    report(1.0)
    return {"fetched": len(fetch), "kept": kept[0],
            "host": state.get("host", ""), "time": state.get("time", 0),
            "rev": state["rev"]}


def _make_parent(root, dest):
    """Create the folders a file needs, refusing when the deepest one that
    already exists lies outside the project — a symlink planted along the
    way must not carry a download anywhere else on this computer."""
    parent = os.path.dirname(dest)
    probe = parent
    while not os.path.lexists(probe):
        probe = os.path.dirname(probe)
    if not _inside(root, probe):
        raise NextcloudError("bad-path")
    os.makedirs(parent, exist_ok=True)
    if not _inside(root, parent):
        raise NextcloudError("bad-path")


def _inbox():
    os.makedirs(nc.INBOX, mode=0o700, exist_ok=True)
    return nc.INBOX


def status(project, client=None):
    """Where a project stands against Nextcloud:

      ("same", state)      in step
      ("push", state)      changed here, nothing newer there: send it
      ("pull", state)      another computer sent a newer copy and nothing
                           changed here since: bring it in
      ("conflict", state)  a newer copy there *and* changes here: ask
    """
    from .gdrive import machine_id
    path = project.get("path", "")
    state = remote_state(project["name"], client)
    here = changed_here(path) if os.path.isdir(path) else False
    if state is None:
        return ("push" if os.path.isdir(path) else "same"), None
    mine = _load_manifest(path)
    if state["rev"] == mine.get("rev") or state.get("machine") == machine_id():
        return ("push" if here else "same"), state
    if not os.path.isdir(path):
        return "pull", state
    return ("conflict" if here else "pull"), state


def list_remote_projects(client=None):
    """The project folders in the Nextcloud folder."""
    client = client or nc.Client()
    try:
        entries = client.propfind(client.files_path(_root()))[1:]
    except NextcloudError as error:
        if str(error) == "not-found":
            return []
        raise
    names = []
    for entry in entries:
        name = entry["name"]
        if not entry["dir"] or name.startswith((".", "_")):
            continue
        try:
            nc.check_project(name)
        except NextcloudError:
            continue
        names.append(name)
    return sorted(names)


# --------------------------------------------------------------------------- #
# The schedule
# --------------------------------------------------------------------------- #
def backup_due(project, now=None) -> bool:
    """Is it time for this project's next automatic backup? Only when the
    interval has passed *and* something changed since the last one — an
    unchanged project gains nothing from another copy, and the server's
    space is the user's. A project with no files has nothing to back up."""
    hours = int(config.get("nc_backup_hours") or 0)
    path = project.get("path", "")
    if hours <= 0 or not os.path.isdir(path):
        return False
    now = now or time.time()
    last = float(project.get("nc_backup_at") or 0)
    if now - last < hours * 3600:
        return False
    return mark(path) not in (NO_FILES, project.get("nc_backup_mark"))


# How often the project folders are looked at for changes made here. A
# change is sent once a look finds the folder as the last one left it, so a
# save in the middle of a burst of saves does not go up half-made.
WATCH_SECONDS = 5
# The choices for looking at what other computers sent, in minutes.
CHECK_MINUTES = [1, 5, 10, 30]


class Watch:
    """Notices which projects changed on this computer and have settled.

    `look` reads only file names, sizes and times (`mark`), so it is cheap
    enough to run every few seconds; it is called off the UI thread, one
    look at a time. The first look at a project only learns how it stands.
    """

    def __init__(self):
        self.seen = {}          # path -> mark at the last look
        self.pending = set()    # paths that changed and are not sent yet

    def look(self, projects):
        settled = []
        for project in projects:
            path = project.get("path") or ""
            if not os.path.isdir(path):
                continue
            now = mark(path)
            before = self.seen.get(path)
            self.seen[path] = now
            if before is None:
                continue
            if now != before:
                self.pending.add(path)      # still changing: wait a look
            elif path in self.pending:
                settled.append(project)
        return settled

    def handled(self, paths):
        self.pending.difference_update(paths)


def provider() -> str:
    """Where projects go: "gdrive" or "nextcloud"."""
    return "nextcloud" if config.get("backup_provider") == "nextcloud" \
        else "gdrive"


def active() -> bool:
    """Nextcloud is the chosen place and everything it needs is in place."""
    return provider() == "nextcloud" and nc.ready()
