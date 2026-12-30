"""Dated archives of a website, each in its own folder on Google Drive or
Nextcloud — wherever this computer sends its projects.

A website has no versions. Today's homepage replaces yesterday's in place
and yesterday's is simply gone — there is no .deb to keep, no release to
look back at. An archive freezes the site exactly as it stands into a
folder of its own, named after the day it was taken:

    Petacomm Petacore/.petacore/archives/<project>/2026-10-28 14.54 · note/

They are plain folders of plain files, so a year of a site can be opened
in a browser straight from Drive without Petacore, handed to someone else,
or put back over the project here. Next to each folder sits a small JSON
note with the time, the computer, the file count and the user's own label.

On Nextcloud the same folders sit under the Nextcloud folder's own
.petacore corner, and ncarchive moves the files; everything this module
decides — what an archive is called, when one is refused, how many are
kept — is the same for both.

Nothing here ever touches the project's own Drive folder, and nothing is
removed from a project: an archive is only ever a copy. Putting one back
keeps whatever it would overwrite as a local backup first, so a restore
can itself be undone.
"""

import json
import os
import re
import threading
import time

from . import gdrive
from .config import config
from .nextcloud import NextcloudError

# Under Petacore's own corner of the Drive folder, so archives never show
# up as projects and a sync never walks into them.
ARCHIVES = "archives"
# What a label may keep once it becomes part of a folder name. Letters of
# any alphabet are welcome; the separators Drive and rclone care about are
# not, and neither is a leading dot.
_KEEP = re.compile(r"[^\w .()–—-]+", re.UNICODE)
MAX_NOTE = 40


class ArchiveError(Exception):
    pass


def _on_nextcloud() -> bool:
    from . import ncsync
    return ncsync.provider() == "nextcloud"


def connected() -> bool:
    """Is the place archives go to ready?"""
    if _on_nextcloud():
        from . import ncsync
        return ncsync.active()
    return gdrive.connected()


def _checked(project_name: str) -> str:
    try:
        return gdrive.check_name(project_name)
    except gdrive.DriveError:
        raise ArchiveError("bad-name")


def _root(project_name: str) -> str:
    return (f"{gdrive.REMOTE}:{gdrive.DRIVE_FOLDER}/{gdrive.SYSTEM_FOLDER}"
            f"/{ARCHIVES}/{_checked(project_name)}")


def clean_note(note: str) -> str:
    """A label the user typed, made safe to carry in a folder name."""
    note = _KEEP.sub(" ", (note or "").replace("\n", " "))
    note = re.sub(r"\s+", " ", note).strip(" .")
    return note[:MAX_NOTE].strip()


def archive_id(when=None, note: str = "") -> str:
    stamp = time.strftime("%Y-%m-%d %H.%M.%S",
                          time.localtime(when or time.time()))
    note = clean_note(note)
    return f"{stamp} · {note}" if note else stamp


def _split_id(name: str):
    """(timestamp, note) for an archive folder name."""
    stamp, _, note = name.partition(" · ")
    return gdrive._stamp_time(stamp.strip()), note.strip()


def _filters(remote_source=False):
    args = []
    patterns = list(gdrive.EXCLUDES)
    if remote_source:
        # Drive keeps a couple of documents beside the project that this
        # computer does not have; they are not part of the site.
        patterns += gdrive.DRIVE_ONLY
    for pattern in patterns:
        args += ["--exclude", pattern]
    return args


# An archive is hundreds of small files going to a service that answers one
# request at a time per file, so the time is almost all waiting. These let
# rclone wait on many at once; the destination is a folder that does not
# exist yet, so there is nothing there worth listing first either.
FAST = ["--transfers", "16", "--checkers", "16",
        "--drive-chunk-size", "32M", "--drive-pacer-min-sleep", "40ms",
        "--retries", "3", "--low-level-retries", "20"]
