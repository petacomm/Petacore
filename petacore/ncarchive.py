"""Dated archives of a website on Nextcloud — what sitearchive does on Drive.

The same idea, the same folders, in the user's own Nextcloud:

    <folder>/.petacore/archives/<project>/2026-12-15 14.54.10 · note/
    <folder>/.petacore/archives/<project>/2026-12-15 14.54.10 · note.json
    <folder>/.petacore/archives/<project>/2026-12-15 14.54.10 · note.files.json

The folder is a plain copy of the site, openable in Nextcloud's own web page
without Petacore. Beside it sit a small note (when, which computer, the
user's label) and the list of files with their sizes and SHA-1 — which is
what lets an archive be brought back without listing the server folder by
folder, and what lets a restore leave alone every file that is already
right.

When the live copy on Nextcloud is this computer's copy, the archive is a
single WebDAV COPY: the server duplicates the folder on its own side and
nothing travels over the line. Otherwise the site is sent, a few files at a
time, as the live copy itself is.

sitearchive decides what an archive is, when one is allowed and what it is
called; this module only moves the files. Nothing here removes anything
except an archive the user asked to delete.
"""
import json
import os
import shutil
import tempfile
import threading
import uuid

from . import ncsync
from . import nextcloud as nc
from .config import config
from .nextcloud import NextcloudError

NOTE = ".json"
FILES = ".files.json"


def _root(project_name):
    return ncsync._root() + [nc.SYSTEM_FOLDER, "archives",
                             nc.check_project(project_name)]


def _entry(project_path):
    for project in config.get("projects") or []:
        if os.path.realpath(project.get("path") or "") == \
                os.path.realpath(project_path):
            return project
    return None


def current(project_path, project_name, client=None) -> bool:
    """True when the live copy on Nextcloud is exactly this computer's copy,
    so an archive can be made on the server in one request."""
    entry = _entry(project_path)
    if not entry or entry.get("name") != project_name:
        return False
    try:
        where, state = ncsync.status(entry, client)
    except NextcloudError:
        return False
    return where == "same" and state is not None


def _percent(progress, total):
    """A byte counter that reports whole percents, for the Job."""
    done = [0]
    lock = threading.Lock()

    def counted(n):
        with lock:
            done[0] += n
            if progress:
                progress(min(99, int(100 * done[0] / (total or 1))))
    return counted


def copy_live(project_name, ident, client=None) -> dict:
    """Copy the live copy into a new archive on the server's own side.
    Returns the archive's file list. Raises "not-found" when the project
    has never been sent."""
    client = client or nc.Client()
    state = ncsync.remote_state(project_name, client)
    if state is None:
        raise NextcloudError("not-found")
    root = _root(project_name)
    client.mkcol(root)
    client.call("COPY", client.files_path(ncsync._project(project_name)),
                (201, 204), timeout=nc.ASSEMBLE_TIMEOUT,
                headers={"Destination": client.absolute(
                    client.files_path(root + [ident])),
                    "Depth": "infinity", "Overwrite": "F"})
    return {rel: [v[0], v[1]] for rel, v in state["files"].items()}


def upload(project_path, project_name, ident, progress=None,
           client=None) -> dict:
    """Send the site from this computer into a new archive folder. The
    same files the live copy carries — credential files never among them."""
    client = client or nc.Client()
    files = ncsync.scan(project_path)
    if not files:
        raise NextcloudError("empty")
    target = _root(project_name) + [ident]
    folders = ncsync._Folders(client)
    folders.ensure(target)
    counted = _percent(progress, sum(v[0] for v in files.values()))

    def send_one(c, rel):
        parts = ncsync.check_rel(rel)
        folders.ensure(target + parts[:-1])
        size, _mtime, sha1 = files[rel]
        # a new folder: anything already there is not ours to replace
        if not ncsync._put(c, os.path.join(project_path, rel),
                           target + parts, size, sha1, counted):
            raise NextcloudError("locked")

    ncsync._pool(sorted(files), send_one)
    return {rel: [v[0], v[2]] for rel, v in files.items()}


def _put_json(client, segments, payload):
    client.call("PUT", client.files_path(segments), (201, 204),
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})