# Taking a new archive writes into a folder that does not exist yet, so
# there is nothing on the far side worth listing first. Bringing one back
# is the opposite — the destination is full of files — so it keeps the
# listing and only gains the parallelism.
FAST_NEW = FAST + ["--no-traverse"]


def _drive_is_current(project_path: str, project_name: str) -> bool:
    """True when Drive's copy of the project is this computer's copy.

    Then the archive can be made inside Drive itself — Google copies the
    files on its own side and nothing travels over the connection, which
    turns minutes of uploading into a few seconds.
    """
    entry = gdrive._project_entry(project_path)
    if not entry:
        return False
    since = entry.get("drive_synced_at") or 0
    if not since:
        return False                     # never sent from here
    try:
        state, _info = gdrive.status(entry)
    except gdrive.DriveError:
        return False
    if state != "same":
        return False                     # another computer sent something
    return not gdrive.changed_here_since(project_path, since,
                                         entry.get("drive_files"))


def _measure(project_path: str):
    """How many files an archive of this project would hold, and how big."""
    files = bytes_ = 0
    skip = {".git", ".petacore", "__pycache__", "node_modules", ".venv"}
    for base, dirs, names in os.walk(project_path):
        dirs[:] = [d for d in dirs if d not in skip]
        for name in names:
            full = os.path.join(base, name)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            try:
                bytes_ += os.path.getsize(full)
            except OSError:
                continue
            files += 1
    return files, bytes_


def _encrypted(project_path: str) -> bool:
    from . import crypto
    for entry in config.get("projects") or []:
        if entry.get("path") == project_path:
            return crypto.is_encrypted(entry)
    return False


def preview(project_path: str, project_name: str = ""):
    """What the next archive would cost, for the page to say beforehand —
    including whether it can be made inside Drive, which is the difference
    between seconds and minutes."""
    files, bytes_ = _measure(project_path)
    if not project_name or not connected():
        quick = False
    elif _on_nextcloud():
        from . import ncarchive
        quick = ncarchive.current(project_path, project_name)
    else:
        quick = _drive_is_current(project_path, project_name)
    return {"files": files, "bytes": bytes_, "quick": quick}


def create(project_path: str, project_name: str, note: str = "",
           progress=None, of: str = "now") -> dict:
    """Copy the site into a new dated folder on Drive.

    A copy, never a move or a sync: the site stays exactly as it is and no
    earlier archive is touched, so this cannot lose a file. Returns the new
    archive's entry.

    `of` says which site:  "now" is this computer's, the one the user is
    looking at;  "drive" is the copy Drive holds this moment — what an
    upload is about to replace. The second never sends anything, because
    Google copies the files on its own side.
    """
    if not connected():
        raise ArchiveError("not-connected")
    if not os.path.isdir(project_path):
        raise ArchiveError("no-folder")
    if _encrypted(project_path):
        # An encrypted project reaches Drive unreadable on purpose. A plain
        # archive of it there would undo exactly that, so there is none.
        raise ArchiveError("encrypted")
    if _on_nextcloud():
        return _create_nc(project_path, project_name, note, progress, of)
    remote = (f"{gdrive.REMOTE}:{gdrive.DRIVE_FOLDER}/"
              f"{_checked(project_name)}")
    files = bytes_ = 0
    if of == "drive":
        gdrive.ensure_folder()
        if not gdrive._exists(remote):
            raise ArchiveError("not-on-drive")
    else:
        files, bytes_ = _measure(project_path)
        if not files:
            raise ArchiveError("empty")
        gdrive.ensure_folder()
    ident = archive_id(note=note)
    target = f"{_root(project_name)}/{ident}"
    if of == "drive" or _drive_is_current(project_path, project_name):
        args = ["copy", remote, target, "--create-empty-src-dirs"] \
            + _filters(remote_source=True)
    else:
        args = ["copy", project_path, target, "--create-empty-src-dirs"] \
            + _filters() + FAST_NEW
    gdrive._transfer(args, progress)
    entry = {"id": ident, "time": time.time(), "note": clean_note(note),
             "host": gdrive._host(), "files": files, "bytes": bytes_}
    try:
        gdrive._put_file(json.dumps(entry), f"{_root(project_name)}/"
                                            f"{ident}.json")
    except gdrive.DriveError:
        # The folder is the archive; the note beside it is a convenience.
        pass
    prune(project_name)
    return entry


def _create_nc(project_path, project_name, note, progress, of):
    """create(), on Nextcloud: a copy made on the server when its live copy
    is this computer's, the site sent from here otherwise."""
    from . import ncarchive
    _checked(project_name)
    ident = archive_id(note=note)
    if of != "drive":
        files, _bytes = _measure(project_path)
        if not files:
            raise ArchiveError("empty")
    try:
        if of == "drive" or ncarchive.current(project_path, project_name):
            listed = ncarchive.copy_live(project_name, ident)
        else:
            listed = ncarchive.upload(project_path, project_name, ident,
                                      progress)
    except NextcloudError as error:
        if str(error) == "not-found":
            raise ArchiveError("not-on-drive")
        if str(error) == "empty":
            raise ArchiveError("empty")
        raise
    entry = {"id": ident, "time": time.time(), "note": clean_note(note),
             "host": gdrive._host(), "files": len(listed),
             "bytes": sum(v[0] for v in listed.values())}
    ncarchive.write_note(project_name, ident, entry, listed)
    prune(project_name)
    return entry


# Nextcloud keeps the site in step every few seconds, so "before every
# upload" would mean an archive for every save. Instead the copy on the
# server is kept once a day, just before the first change of the day
# replaces it — and every change in between is kept anyway, with the files
# a sync replaced.
NC_ON_SYNC_HOURS = 24


def before_nc_push(project, note=""):
    """Nextcloud: archive the live copy before today's first change goes up,
    if the user asked for archives on sync. Never in the way of the push:
    whatever goes wrong here, the caller sends the change all the same."""
    path = project.get("path") or ""
    if not on_sync_due(path):
        return None
    if time.time() - float(project.get("nc_arch_at") or 0) \
            < NC_ON_SYNC_HOURS * 3600:
        return None
    try:
        entry = create(path, project["name"], note=note, of="drive")
    except (ArchiveError, NextcloudError, OSError):
        return None
    config.set_project_field(path, "nc_arch_at", time.time())
    return entry


# --------------------------------------------------------------------------- #
# Archiving in the background
#
# Taking an archive is minutes of copying, and the user should be free to
# change page or project meanwhile. So the work does not belong to a page:
# it is held here, in the one place both interfaces can reach, and a page
# that opens later simply asks what is already running.
# --------------------------------------------------------------------------- #
class Job:
    """One piece of archive work: taking an archive ("create"), putting one
    back ("restore") or bringing one down to this computer ("download").
    Read it from any thread; the fields are plain values written once by
    the worker and never rewritten."""

    def __init__(self, project_path, project_name, note, kind="create",
                 ident="", dest=""):
        self.path = project_path
        self.project = project_name
        self.note = note
        self.kind = kind
        self.ident = ident
        self.dest = dest
        self.percent = 0
        self.done = False
        self.error = None
        self.entry = None           # the new archive, for "create"
        self.result = None          # the folder or id, for the other two
        self.started = time.time()


# Keyed by the project's folder, not its name: two projects may share a
# name, and the work of one must never be reported as the other's.
_jobs = {}
_jobs_lock = threading.Lock()


def _key(project_path: str) -> str:
    return os.path.realpath(project_path or "")


def _work(job):
    try:
        def progress(percent):
            job.percent = percent
        if job.kind == "restore":
            job.result = restore(job.path, job.project, job.ident,
                                 progress=progress)
        elif job.kind == "download":
            job.result = download(job.project, job.ident, job.dest,
                                  progress=progress)
        else:
            job.entry = create(job.path, job.project, job.note,
                               progress=progress)
    except Exception as error:          # noqa: BLE001 - reported, not raised
        job.error = error
    finally:
        job.done = True