def _get_json(client, segments):
    reply = client.request("GET", client.files_path(segments))
    if reply.status != 200:
        return None
    try:
        data = json.loads(reply.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_note(project_name, ident, entry, files, client=None):
    """The note and the file list beside the archive. The folder is the
    archive; these are conveniences, so failing to write them is not a
    failure of the archive."""
    client = client or nc.Client()
    root = _root(project_name)
    try:
        _put_json(client, root + [ident + NOTE], entry)
        _put_json(client, root + [ident + FILES], {"files": files})
    except NextcloudError:
        pass


def list_archives(project_name, client=None):
    """Every archive of this project, in sitearchive's shape (newest first
    is sitearchive's job). A folder without a note is still listed."""
    client = client or nc.Client()
    try:
        entries = client.propfind(client.files_path(
            _root(project_name)))[1:]
    except NextcloudError as error:
        if str(error) == "not-found":
            return []
        raise
    notes, found = set(), []
    for entry in entries:
        name = entry["name"]
        if entry["dir"]:
            # a folder's size is what Nextcloud reports as used beneath it
            found.append({"id": name, "files": 0,
                          "bytes": int(entry.get("used") or 0)})
        elif name.endswith(NOTE) and not name.endswith(FILES):
            notes.add(name[:-len(NOTE)])
    for item in found:
        if item["id"] in notes:
            meta = _get_json(client, _root(project_name)
                             + [item["id"] + NOTE])
            if meta:
                item["meta"] = meta
    return found


def _file_list(client, project_name, ident):
    """{relative path: [size, sha1 or ""]} of an archive: from the list
    written beside it, or else by walking the folder."""
    listed = _get_json(client, _root(project_name) + [ident + FILES])
    files = (listed or {}).get("files")
    if isinstance(files, dict):
        clean = {}
        for rel, entry in files.items():
            if not (isinstance(entry, list) and len(entry) == 2
                    and isinstance(entry[0], int)
                    and isinstance(entry[1], str)):
                raise NextcloudError("protocol")
            ncsync.check_rel(rel)
            clean[rel] = entry
        return clean
    found = {}
    pending = [[]]
    while pending:
        sub = pending.pop()
        for entry in client.propfind(client.files_path(
                _root(project_name) + [ident] + sub))[1:]:
            rel = "/".join(sub + [entry["name"]])
            ncsync.check_rel(rel)
            if entry["dir"]:
                pending.append(sub + [entry["name"]])
                continue
            sha1 = ""
            for part in (entry.get("checksums") or "").split():
                if part.upper().startswith("SHA1:"):
                    sha1 = part[5:].lower()
            found[rel] = [int(entry.get("size") or 0), sha1]
    return found


def fetch(project_name, ident, folder, progress=None, keep=None,
          client=None) -> int:
    """Bring an archive's files into `folder`.

    With `keep` (a restore), a file already here with the same content is
    left alone, and one that would be overwritten is moved into `keep`
    first — never deleted. Files the folder has and the archive does not
    are not touched. Returns how many files were put aside.
    """
    client = client or nc.Client()
    files = _file_list(client, project_name, ident)
    os.makedirs(folder, exist_ok=True)
    root = os.path.realpath(folder)
    lock = threading.Lock()
    kept = [0]
    take = []
    for rel, (size, sha1) in sorted(files.items()):
        here = os.path.join(folder, *ncsync.check_rel(rel))
        if keep and sha1 and os.path.isfile(here) \
                and not os.path.islink(here):
            try:
                if ncsync._sha1(here) == sha1:
                    continue
            except OSError:
                pass
        take.append(rel)
    counted = _percent(progress, sum(files[rel][0] for rel in take))
    inbox = tempfile.mkdtemp(prefix="archive-", dir=ncsync._inbox())
    source = _root(project_name) + [ident]

    def fetch_one(c, rel):
        parts = ncsync.check_rel(rel)
        dest = os.path.join(folder, *parts)
        with lock:
            ncsync._make_parent(root, dest)
        if os.path.isdir(dest) and not os.path.islink(dest):
            raise NextcloudError("bad-path")
        part = os.path.join(inbox, uuid.uuid4().hex)
        c.call("GET", c.files_path(source + parts), (200,),
               sink=lambda status, headers: open(part, "wb")
               if status == 200 else None, counted=counted)
        if keep and os.path.lexists(dest):
            aside = os.path.join(keep, rel)
            with lock:
                os.makedirs(os.path.dirname(aside), exist_ok=True)
                shutil.move(dest, aside)
                kept[0] += 1
        shutil.move(part, dest)

    try:
        ncsync._pool(take, fetch_one)
    finally:
        shutil.rmtree(inbox, ignore_errors=True)
    if progress:
        progress(100)
    return kept[0]


def remove(project_name, ident, client=None):
    """Delete one archive with its note and its file list."""
    client = client or nc.Client()
    root = _root(project_name)
    client.delete(client.files_path(root + [ident]))
    for suffix in (NOTE, FILES):
        try:
            client.delete(client.files_path(root + [ident + suffix]))
        except NextcloudError:
            pass