def start(project_path: str, project_name: str, note: str = "",
          kind: str = "create", ident: str = "", dest: str = "") -> Job:
    """Begin archive work and return straight away.

    It belongs to this module, not to a page, so it carries on when the
    user changes page or project. One piece at a time per project: asking
    again while something is running gives back the work already going, so
    a second click cannot start a second copy, nor a restore in the middle
    of an archive.
    """
    with _jobs_lock:
        running = _jobs.get(_key(project_path))
        if running is not None and not running.done:
            return running
        job = Job(project_path, project_name, note, kind, ident, dest)
        _jobs[_key(project_path)] = job
    thread = threading.Thread(target=_work, args=(job,), daemon=True)
    thread.start()
    return job


def job_for(project_path: str):
    """The archive work still running for this project folder, or None."""
    job = _jobs.get(_key(project_path))
    return job if job is not None and not job.done else None


def busy() -> bool:
    return any(not job.done for job in list(_jobs.values()))


def list_archives(project_name: str):
    """Every archive of this project, newest first.

    Each entry is a dict with id, time, note, host, files and bytes. The
    folder on Drive is the record: an archive whose note went missing is
    still listed, measured from what is actually in the folder.
    """
    if not connected():
        return []
    if _on_nextcloud():
        return _list_nc(project_name)
    try:
        gdrive.ensure_folder()
        out = gdrive._run(["lsjson", "-R", _root(project_name)], timeout=180)
        entries = json.loads(out)
    except (gdrive.DriveError, ValueError):
        return []

    notes, folders = {}, {}
    for entry in entries:
        path = entry.get("Path", "")
        if entry.get("IsDir"):
            if "/" not in path:
                folders.setdefault(path, [0, 0])
            continue
        head, _, rest = path.partition("/")
        if not rest:
            if head.endswith(".json"):
                notes[head[:-5]] = entry
            continue
        counted = folders.setdefault(head, [0, 0])
        counted[0] += 1
        counted[1] += int(entry.get("Size") or 0)

    found = []
    for name, (files, bytes_) in folders.items():
        when, note = _split_id(name)
        found.append({"id": name, "time": when or 0, "note": note,
                      "host": "", "files": files, "bytes": bytes_})
    for item in found:
        if item["id"] in notes:
            item["has_note"] = True
    # Fill in what the sidecars know (the computer, the user's own label,
    # the count at the time) without letting a missing one hide an archive.
    for item in found:
        meta = _read_note(project_name, item["id"]) if item.pop(
            "has_note", False) else None
        if meta:
            item["host"] = meta.get("host", "")
            item["note"] = meta.get("note", item["note"])
            item["time"] = meta.get("time") or item["time"]
    found.sort(key=lambda item: (item["time"], item["id"]), reverse=True)
    return found


def _list_nc(project_name):
    from . import ncarchive
    _checked(project_name)
    found = []
    for item in ncarchive.list_archives(project_name):
        when, note = _split_id(item["id"])
        meta = item.get("meta") or {}
        found.append({"id": item["id"], "time": meta.get("time") or when or 0,
                      "note": meta.get("note", note),
                      "host": meta.get("host", ""),
                      "files": meta.get("files") or item["files"],
                      "bytes": meta.get("bytes") or item["bytes"]})
    found.sort(key=lambda item: (item["time"], item["id"]), reverse=True)
    return found


def _read_note(project_name, ident):
    try:
        text = gdrive._run(["cat", f"{_root(project_name)}/{ident}.json"],
                           timeout=60)
        meta = json.loads(text)
        return meta if isinstance(meta, dict) else None
    except (gdrive.DriveError, ValueError):
        return None


def _safe_id(ident: str) -> str:
    """An archive name, checked before it goes into a remote path."""
    ident = (ident or "").strip()
    if (not ident or ident.startswith(".") or "/" in ident
            or ".." in ident or "\n" in ident):
        raise ArchiveError("bad-id")
    return ident


def download(project_name: str, ident: str, dest: str, progress=None) -> str:
    """Bring an archive down into a folder of its own on this computer."""
    ident = _safe_id(ident)
    folder = os.path.join(os.path.expanduser(dest),
                          f"{project_name} {ident}".replace("/", "-"))
    os.makedirs(folder, exist_ok=True)
    if _on_nextcloud():
        from . import ncarchive
        ncarchive.fetch(_checked(project_name), ident, folder, progress)
        return folder
    gdrive._transfer(["copy", f"{_root(project_name)}/{ident}", folder,
                      "--create-empty-src-dirs"] + FAST, progress)
    return folder


def _fresh_backup(project_path):
    """A backup folder no earlier backup is using. Named after the second,
    so a restore in the same second as another backup gets "(2)" rather
    than mixing its files into — or over — the other one's."""
    base = os.path.join(gdrive._local_backups(project_path), gdrive._stamp())
    folder, n = base, 2
    while os.path.lexists(folder) or os.path.lexists(folder + ".json"):
        folder = f"{base} ({n})"
        n += 1
    return folder


def restore(project_path: str, project_name: str, ident: str,
            progress=None) -> str:
    """Put an archive back over the project.

    Whatever it replaces is kept first as a local backup, listed on the
    Backups page like any other, so this can be undone. Files the project
    has and the archive does not are left alone — a restore adds and
    overwrites, it never empties a folder.
    """
    ident = _safe_id(ident)
    if not os.path.isdir(project_path):
        raise ArchiveError("no-folder")
    backup = _fresh_backup(project_path)
    if _on_nextcloud():
        from . import ncarchive
        if ncarchive.fetch(_checked(project_name), ident, project_path,
                           progress, keep=backup):
            gdrive._write_sidecar(backup, {"kind": "restore",
                                           "from": f"{ident}",
                                           "time": time.time()})
        return ident
    gdrive._transfer(["copy", f"{_root(project_name)}/{ident}", project_path,
                      "--create-empty-src-dirs",
                      "--backup-dir", backup] + FAST, progress)
    if os.path.isdir(backup):
        gdrive._write_sidecar(backup, {"kind": "restore",
                                       "from": f"{ident}",
                                       "time": time.time()})
    return ident


def remove(project_name: str, ident: str):
    """Delete one archive, folder and note together. Asked for explicitly:
    nothing in Petacore removes an archive on its own except the retention
    the user sets below."""
    ident = _safe_id(ident)
    if _on_nextcloud():
        from . import ncarchive
        ncarchive.remove(_checked(project_name), ident)
        return
    gdrive._run(["purge", f"{_root(project_name)}/{ident}"], timeout=600)
    try:
        gdrive._run(["deletefile", f"{_root(project_name)}/{ident}.json"],
                    timeout=120)
    except gdrive.DriveError:
        pass


def prune(project_name: str, keep=None):
    """Keep only the newest `keep` archives. 0 (the default) keeps them all,
    so archives never disappear unless the user asks for a limit."""
    if keep is None:
        keep = config.get("site_archive_keep") or 0
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        return 0
    if keep <= 0:
        return 0
    extra = list_archives(project_name)[keep:]
    gone = 0
    for item in extra:
        try:
            remove(project_name, item["id"])
            gone += 1
        except (ArchiveError, gdrive.DriveError, NextcloudError):
            break
    return gone


def on_sync_due(project_path: str) -> bool:
    """Whether an upload to Drive should archive the site first."""
    from . import stats
    return bool(config.get("site_archive_on_sync")
                and not _encrypted(project_path)
                and stats.quick_web_check(project_path))
