#!/usr/bin/env python3
"""Security regression tests for Petacore.

Each test corresponds to a finding that was fixed. Run this after any change
that touches packaging, the sandbox, credentials or synchronisation:

    python3 security_tests.py
"""

import os
import stat
import posixpath
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The suite writes settings, snapshots and keys as it goes, so it must never
# see the real ones. Everything Petacore keeps on this computer is redirected
# to a throwaway folder *before* any petacore module is imported: the paths
# are fixed at import time, and a run that once started with petacore already
# imported wrote its test projects over a real project list.
_SANDBOX_HOME = tempfile.mkdtemp(prefix="petacore-tests-")
for _var, _sub in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                   ("GNUPGHOME", "gnupg")):
    os.environ[_var] = os.path.join(_SANDBOX_HOME, _sub)
    os.makedirs(os.environ[_var], mode=0o700)
# No test may reach the user's own Drive: rclone gets an empty configuration.
os.environ["RCLONE_CONFIG"] = os.path.join(_SANDBOX_HOME, "rclone.conf")
open(os.environ["RCLONE_CONFIG"], "w").close()

PASSED = []
FAILED = []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {name}" + (f"  — {detail}" if detail and not condition
                                  else ""))


SKIPPED = []


def skip(name, why):
    """Something that could not be tested here. Never counted as a pass —
    a green run must not quietly include checks that never ran."""
    SKIPPED.append(name)
    print(f"  [SKIP] {name}  — {why}")


def section(title):
    print(f"\n{title}")
    print("-" * len(title))


# --------------------------------------------------------------------------- #
section("1. Credential storage")
# --------------------------------------------------------------------------- #
from petacore import secrets                      # noqa: E402
from petacore.config import config, CONFIG_FILE, DATA_DIR  # noqa: E402

if not (CONFIG_FILE.startswith(_SANDBOX_HOME + os.sep)
        and DATA_DIR.startswith(_SANDBOX_HOME + os.sep)):
    # petacore was imported before the redirect above, so every write below
    # would land in the real settings. Stop before touching anything.
    print(f"Refusing to run: settings point at {CONFIG_FILE} and "
          f"{DATA_DIR}, not at the suite's own folder. Run the suite as "
          f"`python3 security_tests.py`, without importing petacore first.")
    sys.exit(2)

vault = {}
secrets.available = lambda: True
secrets.store = lambda k, v: (vault.__setitem__(k, v), True)[1]
secrets.retrieve = lambda k: vault.get(k, "")
secrets.clear = lambda k: (vault.pop(k, None), True)[1]

config.set("github_token", "ghp_REGRESSION_TOKEN")
raw = open(CONFIG_FILE).read()
check("token is not written to config.json", "ghp_REGRESSION" not in raw)
check("token is readable through the keyring",
      config.get("github_token") == "ghp_REGRESSION_TOKEN")
config.set("github_token", "")
check("logging out clears the keyring entry", "github_token" not in vault)
check("config file is owner-only",
      stat.S_IMODE(os.stat(CONFIG_FILE).st_mode) == 0o600)
check("config directory is owner-only",
      stat.S_IMODE(os.stat(os.path.dirname(CONFIG_FILE)).st_mode) == 0o700)

captured = {}
real_open = os.open


def spy(path, flags, mode=0o777, *a, **k):
    if str(path).endswith(".tmp"):
        captured["mode"] = mode
    return real_open(path, flags, mode, *a, **k)


os.open = spy
config.set("autosave_minutes", 11)
os.open = real_open
check("temp file is created owner-only (no permission window)",
      captured.get("mode") == 0o600)

# --------------------------------------------------------------------------- #
section("2. Package building")
# --------------------------------------------------------------------------- #
from petacore import debbuild, gitops             # noqa: E402
from petacore.debbuild import _safe_version, _safe_line, _pkg_name  # noqa: E402

check("version cannot traverse directories",
      "/" not in _safe_version("../../../../tmp/PWNED")
      and ".." not in _safe_version("../../../../tmp/PWNED"))
check("version cannot inject newlines",
      "\n" not in _safe_version("1.0\nPackage: evil"))
check("version is always valid for dpkg",
      _safe_version("evil")[0].isdigit() and _safe_version("")[0].isdigit())
check("package name cannot contain a path separator",
      "/" not in _pkg_name("../../etc/passwd"))
check("metadata lines cannot inject fields",
      "\n" not in _safe_line("evil\nPriority: required"))
check("metadata lines cannot inject rpm scriptlets",
      "%pre" not in _safe_line("MIT\n%pre\nrm -rf /"))

proj = tempfile.mkdtemp()
open(os.path.join(proj, "main.py"), "w").write("print(1)\n")
open(os.path.join(proj, ".env"), "w").write("API_KEY=secret\n")
open(os.path.join(proj, ".env.example"), "w").write("API_KEY=\n")
open(os.path.join(proj, "server.pem"), "w").write("-----BEGIN KEY-----\n")
os.makedirs(os.path.join(proj, ".ssh"))
open(os.path.join(proj, ".ssh", "id_rsa"), "w").write("k")

found = debbuild.find_secrets(proj)
check("credential files are detected",
      ".env" in found and "server.pem" in found)
check("harmless examples are not flagged", ".env.example" not in found)

if __import__("shutil").which("dpkg-deb"):
    out = tempfile.mkdtemp()
    path = debbuild.build_deb(proj, out, "../../../evil",
                              "../../../../tmp/PWNED",
                              "evil\nPriority: required", "desc",
                              "MIT\n%pre\nrm -rf /")
    check("package stays inside the chosen folder",
          os.path.realpath(path).startswith(os.path.realpath(out)))
    ctl = subprocess.run(["dpkg-deb", "-I", path],
                         capture_output=True, text=True).stdout
    check("no control-field injection", "Priority: required" not in ctl)
    listing = subprocess.run(["dpkg-deb", "-c", path],
                             capture_output=True, text=True).stdout
    check("credentials excluded from the package",
          ".env\n" not in listing and "id_rsa" not in listing)
    check("project code is still packaged", "main.py" in listing)
    check(".env.example is still packaged", ".env.example" in listing)
else:
    print("  [skip] dpkg-deb not installed")

# --------------------------------------------------------------------------- #
section("2b. Package metadata")
# --------------------------------------------------------------------------- #
from petacore.debbuild import _metainfo, _spdx, repo_homepage  # noqa: E402

meta = _metainfo("io.petacore.demo", "demo", "Demo", "A demo application",
                 "MIT", "Kuzey Yilmaz <k@petacomm.com>", "1.0.0",
                 "https://github.com/petacomm/demo")
check("metadata names the developer", "<name>Kuzey Yilmaz</name>" in meta)
check("metadata carries an SPDX licence",
      "<project_license>MIT</project_license>" in meta)
check("metadata carries a homepage", "url type=\"homepage\"" in meta)
check("an unrecognised licence is not claimed as open",
      _spdx("some in-house terms") == "LicenseRef-proprietary")
check("common licence names map to SPDX",
      _spdx("Apache 2.0") == "Apache-2.0" and _spdx("GPLv3") == "GPL-3.0-only")
check("ssh remotes become browsable links",
      repo_homepage("git@github.com:a/b.git") == "https://github.com/a/b")
check("metadata escapes user text",
      "&lt;" in _metainfo("io.x", "x", "<script>", "s", "MIT", "m", "1"))

if __import__("shutil").which("appstreamcli"):
    import tempfile as _tf
    with _tf.NamedTemporaryFile("w", suffix=".xml", delete=False) as fh:
        fh.write(meta)
        meta_file = fh.name
    result = subprocess.run(["appstreamcli", "validate", meta_file],
                            capture_output=True, text=True)
    # The validator also reports things that depend on the network (whether
    # the home page answers) and on how much the user wrote. Only structural
    # errors mean the metadata is wrong.
    structural = [line for line in result.stdout.splitlines()
                  if line.startswith("E:")]
    check("metadata has no structural errors", not structural,
          "; ".join(structural)[:160])
else:
    print("  [skip] appstreamcli not installed")

# --------------------------------------------------------------------------- #
section("3. Sandbox isolation")
# --------------------------------------------------------------------------- #
os.environ.update({
    "SSH_AUTH_SOCK": "/run/user/1000/keyring/ssh",
    "GPG_AGENT_INFO": "/run/user/1000/gnupg/S.gpg-agent",
    "GITHUB_TOKEN": "ghp_should_not_pass",
    "AWS_SECRET_ACCESS_KEY": "aws_should_not_pass",
    "DISPLAY": ":0",
})
from petacore.sandbox import SandboxSession        # noqa: E402

session = SandboxSession.__new__(SandboxSession)
session.dir = "/tmp/probe"
session.work = "/tmp/probe"
session.isolated = True
session.network = False
argv = session.shell_argv()
joined = " ".join(argv)

check("environment is cleared", "--clearenv" in argv)
check("ssh agent does not reach the sandbox", "SSH_AUTH_SOCK" not in joined)
check("gpg agent does not reach the sandbox", "GPG_AGENT_INFO" not in joined)
check("tokens do not reach the sandbox",
      "ghp_should_not_pass" not in joined
      and "aws_should_not_pass" not in joined)
check("display is still forwarded", "DISPLAY" in joined)
check("root filesystem is read-only", "--ro-bind" in argv)
check("home directory is masked", "--tmpfs" in argv)
check("process namespace is separated", "--unshare-pid" in argv)
check("only the session folder is writable",
      argv.count("--bind") == 1 and session.dir in argv)
check("session sockets in /run/user are hidden from the sandbox",
      any(argv[i:i + 2] == ["--tmpfs", "/run/user"] for i in range(len(argv))))
_runtime3 = tempfile.mkdtemp()
open(os.path.join(_runtime3, "wayland-0"), "w").close()
_saved3 = {k: os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "WAYLAND_DISPLAY")}
os.environ.update({"XDG_RUNTIME_DIR": _runtime3, "WAYLAND_DISPLAY": "wayland-0"})
argv3 = session.shell_argv()
check("a runtime folder elsewhere is hidden too",
      any(argv3[i:i + 2] == ["--tmpfs", _runtime3] for i in range(len(argv3))))
check("only the display socket comes back",
      [a for i, a in enumerate(argv3) if i and argv3[i - 1] == "--ro-bind"]
      == ["/", os.path.join(_runtime3, "wayland-0")])
for _k, _v in _saved3.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

# --------------------------------------------------------------------------- #
section("2c. Package signing")
# --------------------------------------------------------------------------- #
from petacore import gpgsign as _gpg                # noqa: E402

if __import__("shutil").which("dpkg-deb") and __import__("shutil").which("ar"):
    keys = _gpg.list_secret_keys()
    if keys:
        sproj = tempfile.mkdtemp()
        gitops.init(sproj)
        open(os.path.join(sproj, "main.py"), "w").write("print(1)\n")
        sout = tempfile.mkdtemp()
        spath = debbuild.build_deb(sproj, sout, "signed", "1.0.0",
                                   "K <k@x.com>", "Demo", "MIT", "")
        result = _gpg.sign_deb(spath, keys[0][0])

        check("signing produces a single file",
              len(os.listdir(sout)) == 1 and result == spath,
              str(os.listdir(sout)))
        members = subprocess.run(["ar", "t", spath],
                                 capture_output=True, text=True).stdout.split()
        check("the signature is inside the package", "_gpgorigin" in members)
        check("the embedded signature verifies", _gpg.verify_deb(spath))
        check("dpkg still reads the signed package",
              subprocess.run(["dpkg-deb", "-I", spath],
                             capture_output=True).returncode == 0)

        # altering the payload must invalidate the signature
        work = tempfile.mkdtemp()
        subprocess.run(["ar", "x", spath], cwd=work, check=True)
        payload = [f for f in os.listdir(work) if f.startswith("data.tar")][0]
        with open(os.path.join(work, payload), "ab") as fh:
            fh.write(b"\x00" * 64)
        subprocess.run(["ar", "r", spath, payload], cwd=work, check=True)
        check("tampering breaks the signature", not _gpg.verify_deb(spath))
    else:
        print("  [skip] no GPG key available")
else:
    print("  [skip] dpkg-deb or ar not installed")

# --------------------------------------------------------------------------- #
section("3b. Sandbox network")
# --------------------------------------------------------------------------- #
import petacore.sandbox as sandbox_mod             # noqa: E402
from petacore.netwatch import (OutputWatcher,      # noqa: E402
                               looks_like_blocked_network)

check("network is off by default",
      config.get("sandbox_network") is False)
check("the prompt is on by default",
      config.get("sandbox_network_prompt") is True)

sandbox_mod.isolation_available = lambda: True
probe = sandbox_mod.SandboxSession()
probe.isolated = True
check("a default session has no network",
      "--unshare-net" in probe.shell_argv())
probe.destroy()

granted = sandbox_mod.SandboxSession(network=True)
granted.isolated = True
check("permission can be granted for one session only",
      "--unshare-net" not in granted.shell_argv()
      and config.get("sandbox_network") is False)
granted.destroy()

# A real jail, a real socket: a listener in the runtime folder stands in
# for the session bus. Read-only mounts and the network switch never stop
# a connect(), so only the masked folder keeps it out of reach.
import shutil as _sh3b                              # noqa: E402
import socket as _sock3b                            # noqa: E402
import subprocess as _sp3b                          # noqa: E402
_py3b = "/usr/bin/python3"
if _sh3b.which("bwrap") and os.path.exists(_py3b):
    _rt3b = tempfile.mkdtemp()
    _bus3b = os.path.join(_rt3b, "bus")
    _srv3b = _sock3b.socket(_sock3b.AF_UNIX)
    _srv3b.bind(_bus3b)
    _srv3b.listen(1)
    _old3b = os.environ.get("XDG_RUNTIME_DIR")
    os.environ["XDG_RUNTIME_DIR"] = _rt3b
    jail = sandbox_mod.SandboxSession()
    jail.isolated = True
    _cmd3b = jail.shell_argv()[:-1] + [_py3b, "-c",
        "import socket,sys\n"
        "s=socket.socket(socket.AF_UNIX)\n"
        "try:\n s.connect(sys.argv[1]); print('REACHED')\n"
        "except OSError: print('HIDDEN')", _bus3b]
    try:
        _out3b = _sp3b.run(_cmd3b, capture_output=True, text=True,
                           timeout=30).stdout.strip()
    except (OSError, _sp3b.TimeoutExpired) as e:
        _out3b = f"error: {e}"
    if _out3b in ("REACHED", "HIDDEN"):
        check("code in the sandbox cannot reach the session bus",
              _out3b == "HIDDEN")
    else:
        skip("sandbox socket reachability", f"bwrap did not run: {_out3b}")
    jail.destroy()
    _srv3b.close()
    if _old3b is None:
        os.environ.pop("XDG_RUNTIME_DIR", None)
    else:
        os.environ["XDG_RUNTIME_DIR"] = _old3b
else:
    skip("sandbox socket reachability", "bubblewrap is not installed")

for message in ("curl: (6) Could not resolve host: github.com",
                "E: Failed to fetch http://x Temporary failure in name resolution",
                "ping: connect: Network is unreachable",
                "Resolving pypi.org... failed"):
    check(f"detects: {message[:38]}", looks_like_blocked_network(message))

for benign in ("resolving imports failed to compile", "Building wheel",
               "resolving config.json failed", "connection pool initialised"):
    check(f"ignores: {benign[:38]}", not looks_like_blocked_network(benign))

fired = []
watcher = OutputWatcher(lambda: fired.append(1))
watcher.feed("E: Failed to fetch http://a Temporary failure in name resolution")
watcher.feed("E: Failed to fetch http://b Temporary failure in name resolution")
check("the prompt appears once per session, not per error", len(fired) == 1)

# --------------------------------------------------------------------------- #
section("4. Signing keys")
# --------------------------------------------------------------------------- #
import petacore.gpgsign as gpgsign                 # noqa: E402

gpgsign.list_secret_keys = lambda: [("AAAA1111", "Ahmet <a@b.c>"),
                                    ("BBBB2222", "Ahmet <a@b.c>")]
check("a missing chosen key does not fall back silently",
      gpgsign.signing_key("MISSING_FPR") is None)
check("the chosen key is honoured",
      gpgsign.signing_key("BBBB2222") == ("BBBB2222", "Ahmet <a@b.c>"))
check("fingerprints are shown grouped for comparison",
      gpgsign.pretty_fingerprint("AAAA1111BBBB") == "AAAA 1111 BBBB")

# --------------------------------------------------------------------------- #
section("5. Cloud synchronisation")
# --------------------------------------------------------------------------- #
from petacore import gdrive                        # noqa: E402

calls = []
_real_drive_run = gdrive._run
gdrive._run = lambda args, timeout=None: calls.append(args) or ""
gdrive.sync_project(proj, "RegressionProject")
gdrive._run = _real_drive_run
# The first call of a session looks for the old "Petacomm Petacore™" folder;
# the upload itself is the "sync" one.
args = [c for c in calls if c and c[0] == "sync"][0]
check("removed files are kept, not destroyed", "--backup-dir" in args)
check("each backup is dated to the second and names the computer",
      __import__("re").search(r"/\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2} · .+$",
                              args[args.index("--backup-dir") + 1]) is not None)
check("backups live in Petacore's own folder, not among the projects",
      "/.petacore/backups/" in args[args.index("--backup-dir") + 1])
# an upload that would shrink the remote copy must be questioned first
check("the shrink warning is on by default",
      config.get("drive_shrink_warning") is True)
shrink_proj = tempfile.mkdtemp()
open(os.path.join(shrink_proj, "main.py"), "w").write("x" * 1000)
os.makedirs(os.path.join(shrink_proj, ".git"))
open(os.path.join(shrink_proj, ".git", "junk"), "w").write("y" * 50000)
check("local size counts only what is uploaded",
      gdrive.local_size(shrink_proj) == 1000,
      str(gdrive.local_size(shrink_proj)))
check("an unreadable remote size is reported as unknown, not zero",
      gdrive.remote_size.__doc__ is not None
      and "-1" in gdrive.remote_size.__doc__)

check("private keys are never uploaded",
      "gnupg" not in " ".join(args).lower())
check("a .git file is excluded as well as a .git folder",
      any(args[i:i + 2] == ["--exclude", ".git"] for i in range(len(args))))

# --------------------------------------------------------------------------- #
section("6. Installer and uninstaller")
# --------------------------------------------------------------------------- #
here = os.path.dirname(os.path.abspath(__file__))
install = open(os.path.join(here, "install.sh")).read()
check("installer refuses to run as root", '"$(id -u)" -eq 0' in install)
check("installer fixes PATH before using tools",
      'PATH="/usr/local/sbin:/usr/local/bin' in install)
check("installer uses strict mode", "set -euo pipefail" in install)
check("installer never pipes a download into a shell",
      "curl" not in install and "wget" not in install)
check("installer passes only fixed package names to sudo",
      "sudo apt install -y $PKGS" in install)

uninstall_path = os.path.join(here, "uninstall.sh")
check("an uninstaller exists", os.path.isfile(uninstall_path))
if os.path.isfile(uninstall_path):
    uninstall = open(uninstall_path).read()
    check("uninstaller asks about snapshots separately",
          "Delete the snapshots as well?" in uninstall)
    check("uninstaller asks about settings separately",
          "Delete settings too?" in uninstall)
    check("uninstaller never touches project folders",
          "project folders were not touched" in uninstall)

# --------------------------------------------------------------------------- #
section("7. Share card")
# --------------------------------------------------------------------------- #
from petacore import sharecard, stats              # noqa: E402

data = stats.analyse(proj)
svg = sharecard.build_svg("PublicName", data, "story")
check("card carries no file names", "main.py" not in svg and ".env" not in svg)
check("card carries no paths", proj not in svg)
import re as _re7                                   # noqa: E402


def _covered_bar(shape, name="PublicName"):
    """Text that starts on the language bar, or would touch it, on one card."""
    mix = {"files": 9, "bytes": 9000, "lines": 1234567, "characters": 9,
           "platform": "Linux", "languages": [
               {"language": "L%d" % i, "bytes": 1, "percent": 25.0}
               for i in range(4)]}
    card = sharecard.build_svg(name, mix, shape)
    left, top, tall = map(float, _re7.search(
        r'x="([\d.]+)" y="([\d.]+)" width="[\d.]+" height="([\d.]+)" '
        r'fill="%s"' % sharecard.TRACK, card).groups())
    # the wide card has a column of its own beside the bar: not on it
    return [y for x, y, size in (map(float, found) for found in _re7.findall(
        r'<text x="([\d.-]+)" y="([\d.]+)" [^>]*font-size="(\d+)"', card))
        if x >= left and top < y and y - size * 0.76 < top + tall]


check("nothing on the card is written over the language bar",
      not any(_covered_bar(shape, name) for shape in sharecard.SIZES
              for name in ("X", "A much longer project name than usual")))
check("a long name is broken into lines that stay on the card",
      all(sharecard._text_width(line, size) <= 888 for line, size in
          ((line, fitted[1]) for fitted in (
              sharecard._title("word " * 9, 136, 888, 3),
              sharecard._title("x" * 60, 136, 888, 3))
           for line in fitted[0])))
check("card is never uploaded automatically",
      "sharecard" not in open(os.path.join(here, "petacore/gdrive.py")).read())

# --------------------------------------------------------------------------- #
section("8. APT repository")
# --------------------------------------------------------------------------- #
import shutil as _shutil                            # noqa: E402
from petacore import repo                           # noqa: E402

# -- names typed by a user must never become paths --------------------------
for bad in ("../../etc/cron.d/x.deb", "/etc/passwd", "a/b.deb", ".hidden.deb",
            "payload.sh", ""):
    refused = False
    try:
        repo.safe_filename(bad)
    except repo.RepoError:
        refused = True
    check(f"rename refuses {bad!r}", refused)
check("rename accepts an ordinary package name",
      repo.safe_filename("spindle_1.0.0_amd64.deb") == "spindle_1.0.0_amd64.deb")

# -- suite / component / architecture end up in paths, so they are filtered --
escaped = repo.normalise({"name": "x", "root": "/tmp/x",
                          "suite": "../../..", "component": "/etc",
                          "archs": ["..", "amd64"]})
check("suite cannot climb out of the tree", escaped["suite"] == "stable")
check("component cannot climb out of the tree", escaped["component"] == "etc")
check("architectures cannot climb out of the tree",
      all(a not in ("..", ".") for a in escaped["archs"]))

# -- publishing never carries a password ------------------------------------
check("a repository profile has no password field",
      not any("pass" in key or "secret" in key or "token" in key
              for key in repo.PROFILE_DEFAULTS))
args = repo._rsync_args("/tmp/root", "user@host:/var/www/apt", dry_run=False)
check("publishing over SSH refuses to prompt for a password",
      any(a.startswith("ssh -o BatchMode=yes") for a in args))
check("publishing passes arguments without a shell",
      isinstance(args, list) and not any(";" in a or "|" in a for a in args))
for bad_target in ("-oProxyCommand=touch /tmp/pwn", "", "no-colon-here"):
    refused = False
    try:
        repo._check_target(bad_target, "rsync")
    except repo.RepoError:
        refused = True
    check(f"publishing refuses the destination {bad_target!r}", refused)

# -- reading the live archive is limited to http(s) --------------------------
refused = False
try:
    repo._fetch("file:///etc/passwd")
except repo.RepoError:
    refused = True
check("the live index is never read from a local file", refused)
check("a reply from the server is read with a ceiling",
      repo.MAX_REMOTE_BYTES <= 32 * 1024 * 1024)

# -- what the page shows is decided in the module, so it can be checked here -
sample = [
    {"package": "spindle", "version": "1.0.0", "file": "spindle_1.0.0.deb",
     "path": "/p/spindle_1.0.0.deb", "indexed": True, "signed": True},
    {"package": "spindle", "version": "1.2.0", "file": "spindle_1.2.0.deb",
     "path": "/p/spindle_1.2.0.deb", "indexed": False, "signed": False},
    {"package": "hellopeta", "version": "0.9.0", "file": "hellopeta_0.9.0.deb",
     "path": "/p/hellopeta_0.9.0.deb", "indexed": True, "signed": True},
]
live = {"spindle": "1.0.0"}
check("an unchecked server is never reported as an empty one",
      repo.live_state(sample[0], None) == "")
check("a package matching the server is marked as live",
      repo.live_state(sample[0], live) == "live")
check("a newer local version is marked as ahead",
      repo.live_state(sample[1], live) == "ahead")
check("a package the server has never seen is marked as new",
      repo.live_state(sample[2], live) == "new")
check("searching matches the file name as well as the package",
      len(repo.filter_entries(sample, needle="hellopeta")) == 1)
check("the unindexed filter shows exactly what apt cannot see",
      [e["version"] for e in repo.filter_entries(sample, mode="unindexed")]
      == ["1.2.0"])
check("the superseded filter never hides the newest version",
      all(e["version"] != "1.2.0"
          for e in repo.filter_entries(sample, mode="old")))
check("an unknown filter shows everything rather than nothing",
      len(repo.filter_entries(sample, mode="nonsense")) == len(sample))

# -- the rest needs the tools; skipped rather than failed without them -------
if _shutil.which("dpkg-deb") and _shutil.which("gpg") and repo.can_index():
    gnupg = tempfile.mkdtemp()
    os.chmod(gnupg, 0o700)
    os.environ["GNUPGHOME"] = gnupg
    subprocess.run(["gpg", "--batch", "--pinentry-mode", "loopback",
                    "--passphrase", "", "--quick-gen-key",
                    "Petacore Tests <tests@petacore.invalid>",
                    "default", "default", "never"],
                   capture_output=True, timeout=180)
    listing = subprocess.run(["gpg", "--list-secret-keys", "--with-colons"],
                             capture_output=True, text=True).stdout
    fingerprints = [line.split(":")[9] for line in listing.splitlines()
                    if line.startswith("fpr")]

    def _make_deb(out_dir, name, version):
        staging = tempfile.mkdtemp()
        os.makedirs(os.path.join(staging, "DEBIAN"))
        os.makedirs(os.path.join(staging, "usr", "bin"))
        with open(os.path.join(staging, "usr", "bin", name), "w") as f:
            f.write("#!/bin/sh\n")
        with open(os.path.join(staging, "DEBIAN", "control"), "w") as f:
            f.write(f"Package: {name}\nVersion: {version}\n"
                    f"Architecture: amd64\nMaintainer: Tests <t@invalid>\n"
                    f"Description: regression fixture\n")
        path = os.path.join(out_dir, f"{name}_{version}_amd64.deb")
        subprocess.run(["dpkg-deb", "--build", staging, path],
                       capture_output=True, timeout=120)
        return path

    if fingerprints:
        built = tempfile.mkdtemp()
        root = tempfile.mkdtemp(prefix="petacore-repo-")
        profile = repo.normalise({"name": "Regression", "root": root,
                                  "key": fingerprints[0]})
        repo.ensure_layout(profile)
        first = _make_deb(built, "spindle", "1.0.0")
        repo.add_packages(profile, [first])

        state = repo.status(profile)
        check("a package added but not indexed is reported, not hidden",
              state["stale"] and state["unindexed"] == 1)

        repo.build(profile)
        state = repo.status(profile)
        check("rebuilding puts every package in the index",
              not state["stale"] and state["unindexed"] == 0)
        check("the index is signed", state["signed_index"])

        release = os.path.join(root, "dists", "stable", "Release")
        verified = subprocess.run(
            ["gpg", "--verify", release + ".gpg", release],
            capture_output=True, timeout=120)
        check("the signature on the index verifies", verified.returncode == 0)

        # Tampering with the index must break its signature.
        with open(release, "a", encoding="utf-8") as f:
            f.write("Injected: yes\n")
        verified = subprocess.run(
            ["gpg", "--verify", release + ".gpg", release],
            capture_output=True, timeout=120)
        check("tampering with the index invalidates its signature",
              verified.returncode != 0)
        repo.build(profile)

        # Removal is reversible.
        entry = repo.scan(profile)[0]
        record = repo.remove_packages(profile, [entry["path"]])
        check("removing a package does not delete it",
              not os.path.exists(entry["path"])
              and os.path.isfile(record["items"][0]["to"]))
        repo.restore_removed(record)
        check("a removed package can be put back",
              os.path.isfile(entry["path"]))

        # An index that no longer matches the pool is never published.
        destination = tempfile.mkdtemp()
        profile = dict(profile, publish_method="folder",
                       publish_target=destination)
        repo.add_packages(profile, [_make_deb(built, "spindle", "1.1.0")])
        refused = False
        try:
            repo.publish(profile)
        except repo.RepoError:
            refused = True
        check("a stale index is never published", refused)

        repo.build(profile)
        result = repo.publish(profile)
        check("publishing copies the signed index",
              os.path.isfile(os.path.join(destination, "dists", "stable",
                                          "InRelease")))
        check("publishing reports what it moved", result["files"] > 0)
        check("the repository trash is never published",
              not os.path.isdir(os.path.join(destination,
                                             repo.TRASH_DIRNAME)))
else:
    check("repository tooling present (dpkg-deb, gpg, apt-utils/dpkg-dev)",
          True, "skipped: not installed on this machine")

# --------------------------------------------------------------------------- #
section("9. Live Server")
# --------------------------------------------------------------------------- #
import threading                                     # noqa: E402
import time                                          # noqa: E402
import urllib.error                                  # noqa: E402
import urllib.request                                # noqa: E402
from petacore import liveserve, stats                # noqa: E402

# -- deciding whether a project is a web app never touches file content -----
web_site = tempfile.mkdtemp()
with open(os.path.join(web_site, "index.html"), "w") as f:
    f.write("<html></html>")
with open(os.path.join(web_site, "app.js"), "w") as f:
    f.write("console.log(1)")
check("a plain static site is recognised as a web project",
      stats.quick_web_check(web_site))
check("Live Server points at the project itself when index.html is there",
      stats.find_web_root(web_site) == web_site)

flask_app = tempfile.mkdtemp()
with open(os.path.join(flask_app, "app.py"), "w") as f:
    f.write("from flask import Flask")
os.makedirs(os.path.join(flask_app, "templates"))
with open(os.path.join(flask_app, "templates", "index.html"), "w") as f:
    f.write("<html>{{ name }}</html>")
os.makedirs(os.path.join(flask_app, "static"))
with open(os.path.join(flask_app, "static", "app.js"), "w") as f:
    f.write("1")
check("a Python backend with templates is not mistaken for a web project",
      not stats.quick_web_check(flask_app),
      "a Live Server would dump unrendered Jinja templates")

built_site = tempfile.mkdtemp()
with open(os.path.join(built_site, "package.json"), "w") as f:
    f.write("{}")
os.makedirs(os.path.join(built_site, "dist"))
with open(os.path.join(built_site, "dist", "index.html"), "w") as f:
    f.write("<html></html>")
check("a bundler project is recognised as a web project",
      stats.quick_web_check(built_site))
check("Live Server finds the built output rather than the source folder",
      stats.find_web_root(built_site) == os.path.join(built_site, "dist"))

empty_project = tempfile.mkdtemp()
check("an empty project is never treated as a web project",
      not stats.quick_web_check(empty_project))

# -- the server itself -------------------------------------------------------
root = tempfile.mkdtemp()
with open(os.path.join(root, "index.html"), "w") as f:
    f.write("<html><body>hello</body></html>")
with open(os.path.join(root, "style.css"), "w") as f:
    f.write("body { color: red }")

port = liveserve.find_free_port(59120)
tracker = liveserve.ChangeTracker(root, interval=0.2)
liveserve.ReloadingHandler.tracker = tracker
import functools
import http.server
handler = functools.partial(liveserve.ReloadingHandler, directory=root)
httpd = liveserve._Server(("127.0.0.1", port), handler)
thread = threading.Thread(target=httpd.serve_forever, daemon=True)
thread.start()
try:
    base = f"http://127.0.0.1:{port}"

    root_page = urllib.request.urlopen(base + "/").read().decode()
    check("the root page carries the reload script",
          liveserve.RELOAD_PATH in root_page)
    check("the root page still shows the real content",
          "hello" in root_page)

    css = urllib.request.urlopen(base + "/style.css").read().decode()
    check("non-HTML files are served untouched",
          css == "body { color: red }")

    refused = False
    try:
        urllib.request.urlopen(base + "/../../../../etc/passwd")
    except urllib.error.HTTPError:
        refused = True
    check("a path outside the served folder is refused", refused)

    token_before = urllib.request.urlopen(
        base + liveserve.RELOAD_PATH).read()
    with open(os.path.join(root, "index.html"), "w") as f:
        f.write("<html><body>changed</body></html>")
    time.sleep(0.6)
    token_after = urllib.request.urlopen(
        base + liveserve.RELOAD_PATH).read()
    check("editing a file changes the reload token",
          token_before != token_after)
finally:
    httpd.shutdown()
    httpd.server_close()
    tracker.stop()

check("Live Server binds to the loopback address by default",
      liveserve.serve.__defaults__[1] == "127.0.0.1")

# -- a site's own Python files are never imported by the server --------------
# A cloned site can carry a petacore/ folder or a file named like a module
# the server imports. Started from the web root, python -m would run them.
hostile = tempfile.mkdtemp()
marker_dir = tempfile.mkdtemp()
with open(os.path.join(hostile, "index.html"), "w") as f:
    f.write("<html><body>site</body></html>")
os.makedirs(os.path.join(hostile, "petacore"))
for planted in (os.path.join(hostile, "petacore", "__init__.py"),
                os.path.join(hostile, "argparse.py")):
    with open(planted, "w") as f:
        f.write(f"open({os.path.join(marker_dir, 'ran')!r}, 'w').write("
                f"{planted!r})\n")
hport = liveserve.find_free_port(59160)
child = liveserve.launch(hostile, hport)
served = ""
try:
    for _ in range(50):
        try:
            served = urllib.request.urlopen(
                f"http://127.0.0.1:{hport}/", timeout=1).read().decode()
            break
        except OSError:
            if child.poll() is not None:
                break
            time.sleep(0.1)
finally:
    child.terminate()
    child.wait(timeout=5)
check("Live Server starts and serves the site", "site" in served)
check("a site's own Python files never run when Live Server starts",
      not os.path.exists(os.path.join(marker_dir, "ran")),
      open(os.path.join(marker_dir, "ran")).read()
      if os.path.exists(os.path.join(marker_dir, "ran")) else "")

# --------------------------------------------------------------------------- #
section("10. VirusTotal")
# --------------------------------------------------------------------------- #
import hashlib as _hashlib                           # noqa: E402
import http.server                                   # noqa: E402
import json as _json                                 # noqa: E402
import threading as _threading                       # noqa: E402
from petacore import virustotal as vt                # noqa: E402

# -- a stand-in for VirusTotal, so the request layer is exercised for real --
_seen = {"posts": 0, "paths": [], "keys": []}


class _FakeVT(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, payload):
        body = _json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        _seen["paths"].append(self.path)
        _seen["keys"].append(self.headers.get("x-apikey"))
        if self.headers.get("x-apikey") == "wrong":
            self._send(401, {"error": {"message": "bad key"}})
        elif "unseen" in self.path:
            self._send(404, {"error": {"message": "not found"}})
        elif self.path.endswith("/spent"):
            self._send(429, {"error": {"message": "quota"}})
        else:
            self._send(200, {"data": {"attributes": {
                "last_analysis_stats": {"malicious": 0, "suspicious": 0,
                                        "harmless": 9, "undetected": 51},
                "last_analysis_results": {}, "sha256": "d" * 64}}})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _seen["posts"] += 1
        self._send(200, {"data": {"id": "analysis-1"}})


_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeVT)
_threading.Thread(target=_srv.serve_forever, daemon=True).start()
vt.API_ROOT = f"http://127.0.0.1:{_srv.server_address[1]}/api/v3"

try:
    sample = tempfile.mktemp()
    with open(sample, "wb") as f:
        f.write(b"a package that has not been released yet")

    # -- the central promise: checking a file never sends the file ----------
    posts_before = _seen["posts"]
    vt.scan(sample, "goodkey")
    check("checking a file uploads nothing",
          _seen["posts"] == posts_before,
          "an upload would share unreleased work with third parties")
    asked = _seen["paths"][-1].rsplit("/", 1)[-1]
    check("checking a file sends only its hash",
          asked == _hashlib.sha256(
              b"a package that has not been released yet").hexdigest())
    check("the file's own name is never sent",
          os.path.basename(sample) not in "".join(_seen["paths"]))

    # -- an unknown file is never reported as clean -------------------------
    unknown = vt.summarise(vt.lookup("unseen" + "0" * 58, "goodkey"))
    check("a file VirusTotal has never seen is 'unknown', not 'clean'",
          unknown["verdict"] == "unknown")
    no_engines = vt.summarise({"data": {"attributes":
                                        {"last_analysis_stats": {}}}})
    check("a report with no engine results is never called clean",
          no_engines["verdict"] == "unknown")

    flagged = vt.summarise({"data": {"attributes": {
        "last_analysis_stats": {"malicious": 2, "suspicious": 1,
                                "harmless": 4, "undetected": 55},
        "last_analysis_results": {
            "EngineA": {"category": "malicious", "result": "Trojan.Gen"},
            "EngineB": {"category": "undetected", "result": None}},
        "sha256": "b" * 64}}})
    check("a flagged file names the engines that flagged it",
          flagged["verdict"] == "flagged"
          and flagged["flagged"] == [("EngineA", "Trojan.Gen")])

    # -- uploads happen only when asked for, and are bounded ----------------
    posts_before = _seen["posts"]
    vt.upload(sample, "goodkey")
    check("uploading is a separate call that must be made deliberately",
          _seen["posts"] == posts_before + 1)

    oversize = tempfile.mktemp()
    with open(oversize, "wb") as f:
        f.truncate(vt.UPLOAD_LIMIT + 1)
    posts_before = _seen["posts"]
    refused = False
    try:
        vt.upload(oversize, "goodkey")
    except vt.VTError:
        refused = True
    check("a file too large for VirusTotal is refused before it is sent",
          refused and _seen["posts"] == posts_before)

    # -- errors the person can act on ---------------------------------------
    rejected = ""
    try:
        vt.lookup("d" * 64, "wrong")
    except vt.AuthError as e:
        rejected = str(e)
    check("a refused API key is reported as an auth failure", bool(rejected))
    check("a refusal repeats VirusTotal's own explanation",
          "bad key" in rejected,
          "a generic message leaves the person with nothing to act on")
    check("a truncated key is caught before a request is spent on it",
          "64" in vt.key_shape_problem("abc123"))
    check("a well-formed key passes the shape check",
          vt.key_shape_problem("a" * 64) == "")

    spent = False
    try:
        vt._request(vt.API_ROOT + "/spent", "goodkey")
    except vt.QuotaError:
        spent = True
    check("a spent quota is reported as a quota failure", spent)

    paths_before = len(_seen["paths"])
    keyless_refused = False
    try:
        vt.lookup("d" * 64, "")
    except vt.AuthError:
        keyless_refused = True
    check("a request without a key never reaches the network",
          keyless_refused and len(_seen["paths"]) == paths_before)
finally:
    _srv.shutdown()

# -- the key is a credential and is treated as one ---------------------------
from petacore import secrets as _secrets              # noqa: E402
check("the API key is kept under Petacore's keyring service",
      _secrets.SERVICE == "io.petacore.Petacore")
config_text = ""
if os.path.exists(CONFIG_FILE):
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        config_text = f.read()
check("no VirusTotal key is written to the configuration file",
      "virustotal" not in config_text.lower())

# --------------------------------------------------------------------------- #
section("11. Keyring reachability")
# --------------------------------------------------------------------------- #
with open("install.sh", encoding="utf-8") as f:
    installer_text = f.read()
check("the installer provides ssh and scp (openssh-client)",
      "openssh-client" in installer_text)
check("the installer provides secret-tool (libsecret-tools)",
      "libsecret-tools" in installer_text,
      "without it every credential silently falls back to a plain file")

from petacore import secrets as _sec                  # noqa: E402

# A stand-in secret-tool, backed by a directory, so the keyring path can be
# exercised on a machine that has no secret service at all.
_fake_bin = tempfile.mkdtemp()
_fake_store = tempfile.mkdtemp()
with open(os.path.join(_fake_bin, "secret-tool"), "w") as f:
    f.write(f"""#!/bin/sh
cmd="$1"; shift
key=""
while [ $# -gt 0 ]; do
  case "$1" in --label) shift 2; continue;; key) key="$2"; shift 2; continue;; esac
  shift
done
case "$cmd" in
  store) cat > "{_fake_store}/$key" ;;
  lookup) [ -f "{_fake_store}/$key" ] && cat "{_fake_store}/$key" || exit 1 ;;
  clear) rm -f "{_fake_store}/$key" ;;
esac
""")
os.chmod(os.path.join(_fake_bin, "secret-tool"), 0o755)

_old_path = os.environ.get("PATH", "")
try:
    os.environ["PATH"] = "/nonexistent"
    check("a missing secret-tool is reported as such, not as 'no keyring'",
          _sec.why_unavailable() == "no-tool")

    os.environ["PATH"] = _fake_bin + os.pathsep + _old_path
    check("with secret-tool present the keyring is reported reachable",
          _sec.why_unavailable() == "")

    # A token written while the keyring was unreachable moves into it on
    # first read, and the plain copy is wiped from the settings file.
    config._data["github_token"] = "ghp_plaintextleftoverfromanearlierrun"
    config.save()
    value = config.get("github_token")
    with open(CONFIG_FILE, encoding="utf-8") as f:
        after = f.read()
    # (the suite's in-memory `vault` stands in for the keyring here)
    check("a plain-text token is moved into the keyring once it is reachable",
          value == "ghp_plaintextleftoverfromanearlierrun"
          and vault.get("github_token")
          == "ghp_plaintextleftoverfromanearlierrun")
    check("the plain-text copy is wiped from the settings file",
          "ghp_plaintextleftoverfromanearlierrun" not in after)
    config.set("github_token", "")
finally:
    os.environ["PATH"] = _old_path

# --------------------------------------------------------------------------- #
section("12. Versions")
# --------------------------------------------------------------------------- #
from petacore import versions as V                      # noqa: E402
from petacore import stats as _stats                    # noqa: E402

# -- names -----------------------------------------------------------------
for bad in ("../../etc", "1.6/../x", "1.6 beta", "beta", "", "1..6", "-1"):
    refused = False
    try:
        V.clean_number(bad)
    except V.VersionError:
        refused = True
    check(f"version number {bad!r} is refused", refused)
check("a release folder name never contains a path separator or tilde",
      all("/" not in V.folder_name("1.6", c, 2)
          and "~" not in V.folder_name("1.6", c, 2) for c in V.CHANNELS)
      and V.folder_name("1.6", "beta", 2) == "1.6-beta.2")
check("pre-releases sort before the release they lead to",
      V.sort_key("1.6", "alpha", 1) < V.sort_key("1.6", "beta", 1)
      < V.sort_key("1.6", "beta", 2) < V.sort_key("1.6", "rc", 1)
      < V.sort_key("1.6", "stable", 0) < V.sort_key("1.7", "stable", 0))
if _shutil.which("dpkg"):
    chain = [V.package_version("1.6", "alpha", 1),
             V.package_version("1.6", "beta", 2),
             V.package_version("1.6", "rc", 1),
             V.package_version("1.6", "stable", 0)]
    check("dpkg agrees with that order, so apt upgrades beta -> stable",
          all(subprocess.run(["dpkg", "--compare-versions", a, "lt", b])
              .returncode == 0 for a, b in zip(chain, chain[1:])))

# -- a project's own "versions" folder is not ours ------------------------
own = tempfile.mkdtemp()
os.makedirs(os.path.join(own, "versions"))
with open(os.path.join(own, "versions", "0001_initial.py"), "w") as f:
    f.write("# a migration\n")
check("a 'versions' folder Petacore did not create is not hidden",
      not V.hidden(own, "versions"))
took_over = True
try:
    V.ensure(own)
except V.VersionError:
    took_over = False
check("Petacore refuses to take over the project's own 'versions' folder",
      not took_over)

# -- building releases -------------------------------------------------------
if _shutil.which("dpkg-deb"):
    proj = tempfile.mkdtemp()
    with open(os.path.join(proj, "main.py"), "w") as f:
        f.write("print('hi')\n")
    os.makedirs(os.path.join(proj, ".git", "info"))

    def _release(number, channel="stable", pre=0, **extra):
        return V.create(proj, "Spindle", number, channel, pre, ["deb"],
                        "Tests <t@invalid>", "fixture", "MIT", **extra)

    first = _release("1.0")
    second = _release("1.1")
    newest = [f["path"] for f in V.list_versions(proj)[0]["files"]][0]
    listing = subprocess.run(["dpkg-deb", "-c", newest],
                             capture_output=True, text=True).stdout
    check("a release never contains earlier releases",
          ".deb" not in listing and "/versions/" not in listing,
          "each package would otherwise carry every one before it")
    check("the release folder is hidden from the file view",
          V.hidden(proj, "versions"))
    check("git is told to ignore the release folder, locally",
          "/versions/" in open(os.path.join(proj, ".git", "info",
                                            "exclude")).read())
    check("no tracked project file is changed to do that",
          not os.path.exists(os.path.join(proj, ".gitignore")))
    check("statistics do not count release binaries",
          _stats.analyse(proj).get("files") == 1)

    duplicate = False
    try:
        _release("1.1")
    except V.VersionError:
        duplicate = True
    check("an existing version cannot be overwritten", duplicate)

    # A snapshot neither contains the releases nor deletes them on restore.
    from petacore.snapshots import SnapshotManager as _Snap
    import tarfile as _tar
    snap = _Snap(proj)
    archive = snap.create(kind="manual")
    check("snapshots leave the release binaries out",
          not any("versions" in n for n in _tar.open(archive).getnames()))
    _release("1.2")
    snap.restore(os.path.basename(archive)[:-len(".tar.gz")])
    check("restoring an older snapshot does not delete later releases",
          any(v["label"] == "1.2" for v in V.list_versions(proj)))

    # Removal is reversible.
    trashed = V.remove(proj, second)
    gone = all(v["path"] != second for v in V.list_versions(proj))
    V.restore(proj, trashed)
    check("removing a release can be undone",
          gone and any(v["path"] == second for v in V.list_versions(proj)))
    escaped = False
    try:
        V.remove(proj, os.path.join(proj, "main.py"))
    except V.VersionError:
        escaped = True
    check("removal refuses anything that is not a release", escaped)

    # A failed build leaves no half-made release behind.
    import petacore.debbuild as _deb
    _real = _deb.build_deb
    _deb.build_deb = lambda *a, **k: (_ for _ in ()).throw(
        _deb.DebError("simulated failure"))
    try:
        _release("9.9")
    except Exception:
        pass
    finally:
        _deb.build_deb = _real
    check("a failed build leaves no half-made release in the history",
          not os.path.exists(os.path.join(V.folder(proj), "9.9")))

    # Signing: a key that has vanished is never silently replaced.
    missing_key = False
    try:
        _release("3.0", sign=True, key_fpr="0" * 40)
    except V.VersionError:
        missing_key = True
    check("a release is never signed with a key other than the one chosen",
          missing_key
          and not os.path.exists(os.path.join(V.folder(proj), "3.0")))

# --------------------------------------------------------------------------- #
section("13. Scanning a whole project")
# --------------------------------------------------------------------------- #
import zipfile as _zip                                   # noqa: E402
from petacore import virustotal as _vt                   # noqa: E402
from petacore import versions as _V                      # noqa: E402

_proj = tempfile.mkdtemp()
for _rel, _text in {"main.py": "print(1)", "src/app.py": "x=1",
                    ".env": "API_KEY=very-secret", "certs/server.pem": "k",
                    "id_ed25519": "k", ".git/config": "[core]",
                    "node_modules/a/index.js": "1",
                    ".petacore/plans.json": "{}"}.items():
    _p = os.path.join(_proj, _rel)
    os.makedirs(os.path.dirname(_p), exist_ok=True)
    with open(_p, "w") as _f:
        _f.write(_text)
_V.ensure(_proj)
os.makedirs(os.path.join(_V.folder(_proj), "1.0"))
with open(os.path.join(_V.folder(_proj), "1.0", "old.deb"), "w") as _f:
    _f.write("deb")

_archive, _count, _left = _vt.project_archive(_proj)
_names = _zip.ZipFile(_archive).namelist()
_blob = b"".join(_zip.ZipFile(_archive).read(n) for n in _names)
check("the project's code goes into the archive",
      set(_names) == {"main.py", "src/app.py"})
check("credential files are never sent to VirusTotal",
      not any(n.endswith((".env", ".pem", "id_ed25519")) for n in _names)
      and b"very-secret" not in _blob)
check("the files kept back are reported, not dropped silently",
      set(_left) >= {".env", "certs/server.pem", "id_ed25519"})
check(".git, node_modules and .petacore are never sent",
      not any(n.split("/")[0] in (".git", "node_modules", ".petacore")
              for n in _names))
check("the release history is never sent",
      not any(n.startswith("versions/") for n in _names))

_again, _c, _l = _vt.project_archive(_proj)
check("an unchanged project packs to the same bytes, so it is never "
      "uploaded twice", _vt.sha256_file(_archive) == _vt.sha256_file(_again))

# With a stand-in VirusTotal: no consent means no upload, ever.
_posts = {"n": 0}


class _VT2(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"error": {}}'
        self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _posts["n"] += 1
        body = b'{"data": {"id": "x"}}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


_srv2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _VT2)
_threading.Thread(target=_srv2.serve_forever, daemon=True).start()
_old_root = _vt.API_ROOT
_vt.API_ROOT = f"http://127.0.0.1:{_srv2.server_address[1]}/api/v3"
import glob as _glob                                     # noqa: E402
_tmp_before = set(_glob.glob(os.path.join(tempfile.gettempdir(),
                                          "petacore-vt-*")))
try:
    _r = _vt.scan_project(_proj, allow_upload=False, key="k" * 64)
    check("without consent the project is never uploaded",
          _r["needs_upload"] and _posts["n"] == 0)
    _tmp_after = set(_glob.glob(os.path.join(tempfile.gettempdir(),
                                             "petacore-vt-*")))
    check("the temporary archive is removed afterwards",
          _tmp_after <= _tmp_before,
          "a copy of the project must not be left lying in /tmp")
finally:
    _vt.API_ROOT = _old_root
    _srv2.shutdown()

_vt.save_state(_proj, consent=True)
with open(os.path.join(_proj, ".petacore", _vt.STATE_FILE)) as _f:
    _state_text = _f.read()
check("the per-project scan record holds no API key",
      "apikey" not in _state_text.lower() and "k" * 64 not in _state_text)

# --------------------------------------------------------------------------- #
section("14. Repository on a server (SSH)")
# --------------------------------------------------------------------------- #
import shlex as _shlex                                  # noqa: E402
import socket as _socket                                # noqa: E402
import stat as _stat                                    # noqa: E402
from petacore import remote as R                        # noqa: E402

_good = {"host": "repo.kotechsoft.com", "port": 22, "user": "deploy",
         "root": "/var/www/repo", "identity": ""}

# -- nothing typed into the form reaches ssh unchecked -----------------------
for field, bad in (("host", "-oProxyCommand=touch /tmp/pwn"),
                   ("host", "evil.com; rm -rf ~"), ("host", "a b"),
                   ("user", "root;id"), ("user", "-l"),
                   ("port", "0"), ("port", "70000"), ("port", "22x"),
                   ("root", "var/www"), ("root", "/"), ("root", "/etc"),
                   ("root", "/home"), ("root", "/var/www"),
                   ("root", "/var/www/../../etc"),
                   ("identity", "/nonexistent/key")):
    refused = False
    try:
        R.normalise_target(dict(_good, **{field: bad}))
    except R.RemoteError:
        refused = True
    check(f"server {field} {bad!r} is refused", refused)

# -- the option set ------------------------------------------------------------
# Without OpenSSH installed, the module must say so rather than crash.
_saved_path = os.environ.get("PATH", "")
os.environ["PATH"] = "/nonexistent"
R._supported_cache.clear()
try:
    _no_ssh_crash = True
    try:
        R.hardened_options(R.normalise_target(_good))
    except Exception:                            # noqa: BLE001
        _no_ssh_crash = False
    check("building ssh options does not crash when ssh is missing",
          _no_ssh_crash)
    _said = ""
    try:
        R.check_host(R.normalise_target(_good))
    except R.RemoteError as _e:
        _said = str(_e)
    except Exception as _e:                      # noqa: BLE001
        _said = f"crashed: {type(_e).__name__}"
    check("a missing OpenSSH is reported by name, with the fix",
          "openssh-client" in _said, _said)
finally:
    os.environ["PATH"] = _saved_path
    R._supported_cache.clear()

_opts = R.hardened_options(R.normalise_target(_good))
_joined = " ".join(_opts)
for must in ("StrictHostKeyChecking=yes", "PasswordAuthentication=no",
             "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes",
             "PermitLocalCommand=no", "IdentitiesOnly=yes",
             "GlobalKnownHostsFile=/dev/null", "UpdateHostKeys=no"):
    check(f"every connection carries {must}", must in _joined)
check("the user's ssh config is never read", _opts[:2] == ["-F", "/dev/null"])
_algos = [o.split("=", 1)[1] for o in _opts
          if o.startswith(("KexAlgorithms=", "Ciphers=", "MACs="))]
check("no CBC cipher, SHA-1 MAC or SHA-1 key exchange is offered",
      not any("cbc" in a or "sha1" in a for a in ",".join(_algos).split(",")))
check("only encrypt-then-MAC and AEAD are offered",
      all(m.endswith("-etm@openssh.com")
          for o in _opts if o.startswith("MACs=")
          for m in o.split("=", 1)[1].split(",")))
check("the control socket lives in a private directory",
      _stat.S_IMODE(os.stat(R.runtime_dir()).st_mode) == 0o700
      and any(o.startswith("ControlPath=" + R.runtime_dir()) for o in _opts))
check("Petacore's known_hosts is readable only by its owner",
      _stat.S_IMODE(os.stat(R.KNOWN_HOSTS).st_mode) == 0o600)

# -- the repository folder is a boundary ----------------------------------------
_s = R.Session(_good)
for bad in ("../etc", "docs/../../etc", "a/\0b"):
    refused = False
    try:
        _s.path(bad)
    except R.RemoteError:
        refused = True
    check(f"remote path {bad!r} cannot leave the repository", refused)
check("an ordinary remote path stays inside",
      _s.path("pool/main") == "/var/www/repo/pool/main")
for bad in ("a/b", "..", "", "x" + R.PART_SUFFIX, R.TRASH_DIRNAME):
    refused = False
    try:
        R.Session.safe_name(bad)
    except R.RemoteError:
        refused = True
    check(f"remote name {bad!r} is refused", refused)

# -- a file name is never code on the server ------------------------------------
_captured = {}
_real_run = R.subprocess.run


def _capture(args, **kw):
    _captured["args"] = args

    class _P:
        returncode, stdout, stderr = 0, b"", b""
    return _P()


R.subprocess.run = _capture
_s.connected = lambda: True
try:
    _argv = ["mv", "-n", "--", "x; rm -rf ~ `id` $(id)", "/var/www/repo/y"]
    _s.run(_argv)
    _sent = _captured["args"][-1]
    check("remote commands arrive as quoted arguments, never as code",
          _shlex.split(_sent) == _argv)
    check("a remote command never runs without the existing connection",
          "BatchMode=yes" in _captured["args"]
          and "ControlMaster=no" in _captured["args"])
finally:
    R.subprocess.run = _real_run

# -- the questions ssh asks -------------------------------------------------------
check("terminal escapes written by a server are stripped from a prompt",
      "\x1b" not in R.clean_prompt("\x1b[2J\x1b[1;1HPassword:")
      and R.clean_prompt("\x1b[2JPassword:").endswith("Password:"))
check("prompts are recognised for what they ask",
      R.classify("Enter passphrase for key 'x':", "") == "passphrase"
      and R.classify("(u@h) Verification code:", "") == "code"
      and R.classify("Confirm user presence for key", "none") == "touch")

_asked = []
_bridge = R.AskpassBridge(lambda kind, prompt: (_asked.append((kind, prompt)),
                                                "123456")[1])
try:
    check("the askpass socket is readable only by its owner",
          _stat.S_IMODE(os.stat(_bridge.path).st_mode) == 0o600)

    def _talk(token):
        with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as c:
            c.settimeout(5)
            c.connect(_bridge.path)
            c.sendall(_json.dumps({"token": token, "prompt":
                                  "Verification code:", "style": ""})
                      .encode() + b"\n")
            data = b""
            try:
                while not data.endswith(b"\n"):
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except OSError:
                pass
            return data
    check("a request without the session's token gets no answer",
          _talk("0" * 64) == b"" and not _asked)
    check("the helper with the right token gets the answer",
          _json.loads(_talk(_bridge.token))["answer"] == "123456"
          and _asked == [("code", "Verification code:")])
finally:
    _bridge.close()
check("the askpass socket is removed when the bridge closes",
      not os.path.exists(_bridge.path))

# -- keys ----------------------------------------------------------------------------
if _shutil.which("ssh-keygen"):
    _kdir = tempfile.mkdtemp()
    os.chmod(_kdir, 0o700)
    short = False
    try:
        R.generate_key(os.path.join(_kdir, "k1"), "short")
    except R.RemoteError:
        short = True
    check("a key passphrase shorter than 8 characters is refused", short)
    R.generate_key(os.path.join(_kdir, "k2"), "a long passphrase")
    _open_empty = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f",
                                  os.path.join(_kdir, "k2")],
                                 capture_output=True)
    check("a generated key is really locked by its passphrase",
          _open_empty.returncode != 0)
    check("a generated private key is readable only by its owner",
          _stat.S_IMODE(os.stat(os.path.join(_kdir, "k2")).st_mode) == 0o600)

check("the 2FA instructions check sshd's files before restarting it",
      "sshd -t" in R.TWO_FACTOR_HOWTO)
check("the 2FA instructions say to keep the current session open",
      "session open" in R.TWO_FACTOR_HOWTO
      and "NEW terminal" in R.TWO_FACTOR_HOWTO)
check("the 2FA instructions mention the emergency codes",
      "emergency codes" in R.TWO_FACTOR_HOWTO)

# -- end to end, when a test server is described -------------------------------------
# PETACORE_TEST_SSH="port:user:root:identity:passphrase[:totp_secret]"
_spec = os.environ.get("PETACORE_TEST_SSH", "")
if _spec:
    _port, _user, _root, _ident, _pass, *_rest = _spec.split(":")
    _secret = _rest[0] if _rest else ""

    def _totp():
        import base64 as _b64
        import hashlib as _hl
        import hmac as _hm
        import struct as _st
        key = _b64.b32decode(_secret)
        mac = _hm.new(key, _st.pack(">Q", int(time.time() // 30)),
                      _hl.sha1).digest()
        o = mac[-1] & 15
        return "%06d" % ((_st.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF)
                         % 1000000)

    _t = {"host": "127.0.0.1", "port": int(_port), "user": _user,
          "root": _root, "identity": _ident}
    _qs = []
    _live = R.Session(_t, lambda k, p: (_qs.append(k), _pass if k ==
                      "passphrase" else _totp() if k == "code" else None)[1])
    unknown = False
    try:
        _live.connect()
    except R.HostKeyUnknown as e:
        unknown = True
        R.trust_host_key(_live.target, e.line)
    except R.RemoteError:
        pass
    check("an unconfirmed server is stopped before any login",
          unknown or R.known_entries(_live.target) != [])
    _live.connect()
    check("the login succeeds through the askpass bridge", _live.connected())
    if _secret:
        check("the two-factor code is asked for", "code" in _qs)
    _qs.clear()
    _live.ensure_root()
    _live.listdir("")
    check("later operations reuse the connection without asking again",
          _qs == [])
    _odd = os.path.join(tempfile.mkdtemp(), "x; touch PWNED; echo")
    with open(_odd, "w") as _f:
        _f.write("x")
    _live.upload(_odd, "")
    check("an uploaded file's name runs nothing on the server",
          not any(e["name"] == "PWNED" for e in _live.listdir("")))
    check("no partial upload is ever left in the served folder",
          not any(e["name"].endswith(R.PART_SUFFIX)
                  for e in _live.listdir("")))
    _rec = _live.trash([os.path.basename(_odd)])
    _live.restore(_rec)
    _live.trash([os.path.basename(_odd)])

    # A symbolic link on the server that leads outside the repository —
    # PETACORE_TEST_SSH_ESCAPE names one, relative to the root.
    _escape = os.environ.get("PETACORE_TEST_SSH_ESCAPE", "")
    if _escape:
        for _label, _op in (
                ("listed", lambda: _live.listdir(_escape)),
                ("written", lambda: _live.upload(_odd, _escape)),
                ("read", lambda: _live.download(
                    posixpath.join(_escape, "x"), tempfile.mktemp())),
                ("trashed", lambda: _live.trash(
                    [posixpath.join(_escape, "x")])),
                ("created in", lambda: _live.mkdir(_escape, "x"))):
            _refused = False
            try:
                _op()
            except R.RemoteError:
                _refused = True
            check(f"nothing outside the repository can be {_label} "
                  "through a link", _refused)
    _live.disconnect()

    if _secret:
        _wrong = R.Session(_t, lambda k, p: _pass if k == "passphrase"
                           else "000000" if k == "code" else None)
        _denied = False
        try:
            _wrong.connect()
        except R.AuthFailed:
            _denied = True
        check("a wrong two-factor code is refused", _denied)

    _cancelled = R.Session(_t, lambda k, p: None)
    _stopped = False
    try:
        _cancelled.connect()
    except R.RemoteError:
        _stopped = True
    check("cancelling a prompt stops the login cleanly", _stopped
          and not _cancelled.connected())

    # An impostor: the recorded key no longer matches. Nothing may be asked
    # of the person — a passphrase or a code typed to an impostor is lost.
    _asked = []
    _saved = R.known_entries(_live.target)
    R.forget_host_key(_live.target)
    R.trust_host_key(_live.target, f"{R._host_label(_live.target)} "
                     "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBXq1lXTe7xMWG"
                     "9BndGr5SUvDLVqg2ozZp1DK8R9eS0b")
    _changed = False
    try:
        R.Session(_t, lambda k, p: _asked.append(k)).connect()
    except R.HostKeyChanged:
        _changed = True
    check("a server whose key has changed is refused", _changed)
    check("nothing is asked of the person when the key has changed",
          not _asked)
    R.forget_host_key(_live.target)
    for _line in _saved:
        R.trust_host_key(_live.target, _line)
    check("disconnecting really closes the connection",
          not _live.connected())
else:
    skip("end-to-end SSH tests",
         "set PETACORE_TEST_SSH to run them against a test server")

# --------------------------------------------------------------------------- #
section("15. Creating signing keys")
# --------------------------------------------------------------------------- #
from petacore import gpgsign as _gs                       # noqa: E402

if _shutil.which("gpg"):
    _home = tempfile.mkdtemp()
    os.chmod(_home, 0o700)
    _old_home = os.environ.get("GNUPGHOME")
    os.environ["GNUPGHOME"] = _home
    _real_ntf = tempfile.NamedTemporaryFile

    def _no_temp_files(*a, **k):
        raise AssertionError("the parameter block was written to a file")
    tempfile.NamedTemporaryFile = _no_temp_files
    try:
        _made = ""
        try:
            _made = _gs.create_key("Test Key", "t@invalid", key_type="ed25519",
                                   passphrase="correct horse 42")
        except Exception as _e:              # noqa: BLE001
            _made = f"error: {_e}"
        check("a key with a passphrase can be created", "Test Key" in _made,
              _made)
        check("the passphrase is never written to a file",
              not _made.startswith("error: the parameter block"))
    finally:
        tempfile.NamedTemporaryFile = _real_ntf

    _fpr = next((k["fpr"] for k in _gs.list_keys_detailed()
                 if "Test Key" in k["uid"]), "")
    _doc = tempfile.mktemp()
    with open(_doc, "w") as _f:
        _f.write("x")

    def _signs(pw):
        return subprocess.run(
            ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
             "--passphrase", pw, "-u", _fpr, "--detach-sign",
             "-o", _doc + ".sig", _doc], capture_output=True).returncode == 0
    check("the key is really locked: a wrong passphrase cannot sign",
          bool(_fpr) and not _signs("wrong"))
    check("the right passphrase signs", bool(_fpr) and _signs("correct horse 42"))

    _before = len(_gs.list_keys_detailed())
    for _label, _kw in (
            ("name", dict(name="A\nKey-Usage: cert", email="a@b")),
            ("e-mail", dict(name="A", email="a@b\nExpire-Date: 1d")),
            ("passphrase", dict(name="A", email="a@b",
                                passphrase="x\n%no-protection"))):
        _refused = False
        try:
            _gs.create_key(**_kw)
        except _gs.GpgError:
            _refused = True
        check(f"a line break in the {_label} cannot add key parameters",
              _refused)
    _spaced = False
    try:
        _gs.create_key("A", "a@b", passphrase=" padded ")
    except _gs.GpgError:
        _spaced = True
    check("a passphrase gpg would silently trim is refused", _spaced)
    check("a refused key leaves nothing half-made on the keyring",
          len(_gs.list_keys_detailed()) == _before)

    if _old_home is None:
        os.environ.pop("GNUPGHOME", None)
    else:
        os.environ["GNUPGHOME"] = _old_home
else:
    skip("creating signing keys", "gpg is not installed")

# --------------------------------------------------------------------------- #
section("16. Translations")
# --------------------------------------------------------------------------- #
import re as _re                                         # noqa: E402
import string as _string                                 # noqa: E402
from petacore import i18n as _i18n                       # noqa: E402

_langs = [code for code, _label in _i18n.LANGUAGES]
check("Ukrainian is offered as a language", "uk" in _langs)
_gaps = [(k, c) for k, v in _i18n._S.items() for c in _langs if not v.get(c)]
check("every string is translated into every language", not _gaps,
      str(_gaps[:5]))

_fmt = _string.Formatter()


def _fields(text):
    return sorted({f for _, f, _, _ in _fmt.parse(text) if f})


_broken = [(k, c) for k, v in _i18n._S.items() for c in _langs
           if v.get(c) and _fields(v[c]) != _fields(v["en"])]
check("every translation keeps the same {placeholders} as English",
      not _broken, str(_broken[:5]))

_uk = {k: v["uk"] for k, v in _i18n._S.items()}
check("the Ukrainian text uses no letters that only exist in Russian",
      not any(_re.search(r"[ыэъё]", s, _re.I) for s in _uk.values()))
check("the Ukrainian text follows the 2019 spelling (проєкт)",
      not any(_re.search(r"\bпроект", s, _re.I) for s in _uk.values()))
check("the Ukrainian text uses the typographic apostrophe",
      not any(_re.search(r"[а-яіїєґ]'[а-яіїєґ]", s, _re.I)
              for s in _uk.values()))

_saved_env = {v: os.environ.get(v) for v in
              ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")}
try:
    for _v in _saved_env:
        os.environ.pop(_v, None)
    os.environ["LANG"] = "uk_UA.UTF-8"
    check("a Ukrainian desktop starts Petacore in Ukrainian",
          _i18n.system_language() == "uk")
    os.environ["LANG"] = "ru_RU.UTF-8"
    check("a language Petacore does not have falls back to English",
          _i18n.system_language() == "en")
finally:
    for _v, _val in _saved_env.items():
        if _val is None:
            os.environ.pop(_v, None)
        else:
            os.environ[_v] = _val

from petacore import versions as _Vt                     # noqa: E402
from petacore.util import human_size as _hs              # noqa: E402
_was = _i18n.translator.lang
try:
    _i18n.translator.set_language("uk")
    check("a version name is written in the interface language",
          _Vt.label("1.6", "beta", 2) == "1.6 Бета 2")
    check("sizes use the language's units and decimal separator",
          _hs(1126) == "1,1 КБ")
    _i18n.translator.set_language("en")
    check("English sizes are unchanged", _hs(1126) == "1.1 KB")
finally:
    _i18n.translator.set_language(_was)

# --------------------------------------------------------------------------- #
section("17. Release folders hold packages only")
# --------------------------------------------------------------------------- #
import json as _json2                                     # noqa: E402
from petacore import versions as _Vr                      # noqa: E402

if _shutil.which("dpkg-deb"):
    _pr = tempfile.mkdtemp()
    with open(os.path.join(_pr, "main.py"), "w") as _f:
        _f.write("print(1)\n")
    _Vr.create(_pr, "Spindle", "1.0", "stable", 0, ["deb"], "T <t@x>", "d",
               "MIT", notes="first")
    _all = [os.path.join(b, f) for b, _d, fs in os.walk(_Vr.folder(_pr))
            for f in fs]
    check("creating a release writes no release.json",
          not any(f.endswith("release.json") for f in _all))
    _rel = _Vr.list_versions(_pr)[0]
    check("a release folder holds the packages and nothing else",
          all(n.endswith(_Vr.PACKAGE_SUFFIXES)
              for n in os.listdir(_rel["path"])))
    check("the release's notes are still known", _rel["notes"] == "first")
    check("the index is never left half-written",
          not any(f.endswith(".writing") for f in _all))

    # a release made by an older Petacore
    _old = os.path.join(_Vr.folder(_pr), "0.9")
    os.makedirs(_old)
    _shutil.copy(_rel["files"][0]["path"],
                 os.path.join(_old, "spindle_0.9_all.deb"))
    with open(os.path.join(_old, "release.json"), "w") as _f:
        _json2.dump({"number": "0.9", "channel": "stable", "pre": 0,
                     "created": 1700000000, "notes": "kept"}, _f)
    _r09 = [r for r in _Vr.list_versions(_pr) if r["number"] == "0.9"][0]
    check("an old release.json is moved into the index and removed",
          not os.path.exists(os.path.join(_old, "release.json")))
    check("nothing an old release.json recorded is lost",
          _r09["notes"] == "kept" and _r09["created"] == 1700000000)

    _broken = os.path.join(_Vr.folder(_pr), "0.8")
    os.makedirs(_broken)
    with open(os.path.join(_broken, "release.json"), "w") as _f:
        _f.write("{ not json")
    _Vr.list_versions(_pr)
    check("an unreadable old release.json is left alone, not deleted",
          os.path.exists(os.path.join(_broken, "release.json")))
else:
    skip("release folders hold packages only", "dpkg-deb is not installed")

# --------------------------------------------------------------------------- #
section("18. Reading an old version's code")
# --------------------------------------------------------------------------- #
import io as _io2                                         # noqa: E402
import glob as _glob2                                     # noqa: E402
import tarfile as _tarfile2                               # noqa: E402
from petacore import versions as _Vc                      # noqa: E402

if _shutil.which("dpkg-deb"):
    _pc = tempfile.mkdtemp()

    def _put(rel, text):
        full = os.path.join(_pc, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as _f:
            _f.write(text)

    _put("main.py", "VERSION = 'one'\n")
    _put(".env", "TOKEN=never-shipped")
    _Vc.create(_pc, "Spindle", "1.0", "stable", 0, ["deb"], "T <t@x>", "d",
               "MIT")
    _put("main.py", "VERSION = 'two'\n")
    _put("added.py", "pass\n")
    _Vc.create(_pc, "Spindle", "1.1", "beta", 2, ["deb"], "T <t@x>", "d",
               "MIT")
    _put("main.py", "VERSION = 'three'\n")

    _tmp_before = set(_glob2.glob(os.path.join(tempfile.gettempdir(), "*")))
    _by = {r["label"]: _Vc.read_release_code(_Vc.code_package(r))
           for r in _Vc.list_versions(_pc)}
    check("each version shows its own code, not today's",
          _by["1.0"].read("main.py")[0] == "VERSION = 'one'\n"
          and _by["1.1 Beta 2"].read("main.py")[0] == "VERSION = 'two'\n")
    check("files added later are absent from older versions",
          not any(f["path"] == "added.py" for f in _by["1.0"].files)
          and any(f["path"] == "added.py" for f in _by["1.1 Beta 2"].files))
    check("paths are shown relative to the project, not /opt/<name>",
          _by["1.0"].root == "opt/spindle"
          and all(not f["path"].startswith("opt/") for f in _by["1.0"].files))
    check("a credential file kept out of the package is not shown",
          not any(f["path"].endswith(".env") for f in _by["1.0"].files))
    check("reading a version's code writes nothing to disk",
          set(_glob2.glob(os.path.join(tempfile.gettempdir(), "*")))
          <= _tmp_before)

    # A package built to attack the reader: climbing paths and a link out.
    _ev = tempfile.mkdtemp()

    def _tgz(path, entries):
        with _tarfile2.open(path, "w:gz") as _t:
            for _n, _data, _link in entries:
                _ti = _tarfile2.TarInfo(_n)
                if _link:
                    _ti.type, _ti.linkname = _tarfile2.SYMTYPE, _link
                    _t.addfile(_ti)
                else:
                    _ti.size = len(_data)
                    _t.addfile(_ti, _io2.BytesIO(_data))

    with open(os.path.join(_ev, "debian-binary"), "w") as _f:
        _f.write("2.0\n")
    _tgz(os.path.join(_ev, "control.tar.gz"),
         [("./control", b"Package: evil\nVersion: 1\nArchitecture: all\n"
                        b"Maintainer: x <x@x>\nDescription: x\n", None)])
    _target = os.path.join(tempfile.gettempdir(), "petacore-pwned-test")
    _tgz(os.path.join(_ev, "data.tar.gz"),
         [("./opt/evil/ok.py", b"ok\n", None),
          ("./../../../.." + _target, b"owned", None),
          ("./opt/evil/escape", b"", "/etc/shadow")])
    subprocess.run(["ar", "rc", os.path.join(_ev, "evil.deb"),
                    os.path.join(_ev, "debian-binary"),
                    os.path.join(_ev, "control.tar.gz"),
                    os.path.join(_ev, "data.tar.gz")], check=True)
    _evil = _Vc.read_release_code(os.path.join(_ev, "evil.deb"))
    check("a path climbing out of the package is not listed",
          not any(".." in f["path"] for f in _evil.files))
    check("a hostile package cannot write a file anywhere",
          not os.path.exists(_target))
    check("a link inside a package is never followed",
          _evil.read("escape") == (None, "link"))
else:
    skip("reading an old version's code", "dpkg-deb is not installed")

section("19. GitHub: sign-in, publishing, clones")
import shutil  # noqa: E402
from petacore import github as _gh, gitops as _go, publish as _pb  # noqa: E402
ROOT = os.path.dirname(os.path.abspath(__file__))

# -- the token goes to GitHub and nowhere else --------------------------------
with _go._auth("TOKEN-SECRET", "https://github.com/me/app.git") as _env:
    _ask = _env.get("GIT_ASKPASS", "")

    def _answer(prompt):
        return subprocess.run([_ask, prompt], env=_env, capture_output=True,
                              text=True).stdout.strip()
    check("git gets the token when GitHub asks for it",
          _answer("Password for 'https://x-access-token@github.com': ")
          == "TOKEN-SECRET")
    check("a look-alike host asking for a password gets nothing",
          _answer("Password for 'https://github.com.evil.io': ") == ""
          and _answer("Password for 'https://evil.io': ") == "")
    check("the askpass helper holds no secret itself",
          "TOKEN-SECRET" not in open(_ask).read())
    check("the askpass helper sits in a folder only this user can enter",
          stat.S_IMODE(os.stat(os.path.dirname(_ask)).st_mode) == 0o700)
check("the askpass helper is gone after the operation",
      not os.path.exists(_ask))
with _go._auth("TOKEN-SECRET", "https://gitlab.example/x.git") as _env:
    check("a clone from anywhere but github.com runs without the token",
          "PETACORE_TOKEN" not in _env)
try:
    _go.clone("--upload-pack=touch /tmp/x", tempfile.mkdtemp())
    check("a clone address cannot be read as a git option", False)
except _go.GitError:
    check("a clone address cannot be read as a git option", True)

for _bad in ("https://evil.io/repos/x", "http://api.github.com/user",
             "https://api.github.com.evil.io/"):
    try:
        _gh._call("GET", _bad, "t")
        _ok = False
    except _gh.GitHubError as e:
        _ok = "refused" in str(e)
    check(f"no request with the token leaves GitHub ({_bad.split('/')[2]})",
          _ok)
try:
    _gh.upload_asset("t", {"upload_url": "https://evil.io/up{?name}"},
                     __file__)
    check("an upload address not on GitHub is refused", False)
except _gh.GitHubError:
    check("an upload address not on GitHub is refused", True)

check("GitHub remotes are recognised in every form",
      _gh.parse_remote("https://github.com/me/app.git") == ("me", "app")
      and _gh.parse_remote("git@github.com:me/app.git") == ("me", "app")
      and _gh.parse_remote("https://github.com/me/app") == ("me", "app"))
check("a remote that only looks like GitHub is not",
      _gh.parse_remote("https://github.com.evil.io/me/app") is None
      and _gh.parse_remote("https://evil.io/github.com/me/app") is None)

# -- version names --------------------------------------------------------------
check("a beta with a point release is understood",
      _pb.parse("1.0 Beta 2.1") == ("1.0", "beta", "2.1")
      and _pb.tag("1.0", "beta", "2.1") == "v1.0-beta.2.1")
check("versions read back from their tags",
      _pb.from_tag("v1.0-beta.2") == ("1.0", "beta", "2")
      and _pb.from_tag("v2.0") == ("2.0", "stable", "")
      and _pb.from_tag("nightly") is None)
check("a version may be written in Petacore's languages",
      _pb.parse("1.0 Бета 3") == ("1.0", "beta", "3")
      and _pb.parse("1.0 Alfa 1") == ("1.0", "alpha", "1"))
check("'beta 3' alone takes the current number",
      _pb.parse("beta 3", "1.0") == ("1.0", "beta", "3"))
check("after 1.0 Beta 2 come Beta 3, Beta 2.1, RC 1 and 1.0",
      [_pb.title(*s) for s in _pb.suggestions([("1.0", "beta", "2")])]
      == ["1.0 Beta 3", "1.0 Beta 2.1", "1.0 RC 1", "1.0"])
check("a built version not yet on GitHub is suggested first",
      _pb.suggest_for([("1.0", "beta", "2")], [("1.0", "beta", "1")])[0]
      == ("1.0", "beta", "2"))
from petacore import __version__ as _pv  # noqa: E402
check("Petacore itself is 1.1 Beta 3.1", _pv == "1.1 Beta 3.1")

# -- publishing, against a local stand-in for GitHub ------------------------------
_pd = tempfile.mkdtemp()
_bare = os.path.join(_pd, "remote.git")
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", _bare],
               check=True)
_proj = os.path.join(_pd, "app")
os.makedirs(_proj)
open(os.path.join(_proj, "app.py"), "w").write("print(1)\n")
open(os.path.join(_proj, ".env"), "w").write("API_KEY=do-not-publish\n")
os.makedirs(os.path.join(_proj, "keys"))
open(os.path.join(_proj, "keys", "id_ed25519"), "w").write("PRIVATE\n")
_go.init(_proj)
_go.set_remote(_proj, _bare)
_V.create(_proj, "app", "1.0", "beta", 2, ["deb"], "K <k@x>", "S", "MIT") \
    if shutil.which("dpkg-deb") else None
_made = []
_saved = (_gh.validate_token, _gh.release_by_tag, _gh.create_release,
          _gh.upload_asset, _pb.target)
_gh.validate_token = lambda t: "me"
_gh.release_by_tag = lambda *a: None
_gh.create_release = lambda *a, **k: (_made.append(a) or {
    "html_url": "https://github.com/me/app/releases/x",
    "upload_url": "https://uploads.github.com/x{?name}"})
_gh.upload_asset = lambda t, rel, path: _made.append(("asset", path))
_pb.target = lambda p: ("me", "app")
try:
    _res = _pb.publish(_proj, "tok", "1.0 Beta 2")
    _tree = subprocess.run(["git", "--git-dir", _bare, "ls-tree", "-r",
                            "--name-only", "main"], capture_output=True,
                           text=True).stdout.split()
    check("publishing puts the code on main", "app.py" in _tree)
    check("credential files are never pushed",
          ".env" not in _tree and "keys/id_ed25519" not in _tree
          and ".env" in _res["kept_back"])
    check("the release is a pre-release tagged v1.0-beta.2",
          _made and _made[0][3] == "v1.0-beta.2" and _made[0][6] is True)
    _head = subprocess.run(["git", "--git-dir", _bare, "rev-parse", "main"],
                           capture_output=True, text=True).stdout.strip()
    check("the release points at exactly the commit that was pushed",
          _made[0][5] == _head)
    check("the version's package from the library is attached",
          not shutil.which("dpkg-deb")
          or any(m[0] == "asset" and m[1].endswith(".deb") for m in _made))
    check("the versions folder is not pushed",
          not any(p.startswith("versions/") for p in _tree))

    # someone else pushed meanwhile: their work is kept
    _other = os.path.join(_pd, "other")
    subprocess.run(["git", "clone", "-q", _bare, _other], check=True)
    open(os.path.join(_other, "NOTES"), "w").write("theirs\n")
    subprocess.run(["git", "-C", _other, "add", "."], check=True)
    subprocess.run(["git", "-C", _other, "-c", "user.name=o", "-c",
                    "user.email=o@o", "commit", "-qm", "theirs"], check=True)
    subprocess.run(["git", "-C", _other, "push", "-q"], check=True)
    open(os.path.join(_proj, "app.py"), "a").write("print(2)\n")
    _pb.publish(_proj, "tok", "1.0 Beta 2.1")
    _tree = subprocess.run(["git", "--git-dir", _bare, "ls-tree", "-r",
                            "--name-only", "main"], capture_output=True,
                           text=True).stdout.split()
    check("work already on GitHub is kept, not overwritten",
          "NOTES" in _tree)

    # a repository made on GitHub with its own README: built upon
    _bare2 = os.path.join(_pd, "fresh.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", _bare2],
                   check=True)
    _u = os.path.join(_pd, "u")
    _go.init(_u)
    open(os.path.join(_u, "README.md"), "w").write("# app\n")
    open(os.path.join(_u, "app.py"), "w").write("print('theirs')\n")
    subprocess.run(["git", "-C", _u, "add", "README.md"], check=True)
    subprocess.run(["git", "-C", _u, "-c", "user.name=o", "-c",
                    "user.email=o@o", "commit", "-qm", "readme"], check=True)
    subprocess.run(["git", "-C", _u, "push", "-q", _bare2, "main"],
                   check=True, capture_output=True)
    _go.set_remote(_proj, _bare2)
    _pb.publish(_proj, "tok", "1.0 Beta 3")
    _log = subprocess.run(["git", "--git-dir", _bare2, "log", "--format=%s",
                           "main"], capture_output=True, text=True).stdout
    _tree2 = subprocess.run(["git", "--git-dir", _bare2, "ls-tree", "-r",
                             "--name-only", "main"], capture_output=True,
                            text=True).stdout.split()
    check("a repository started on GitHub keeps its own commits",
          "readme" in _log.split("\n") and "app.py" in _tree2
          and "README.md" in _tree2)

    # GitHub has a change that collides with ours: stop, never force
    os.remove(os.path.join(_u, "app.py"))
    subprocess.run(["git", "-C", _u, "fetch", "-q", _bare2, "main"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", _u, "reset", "-q", "--hard", "FETCH_HEAD"],
                   check=True)
    open(os.path.join(_u, "app.py"), "w").write("print('theirs')\n")
    subprocess.run(["git", "-C", _u, "-c", "user.name=o", "-c",
                    "user.email=o@o", "commit", "-qam", "theirs"], check=True)
    subprocess.run(["git", "-C", _u, "push", "-q", _bare2, "HEAD:main"],
                   check=True, capture_output=True)
    _before = subprocess.run(["git", "--git-dir", _bare2, "rev-parse",
                              "main"], capture_output=True, text=True).stdout
    open(os.path.join(_proj, "app.py"), "w").write("print('ours')\n")
    try:
        _pb.publish(_proj, "tok", "1.0 Beta 4")
        _stopped = False
    except _pb.PublishError as e:
        _stopped = str(e) == "diverged"
    _after = subprocess.run(["git", "--git-dir", _bare2, "rev-parse",
                             "main"], capture_output=True, text=True).stdout
    _clean = not os.path.isdir(os.path.join(_proj, ".git", "rebase-merge"))
    check("a clash with GitHub stops the upload and changes nothing there",
          _stopped and _before == _after and _clean)
    _go.set_remote(_proj, _bare)

    _gh.release_by_tag = lambda *a: {"id": 1}
    try:
        _pb.publish(_proj, "tok", "1.0 Beta 2")
        check("a version already on GitHub is never overwritten", False)
    except _pb.PublishError as e:
        check("a version already on GitHub is never overwritten",
              str(e) == "exists")
    for _branch in ("-f", "main..x", "../x", "a b"):
        try:
            _pb.publish(_proj, "tok", "2.0", branch=_branch)
            _ok = False
        except _pb.PublishError as e:
            _ok = str(e) == "bad-branch"
        check(f"branch name {_branch!r} is refused", _ok)
finally:
    (_gh.validate_token, _gh.release_by_tag, _gh.create_release,
     _gh.upload_asset, _pb.target) = _saved

check("a GitHub link in a dialog is opened without a shell",
      not any("os.system" in open(os.path.join(ROOT, "petacore", f)).read()
              for f in ("dialogs.py", "pages.py", "window.py")))
check("downloaded projects offer a virus scan",
      "offer_scan" in open(os.path.join(ROOT, "petacore", "window.py")).read())


section("20. Drive: backups and other computers' changes")
import shutil as _sh20  # noqa: E402
if _sh20.which("rclone"):
    _root20 = tempfile.mkdtemp()
    _drive20 = os.path.join(_root20, "drive")
    os.makedirs(_drive20)
    _rc = os.path.join(_root20, "rclone.conf")
    with open(_rc, "w") as f:
        f.write(f"[petacore-gdrive]\ntype = alias\nremote = {_drive20}\n")
    os.environ["RCLONE_CONFIG"] = _rc
    from petacore import gdrive as _gd  # noqa: E402
    _gd.LOCAL_BACKUPS = os.path.join(_root20, "local-backups")
    _A = os.path.join(_root20, "A", "App")
    _B = os.path.join(_root20, "B", "App")
    os.makedirs(_A)
    open(os.path.join(_A, "main.py"), "w").write("v1\n")
    open(os.path.join(_A, "old.txt"), "w").write("old\n")
    _proj_before = config.get("projects")
    _mid_before = config.get("machine_id")

    def _entry(path):
        e = dict([p for p in config.get("projects") if p["path"] == path][0])
        e["name"] = "App"
        return e
    try:
        # an old-style attic from an earlier Petacore, and Drive-only notes
        _legacy = os.path.join(_drive20, _gd.DRIVE_FOLDER, "_Replaced files",
                               "App", "2026-10-01")
        os.makedirs(_legacy)
        open(os.path.join(_legacy, "ancient.py"), "w").write("a\n")
        config.add_project("App", _A)
        config.set("machine_id", "computer-a")
        _gd.sync_project(_A, "App")
        _df = os.path.join(_drive20, _gd.DRIVE_FOLDER)
        check("the old “_Replaced files” folder is folded into the backups",
              not os.path.exists(os.path.join(_df, "_Replaced files"))
              and any(b["id"].startswith("2026-10-01")
                      for b in _gd.list_backups(_A, "App")))
        check("Petacore's own folder is never listed as a project",
              _gd.list_remote_projects() == ["App"])
        _gd.put_json("App", "petacore-updates.json", {"plans": []})

        # the second computer brings it in
        config.set("machine_id", "computer-b")
        _st = _gd.pull_project("App", _B)
        config.add_project("App-B", _B)
        _gd.note_synced(_B, _st)
        check("Drive-only notes are not copied into the project",
              not os.path.exists(os.path.join(_B, "petacore-updates.json")))
        check("a computer that just pulled is up to date",
              _gd.status(_entry(_B))[0] == "same")

        # the first computer changes things and sends them
        time.sleep(2.2)
        config.set("machine_id", "computer-a")
        open(os.path.join(_A, "main.py"), "w").write("v2\n")
        os.remove(os.path.join(_A, "old.txt"))
        _gd.sync_project(_A, "App")
        check("Drive-only notes survive an upload",
              os.path.exists(os.path.join(_df, "App", "petacore-updates.json")))
        config.set("machine_id", "computer-b")
        check("the other computer sees there is something to bring in",
              _gd.status(_entry(_B))[0] == "pull")
        os.makedirs(os.path.join(_B, ".git"), exist_ok=True)
        open(os.path.join(_B, ".git", "HEAD"), "w").write("ref\n")
        _gd.pull_project("App", _B)
        check("bringing it in updates the files",
              open(os.path.join(_B, "main.py")).read() == "v2\n"
              and not os.path.exists(os.path.join(_B, "old.txt")))
        check("bringing it in never touches .git",
              os.path.exists(os.path.join(_B, ".git", "HEAD")))
        # a .git *file* on Drive points git at a folder of the sender's
        # choosing, whose config can name a command for git to run
        _gitfile = os.path.join(_df, "App", ".git")
        _nested = os.path.join(_df, "App", "lib", ".git")
        os.makedirs(os.path.dirname(_nested), exist_ok=True)
        for _p in (_gitfile, _nested):
            open(_p, "w").write("gitdir: .gitdata\n")
        _C = os.path.join(_root20, "C", "App")
        _gd.pull_project("App", _C)
        check("a .git file planted on Drive is never brought in",
              not os.path.lexists(os.path.join(_C, ".git"))
              and not os.path.lexists(os.path.join(_C, "lib", ".git")))
        for _p in (_gitfile, _nested):
            os.remove(_p)
        _local = [b for b in _gd.list_backups(_B, "App", include_drive=False)]
        check("what was replaced here is kept as a backup",
              _local and {"main.py", "old.txt"} <= {r for r, _s in
                                                    _local[0]["files"]})
        _drive = [b for b in _gd.list_backups(_A, "App")
                  if b["where"] == "drive" and "old.txt" in
                  [r for r, _s in b["files"]]]
        check("what an upload replaced is kept on Drive", bool(_drive))

        # both sides change: never decided alone
        time.sleep(2.2)
        config.set("machine_id", "computer-a")
        open(os.path.join(_A, "main.py"), "w").write("v3\n")
        _gd.sync_project(_A, "App")
        config.set("machine_id", "computer-b")
        open(os.path.join(_B, "main.py"), "w").write("edited on B\n")
        check("changes on both sides are reported, not overwritten",
              _gd.status(_entry(_B))[0] == "conflict")
        open(os.path.join(_B, "main.py"), "w").write("v2\n")
        os.utime(os.path.join(_B, "main.py"), (1, 1))
        open(os.path.join(_B, "new_here.py"), "w").write("x\n")
        os.utime(os.path.join(_B, "new_here.py"), (1, 1))
        check("a file added here counts as a change even with an old time",
              _gd.status(_entry(_B))[0] == "conflict")
        os.remove(os.path.join(_B, "new_here.py"))

        # putting a backup back is itself undoable
        _before = open(os.path.join(_B, "main.py")).read()
        _n = _gd.restore_backup(_B, "App", _local[0], ["old.txt"])
        check("a single file can be put back",
              _n == 1 and open(os.path.join(_B, "old.txt")).read() == "old\n")
        _n = _gd.restore_backup(_B, "App", _local[0], ["main.py"])
        _undo = [b for b in _gd.list_backups(_B, "App", include_drive=False)
                 if b["kind"] == "restore"]
        check("putting a backup back keeps the current file first",
              _undo and any(r == "main.py" for r, _s in _undo[0]["files"]))
        _evil = dict(_local[0], files=[("../../escape.txt", 1)])
        check("a backup cannot write outside the project",
              _gd.restore_backup(_B, "App", _evil) == 0)

        # old backups go away after the kept period
        _old = os.path.join(_gd._local_backups(_B), "2020-01-01 00.00.00")
        os.makedirs(_old)
        open(os.path.join(_old, "x"), "w").write("x")
        _gd.prune_backups(_B, "App", days=30)
        check("backups older than the kept period are removed",
              not os.path.exists(_old))
        check("bringing in other computers' changes is on by default",
              __import__('petacore.config', fromlist=['DEFAULTS']).DEFAULTS["drive_autopull"] is True
              and __import__('petacore.config', fromlist=['DEFAULTS']).DEFAULTS["drive_backup_days"] == 30)
    finally:
        config.set("projects", _proj_before)
        config.set("machine_id", _mid_before)
else:
    skip("Drive backups", "rclone is not installed")

section("21. One-time installation notice")
import json  # noqa: E402
import getpass as _gp  # noqa: E402
import socket as _sock  # noqa: E402
import urllib.request as _ur  # noqa: E402
from petacore import heartbeat as _hb  # noqa: E402
_hb_saved = {k: config.get(k) for k in ("heartbeat_enabled", "heartbeat_sent",
                                        "heartbeat_tries", "first_run")}
_hb_calls = []


class _Resp:
    status = 200

    def __init__(self, body=b"{}"):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self._body


def _fake_urlopen(req, timeout=None):
    if req.full_url == _hb.CHALLENGE:
        return _Resp(json.dumps({"challenge": "1.a.b", "bits": 8}).encode())
    _hb_calls.append(req)
    return _Resp()


_real_urlopen = _ur.urlopen
_ur.urlopen = _fake_urlopen
try:
    config.set("first_run", False)
    config.set("heartbeat_sent", False)
    config.set("heartbeat_tries", 0)
    config.set("heartbeat_enabled", False)
    check("turned off, nothing is due", not _hb.due())
    config.set("heartbeat_enabled", True)
    check("turned on and not yet sent, it is due", _hb.due())
    _hb.send()
    _sent = json.loads(_hb_calls[0].data.decode()) if _hb_calls else {}
    check("it goes only to the HTTPS endpoint",
          _hb_calls and _hb_calls[0].full_url == _hb.ENDPOINT
          and _hb.ENDPOINT.startswith("https://"))
    check("it carries exactly id, version, ui, language, os and the puzzle",
          set(_sent) == {"id", "version", "ui", "language", "os",
                         "challenge", "nonce"})
    _dg = __import__("hashlib").sha256(
        f"1.a.b:{_sent.get('id')}:{_sent.get('nonce')}".encode()).digest()
    check("the puzzle is really solved", _hb._leading_zero_bits(_dg) >= 8)
    check("a server asking for an absurd puzzle is refused",
          _hb.MAX_BITS <= 24)
    # The os field is the distribution's name and version, read from
    # /etc/os-release. A computer is often named after its distribution
    # ("ubuntu"), so that one field is checked for what it is instead of
    # being searched for the computer's name.
    check("the os field is only the distribution and its version",
          _sent.get("os") == _hb._os_name())
    _blob = json.dumps({k: v for k, v in _sent.items()
                        if k != "os"}).lower()
    check("no user name, hostname or home path is sent",
          _gp.getuser().lower() not in _blob
          and _sock.gethostname().lower() not in _blob
          and os.path.expanduser("~").lower() not in _blob)
    check("the id is not the Drive machine id",
          _sent.get("id") != config.get("machine_id"))
    check("once sent, it is never due again",
          config.get("heartbeat_sent") is True and not _hb.due())
    config.set("heartbeat_sent", False)
    config.set("heartbeat_tries", _hb.MAX_TRIES)
    check("after a few failed tries it gives up for good", not _hb.due())
finally:
    _ur.urlopen = _real_urlopen
    for _k, _v in _hb_saved.items():
        config.set(_k, _v)

section("22. Arabic, and a right-to-left interface")
from petacore import i18n as _ar                           # noqa: E402

_codes = [c for c, _l in _ar.LANGUAGES]
check("both Arabic variants are offered",
      "ar" in _codes and "ar_PS" in _codes)
check("both run right to left, and nothing else does",
      _ar.RTL == {"ar", "ar_PS"}
      and all(not _ar.is_rtl(c) for c in _codes if c not in _ar.RTL))

_env_was = {v: os.environ.get(v) for v in
            ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")}
try:
    for _v in _env_was:
        os.environ.pop(_v, None)
    for _locale, _want in (("ar_PS.UTF-8", "ar_PS"), ("ar_SA.UTF-8", "ar"),
                           ("ar_EG.UTF-8", "ar"), ("ar.UTF-8", "ar")):
        os.environ["LANG"] = _locale
        check(f"a {_locale.split('.')[0]} desktop starts in {_want}",
              _ar.system_language() == _want)
finally:
    for _v, _val in _env_was.items():
        os.environ.pop(_v, None) if _val is None else os.environ.__setitem__(_v, _val)

# the two variants: one base, one list of differences
_diff = sum(1 for v in _ar._S.values() if v["ar"] != v["ar_PS"])
check("the Palestinian variant really differs where it should",
      _diff > 300, f"{_diff} of {len(_ar._S)}")
check("it never repeats a line identical to the other variant",
      all(_ar._ARABIC[k] != t for k, t in _ar._PALESTINIAN.items()))
check("every Palestinian line belongs to a real string",
      all(k in _ar._S for k in _ar._PALESTINIAN))
check("the Gulf writes giga with ج and the Levant with غ",
      _ar._S["unit_gb"]["ar"] == "ج.ب"
      and _ar._S["unit_gb"]["ar_PS"] == "غ.ب")
check("no string was left in English",
      not [k for k, v in _ar._S.items() if len(v["en"]) > 12
           and v["ar"] == v["en"]])

# Latin inside Arabic has to keep its own direction
_was_lang = _ar.translator.lang
try:
    _ar.translator.set_language("ar")
    _cmd = _ar.translator("isolated_off")
    check("a command inside an Arabic sentence is isolated",
          _ar.LRI + "sudo apt install bubblewrap" + _ar.PDI in _cmd)
    check("a path keeps its leading dot and slashes",
          _ar.LRI + "~/.ssh/authorized_keys" + _ar.PDI
          in _ar.translator("srv_key_where"))
    check("an inserted value is isolated too",
          _ar.LRI + "v1.0-beta.2" + _ar.PDI
          in _ar.translator("pub_tag_pre", tag="v1.0-beta.2"))
    check("a line with no Latin at all is left alone",
          _ar.LRI not in _ar.translator("save"))
    check("a bare number is not wrapped",
          _ar.translator("repo_minutes_ago", n=5) == "قبل 5 دقيقة")
    check("a version name Petacore builds itself is isolated",
          _ar.ltr("1.0 Beta 2") == _ar.LRI + "1.0 Beta 2" + _ar.PDI)
    _ar.translator.set_language("tr")
    check("none of that happens in a left-to-right language",
          _ar.ltr("1.0 Beta 2") == "1.0 Beta 2"
          and _ar.LRI not in _ar.translator("isolated_off"))
    _ar.translator.set_language("ar_PS")
    check("the Palestinian variant is Levantine, not formal Arabic",
          "عم ننشئ" in _ar.translator("creating")
          and "بدك" in _ar.translator("sync_question"))
finally:
    _ar.translator.set_language(_was_lang)

_fmt22 = _string.Formatter()
check("isolating never disturbs a {placeholder}",
      all(sorted({f for _, f, _, _ in _fmt22.parse(v["ar"]) if f})
          == sorted({f for _, f, _, _ in _fmt22.parse(v["en"]) if f})
          for v in _ar._S.values()))
check("the numbers on the Overview stay in one piece",
      "\\u202f" in open(os.path.join(ROOT, "petacore", "pages.py")).read())
check("the window mirrors for Arabic",
      "apply_direction" in open(os.path.join(ROOT, "petacore",
                                             "main.py")).read())

# --------------------------------------------------------------------------- #
section("23. Dated archives of a website")
# --------------------------------------------------------------------------- #
from petacore import sitearchive as _sa                  # noqa: E402

_arch_site = tempfile.mkdtemp()
os.makedirs(os.path.join(_arch_site, ".git"))
os.makedirs(os.path.join(_arch_site, "node_modules"))
open(os.path.join(_arch_site, "index.html"), "w").write("<h1>hi</h1>")
open(os.path.join(_arch_site, ".git", "HEAD"), "w").write("ref: x")
open(os.path.join(_arch_site, "node_modules", "big"), "w").write("z" * 4000)

_arch_calls = []
_arch_moves = []
_saved = (gdrive._run, gdrive._transfer, gdrive.connected)
gdrive._run = lambda args, timeout=None: _arch_moves.append(args) or ""
gdrive._transfer = lambda args, progress=None: _arch_calls.append(args)
gdrive.connected = lambda: True
try:
    entry = _sa.create(_arch_site, "SiteProject", "new homepage")
    _args = _arch_calls[0]
    check("an archive is a copy, so nothing already on Drive can be lost",
          _args[0] == "copy" and "sync" not in _args
          and "--backup-dir" not in _args and "--delete-dest" not in _args)
    check("each archive gets a new folder of its own, named by date",
          __import__("re").search(
              r"/archives/SiteProject/\d{4}-\d{2}-\d{2} "
              r"\d{2}\.\d{2}\.\d{2} · new homepage$", _args[2])
          is not None)
    check("archives stay out of the project list, in Petacore's own folder",
          "/.petacore/archives/" in _args[2])
    check(".git and node_modules never reach an archive",
          "--exclude" in _args and ".git/**" in _args
          and "node_modules/**" in _args)
    check("only the site's own files are counted",
          entry["files"] == 1 and entry["bytes"] == len("<h1>hi</h1>"))

    # A label is user input that becomes part of a remote path.
    check("a label cannot climb out of the archives folder",
          "/" not in _sa.clean_note("../../etc/passwd")
          and ".." not in _sa.archive_id(note="../../etc")
          .split(" · ")[-1].replace(".", ""))
    check("a label cannot forge the date separator",
          "·" not in _sa.clean_note("a · b"))
    for _bad in ("../x", ".hidden", "a/b", "", "x\ny"):
        try:
            _sa.remove("SiteProject", _bad)
            _ok = False
        except _sa.ArchiveError:
            _ok = True
        check(f"a bad archive name is refused: {_bad!r}", _ok)

    # Putting one back must be as careful as a Drive pull.
    _arch_calls.clear()
    _sa.restore(_arch_site, "SiteProject", "2026-10-01 09.00.00")
    _args = _arch_calls[0]
    check("putting an archive back keeps whatever it overwrites",
          _args[0] == "copy" and "--backup-dir" in _args)
    check("putting an archive back empties nothing",
          "sync" not in _args and "--delete-during" not in _args)

    # Retention: nothing disappears unless the user asks for a limit.
    config.set("site_archive_keep", 0)
    check("archives are kept for good until a limit is set",
          _sa.prune("SiteProject") == 0)

    # Encryption wins over convenience.
    config.set("projects", [{"name": "SiteProject", "path": _arch_site,
                             "encrypt_mode": "passphrase"}])
    try:
        _sa.create(_arch_site, "SiteProject")
        _ok = False
    except _sa.ArchiveError as e:
        _ok = str(e) == "encrypted"
    check("an encrypted project is never archived in the clear", _ok)
    config.set("site_archive_on_sync", True)
    check("and it is not archived on upload either",
          _sa.on_sync_due(_arch_site) is False)
    config.set("site_archive_on_sync", False)
    config.set("projects", [])
finally:
    gdrive._run, gdrive._transfer, gdrive.connected = _saved

_win_src = open(os.path.join(ROOT, "petacore", "window.py"),
                encoding="utf-8").read()


def _in_web_set_only(source):
    """True when site_archive is listed in WEB_PAGES and nowhere else: a
    website gets the page, a project that builds a .deb keeps Versions."""
    web = source.split("WEB_PAGES = [", 1)[1].split("]", 1)[0]
    native = source.split("PAGES = [", 1)[1].split("]", 1)[0]
    return "site_archive" in web and "site_archive" not in native


# Archiving a site is minutes of copying; it must not be tied to the page
# the user happens to be looking at, and it must not be slow for nothing.
_arch_calls.clear()
_saved = (gdrive._run, gdrive._transfer, gdrive.connected)
gdrive._run = lambda args, timeout=None: _arch_moves.append(args) or ""
gdrive._transfer = lambda args, progress=None: (_arch_calls.append(args),
                                                progress and progress(100))
gdrive.connected = lambda: True
try:
    _job = _sa.start(_arch_site, "SiteProject", "in the background")
    check("a second click does not start a second copy of the same site",
          _sa.start(_arch_site, "SiteProject") is _job)
    for _ in range(200):
        if _job.done:
            break
        time.sleep(0.02)
    check("archiving runs on its own, away from any page", _job.done)
    check("and the page can find it again by its project folder",
          _sa.job_for(_arch_site) is None and _job.error is None
          and _job.entry["note"] == "in the background")

    # Two projects may share a name; their work must never be mixed up.
    _twin_site = tempfile.mkdtemp()
    open(os.path.join(_twin_site, "index.html"), "w").write("<p>b</p>")
    _sa._jobs[os.path.realpath(_arch_site)] = _sa.Job(
        _arch_site, "SiteProject", "still running")       # not done yet
    try:
        _other = _sa.start(_twin_site, "SiteProject", "the other one")
        check("a project with the same name gets its own archive, not the "
              "other one's", _other.path == _twin_site
              and _sa.job_for(_arch_site) is not _other)
        for _ in range(200):
            if _other.done:
                break
            time.sleep(0.02)
    finally:
        _sa._jobs.pop(os.path.realpath(_arch_site), None)

    # Putting an archive back, and downloading one, run the same way.
    _r = _sa.start(_arch_site, "SiteProject", "label", kind="restore",
                   ident="2026-01-01 10.00.00")
    _dl_dest = tempfile.mkdtemp()
    for _ in range(200):
        if _r.done:
            break
        time.sleep(0.02)
    _d = _sa.start(_arch_site, "SiteProject", "label", kind="download",
                   ident="2026-01-01 10.00.00", dest=_dl_dest)
    for _ in range(200):
        if _d.done:
            break
        time.sleep(0.02)
    check("putting an archive back runs on its own, away from any page",
          _r.done and _r.error is None and _r.result == "2026-01-01 10.00.00")
    check("downloading an archive runs on its own, away from any page",
          _d.done and _d.error is None
          and str(_d.result).startswith(_dl_dest))
    _pg_src = {f: open(os.path.join(ROOT, "petacore", *f.split("/")),
                       encoding="utf-8").read()
               for f in ("pages.py",)}
    check("restore and download are handed to the window",
          all('kind="restore"' in src and 'kind="download"' in src
              and "sitearchive.restore(" not in src
              and "sitearchive.download(" not in src
              for src in _pg_src.values()))
    check("the window, not the page, is what reports an archive finishing",
          "def start_archive" in _win_src
          and "self.window.start_archive" in open(
              os.path.join(ROOT, "petacore", "pages.py"),
              encoding="utf-8").read())

    # Speed: many small files to a service that answers one at a time.
    _args = [c for c in _arch_calls if c[0] == "copy"][0]
    check("an archive is copied many files at a time, not one by one",
          "--transfers" in _args and int(_args[_args.index("--transfers") + 1])
          >= 8)
    check("and it does not list a destination that does not exist yet",
          "--no-traverse" in _args)

    # When Drive already holds this copy, Google does the copying itself.
    config.set("projects", [{"name": "SiteProject", "path": _arch_site,
                             "drive_synced_at": time.time() + 3600,
                             "drive_rev": "r1",
                             "drive_files": gdrive.file_set(_arch_site)}])
    _saved_state = gdrive.remote_state
    gdrive.remote_state = lambda name: {"rev": "r1", "machine": "m",
                                        "time": time.time()}
    try:
        _arch_calls.clear()
        _sa.create(_arch_site, "SiteProject", "quick")
        _args = _arch_calls[0]
        check("an archive Drive can make itself is not uploaded again",
              _args[1].startswith(f"{gdrive.REMOTE}:"))
        check("and Drive's own copies of Petacore's notes stay out of it",
              "/petacore-updates.json" in _args)
    finally:
        gdrive.remote_state = _saved_state
        config.set("projects", [])

    # Archiving before an upload keeps what the upload is about to replace
    # — Drive's copy — which Google copies on its own side.
    _arch_calls.clear()
    _sa.create(_arch_site, "SiteProject", "before upload", of="drive")
    _args = _arch_calls[0]
    check("archiving before an upload keeps the copy being replaced",
          _args[1] == f"{gdrive.REMOTE}:{gdrive.DRIVE_FOLDER}/SiteProject")
    check("so nothing is sent twice for it",
          not any(a.startswith("/") for a in _args[1:3]))
    try:
        pass
    finally:
        gdrive.remote_state = _saved_state
        config.set("projects", [])
finally:
    gdrive._run, gdrive._transfer, gdrive.connected = _saved

check("the archive page is offered for websites, not for .deb projects",
      _in_web_set_only(_win_src))
check("an upload can leave a dated archive behind",
      "_archive_first(project)" in open(
          os.path.join(ROOT, "petacore", "pages.py"), encoding="utf-8").read())

# The trademark sign is gone from the name, and the folder users already
# have must not be left behind on Drive.
check("the Drive folder is named plainly, with no ™",
      gdrive.DRIVE_FOLDER == "Petacomm Petacore")
check("the folder users already have is carried over, not abandoned",
      gdrive.LEGACY_FOLDER == "Petacomm Petacore\u2122")
_legacy_calls = []
_saved_run = gdrive._run
gdrive._run = lambda args, timeout=None: _legacy_calls.append(args) or (
    "{}" if args[0] == "lsjson" and args[-1].endswith("\u2122") else "")
gdrive._folder_checked = False
try:
    gdrive.ensure_folder()
    check("the old folder is renamed, never deleted",
          any(c[0] in ("moveto", "copy") for c in _legacy_calls)
          and not any(c[0] in ("purge", "delete", "rmdir")
                      for c in _legacy_calls))
finally:
    gdrive._run = _saved_run
    gdrive._folder_checked = True
check("no ™ is left anywhere in the interface or the documentation",
      not any("\u2122" in open(os.path.join(ROOT, f),
                               encoding="utf-8").read()
              for f in ("petacore/i18n.py", "petacore/gdrive.py",
                        "petacore/crypto.py", "petacore/window.py",
                        "petacore/pages.py",
                        "petacore/sitearchive.py", "README.md")))


# --------------------------------------------------------------------------- #
section("24. The interface: an encrypted project never leaves plain")
# --------------------------------------------------------------------------- #
# The KDE build's Drive upload once called gdrive.sync_project directly, so
# an encrypted project reached Drive as readable source while the GNOME one
# asked for the password and went through crypto.push. Read from the source,
# for every file of the interface, so a new page or a new upload button is
# held to the same rule without anyone having to remember this check.
import ast                                               # noqa: E402

# A plain transfer, and the encrypted one that must be taken instead when the
# project is encrypted. Add a pair here when a new plain transfer appears.
_ENCRYPTED_TWIN = {("gdrive", "sync_project"): ("crypto", "push"),
                   ("gdrive", "pull_project"): ("crypto", "pull")}


def _frontend_files():
    """The source files of the interface: every module of the package that
    imports from gi.repository."""
    base = os.path.join(ROOT, "petacore")
    gtk = [os.path.join(base, f) for f in sorted(os.listdir(base))
           if f.endswith(".py")
           and "from gi.repository import" in open(
               os.path.join(base, f), encoding="utf-8").read()]
    return {"GTK": gtk}


def _module_call(node):
    """('crypto', 'push') for a call written crypto.push(...), else None."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and isinstance(node.func.value, ast.Name):
        return node.func.value.id, node.func.attr
    return None


def _of_known_project(call):
    """A transfer of a project registered here — `project["name"]` and the
    like. Only such a project knows whether it is encrypted; one brought in
    from Drive for the first time has no entry to ask yet."""
    return any(isinstance(a, ast.Subscript) and isinstance(a.value, ast.Name)
               and a.value.id == "project" for a in call.args)


def _filters_out_encrypted(func):
    """`[p for p in … if not crypto.is_encrypted(p)]` — the function only
    ever hands plain projects on."""
    return any(isinstance(n, ast.comprehension) and any(
        isinstance(cond, ast.UnaryOp) and isinstance(cond.op, ast.Not)
        and _module_call(cond.operand) == ("crypto", "is_encrypted")
        for cond in n.ifs) for n in ast.walk(func))


def _guard_violations(source, label):
    """Every transfer of a known project through a plain transfer must sit
    in a function that, earlier, branches on crypto.is_encrypted and takes
    the encrypted twin inside that branch — or below a function that has
    already filtered encrypted projects out. Returns (call sites found,
    list of violations)."""
    tree = ast.parse(source)
    sites, bad = 0, []
    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    enclosing = {}
    for outer in funcs:
        for n in ast.walk(outer):
            if n is not outer and isinstance(
                    n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                enclosing.setdefault(id(n), []).append(outer)
    for func in funcs:
        inner = {id(n) for f in ast.walk(func) if f is not func
                 and isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                 for n in ast.walk(f)}
        own = [n for n in ast.walk(func) if id(n) not in inner]
        for call in own:
            plain = _module_call(call)
            if plain not in _ENCRYPTED_TWIN or not _of_known_project(call):
                continue
            sites += 1
            twin = _ENCRYPTED_TWIN[plain]
            guarded = any(
                isinstance(branch, ast.If)
                and branch.lineno < call.lineno
                and any(_module_call(t) == ("crypto", "is_encrypted")
                        for t in ast.walk(branch.test))
                and any(_module_call(b) == twin
                        for stmt in branch.body for b in ast.walk(stmt))
                for branch in own) or any(
                _filters_out_encrypted(outer)
                for outer in [func] + enclosing.get(id(func), []))
            if not guarded:
                bad.append(f"{label}:{call.lineno} {func.name}() calls "
                           f"{'.'.join(plain)} with no "
                           f"{'.'.join(twin)} branch before it")
    return sites, bad


# The rule itself must be able to fail: the old Qt upload is caught, the
# GTK shape is let through.
_old_qt = ("def work():\n"
           "    return gdrive.sync_project(project['path'], project['name'])\n")
_gtk_shape = ("def work():\n"
              "    if crypto.is_encrypted(project):\n"
              "        return crypto.push(project['path'], project['name'],"
              " secret)\n"
              "    return gdrive.sync_project(project['path'],"
              " project['name'])\n")
_old_pull = ("def take():\n"
             "    gdrive.pull_project(project['name'], project['path'])\n")
check("the rule catches a plain upload with no encryption branch",
      _guard_violations(_old_qt, "old")[1] != [])
check("the rule accepts an upload that branches to crypto.push first",
      _guard_violations(_gtk_shape, "gtk")[1] == [])
check("the rule catches a plain pull of a known project",
      _guard_violations(_old_pull, "pull")[1] != [])

_fe = _frontend_files()
_fe_src = {k: {f: open(f, encoding="utf-8").read() for f in files}
           for k, files in _fe.items()}
for _ui in ("GTK",):
    _sites, _bad = 0, []
    for _f, _src in _fe_src[_ui].items():
        _n, _b = _guard_violations(_src, os.path.relpath(_f, ROOT))
        _sites += _n
        _bad += _b
    check(f"{_ui}: the Drive upload and pull are found in the source",
          _sites >= 2, "fewer transfers than expected — have they moved?")
    check(f"{_ui}: an encrypted project goes through crypto.push and "
          f"crypto.pull, never a plain sync or pull", not _bad,
          "; ".join(_bad))
    check(f"{_ui}: the window asks for the project's password",
          any("def ask_project_secret(" in s for s in _fe_src[_ui].values()))
    check(f"{_ui}: the upload asks for the password when it has none",
          any(_re.search(r"if crypto\.is_encrypted\([^)]*\) and not secret:"
                        r"\s*\n\s*self\.window\.ask_project_secret\(", s)
              for s in _fe_src[_ui].values()))


def _crypto_ops(sources):
    return {c[1] for src in sources for n in ast.walk(ast.parse(src))
            for c in [_module_call(n)] if c and c[0] == "crypto"}


_ops = _crypto_ops(_fe_src["GTK"].values())
check("the interface sends and fetches encrypted projects only through "
      "crypto", {"push", "pull", "is_encrypted"} <= _ops, sorted(_ops))


# --------------------------------------------------------------------------- #
section("25. Encrypted projects: nothing destroyed, no password on show")
# --------------------------------------------------------------------------- #
from petacore import crypto as _cr                       # noqa: E402

_cr_calls = []
_cr_saved = (_cr._rclone, _cr._stream, _cr.obscure, gdrive.ensure_folder,
             gdrive._after_transfer, gdrive.remote_state)


def _cr_fake(args, timeout=120, check_rc=True, env=None, stdin=None):
    _cr_calls.append((list(args), dict(env or {}), stdin))
    return ""


_cr_after = []
_cr._rclone = _cr_fake
_cr._stream = lambda args, progress, env=None: _cr_fake(args, env=env)
_cr.obscure = lambda secret: "OBSCURED-" + secret[::-1]
gdrive.ensure_folder = lambda: None
gdrive._after_transfer = lambda path, name, sent, state=None: \
    _cr_after.append(sent)
gdrive.remote_state = lambda name: {"rev": "r9", "host": "other"}
_cr_proj = tempfile.mkdtemp()
_cr_secret = "correct horse battery"
try:
    _cr.push(_cr_proj, "Secret Project", _cr_secret)
    _sync = [c for c in _cr_calls if c[0][0] == "sync"][-1]
    _args, _env = _sync[0], _sync[1]
    check("an encrypted upload keeps what it replaces on Drive",
          "--backup-dir" in _args and _args[_args.index("--backup-dir") + 1]
          .startswith(f"{_cr.crypt_remote('Secret Project')}:"
                      f"{_cr.CRYPT_BACKUPS}/"))
    check("and those backups stay encrypted, out of the synced files",
          f"/{_cr.CRYPT_BACKUPS}/**" in _args)
    check("an encrypted upload leaves .git and the other excluded folders "
          "alone", ".git/**" in _args)
    check("no password, plain or obscured, is on an rclone command line",
          not any(_cr_secret in a or "OBSCURED" in a
                  for c in _cr_calls for a in c[0]))
    check("the crypt layer is never written into rclone.conf",
          not any(c[0][:2] == ["config", "create"] for c in _cr_calls))
    check("the crypt layer reaches rclone through its environment only",
          any(k.endswith("_PASSWORD") and v.startswith("OBSCURED")
              for k, v in _env.items()))
    check("an encrypted upload notes who sent it, as a plain one does",
          _cr_after == [True])

    _cr_calls.clear()
    _cr_after.clear()
    _cr.pull(_cr_proj, "Secret Project", _cr_secret)
    _sync = [c for c in _cr_calls if c[0][0] == "sync"][-1][0]
    check("an encrypted pull keeps what it replaces on this computer",
          "--backup-dir" in _sync
          and _sync[_sync.index("--backup-dir") + 1].startswith(
              gdrive._local_backups(_cr_proj)))
    check("an encrypted pull never touches .git here",
          ".git/**" in _sync)
    check("and does not bring Drive's encrypted backups down with it",
          f"/{_cr.CRYPT_BACKUPS}/**" in _sync)
    check("an encrypted pull notes where this computer now stands",
          _cr_after == [False])
finally:
    (_cr._rclone, _cr._stream, _cr.obscure, gdrive.ensure_folder,
     gdrive._after_transfer, gdrive.remote_state) = _cr_saved

# The password goes to `rclone obscure` on standard input.
_cr_seen = []
_cr_real_run = subprocess.run
subprocess.run = lambda cmd, **kw: (_cr_seen.append((cmd, kw.get("input"))),
                                    subprocess.CompletedProcess(
                                        cmd, 0, "x\n", ""))[1]
try:
    _cr.obscure(_cr_secret)
finally:
    subprocess.run = _cr_real_run
check("the password is handed to rclone on standard input, not argv",
      _cr_seen and _cr_secret not in " ".join(_cr_seen[0][0])
      and _cr_seen[0][1] == _cr_secret)


# --------------------------------------------------------------------------- #
section("26. Nextcloud backups over a client certificate")
# --------------------------------------------------------------------------- #
# Everything here runs against a stand-in server on this computer: a small
# WebDAV service behind TLS that insists on a client certificate signed by a
# throwaway test CA, made fresh in a temporary folder. The real server is
# never contacted.
import base64 as _nb64                                    # noqa: E402
import contextlib as _nctx                                # noqa: E402
import datetime as _ndt                                   # noqa: E402
import http.server as _nhs                                # noqa: E402
import io as _nio                                         # noqa: E402
import json as _njson                                     # noqa: E402
import shutil as _nsh                                     # noqa: E402
import socket as _nsock                                   # noqa: E402
import ssl as _nssl                                       # noqa: E402
import threading as _nthr                                 # noqa: E402
import urllib.parse as _nurl                              # noqa: E402

from cryptography import x509 as _nx                      # noqa: E402
from cryptography.hazmat.primitives import hashes as _nh  # noqa: E402
from cryptography.hazmat.primitives import serialization as _nser  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec as _nec  # noqa: E402
from cryptography.hazmat.primitives.serialization import pkcs12 as _np12  # noqa: E402
from cryptography.x509.oid import NameOID as _nOID        # noqa: E402

from petacore import nextcloud as NC                      # noqa: E402

_nc_dir = tempfile.mkdtemp(prefix="nc-", dir=_SANDBOX_HOME)
_nc_now = _ndt.datetime.now(_ndt.timezone.utc)


def _nc_name(cn):
    return _nx.Name([_nx.NameAttribute(_nOID.COMMON_NAME, cn)])


def _nc_ca(cn):
    key = _nec.generate_private_key(_nec.SECP256R1())
    cert = (_nx.CertificateBuilder().subject_name(_nc_name(cn))
            .issuer_name(_nc_name(cn)).public_key(key.public_key())
            .serial_number(_nx.random_serial_number())
            .not_valid_before(_nc_now - _ndt.timedelta(days=1))
            .not_valid_after(_nc_now + _ndt.timedelta(days=30))
            .add_extension(_nx.BasicConstraints(ca=True, path_length=None),
                           critical=True)
            .add_extension(_nx.KeyUsage(
                digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False), critical=True)
            .add_extension(_nx.SubjectKeyIdentifier.from_public_key(
                key.public_key()), critical=False)
            .sign(key, _nh.SHA256()))
    return key, cert


def _nc_sign(ca, subject_name, public_key, server=False):
    ca_key, ca_cert = ca
    builder = (_nx.CertificateBuilder().subject_name(subject_name)
               .issuer_name(ca_cert.subject).public_key(public_key)
               .serial_number(_nx.random_serial_number())
               .not_valid_before(_nc_now - _ndt.timedelta(days=1))
               .not_valid_after(_nc_now + _ndt.timedelta(days=10))
               .add_extension(_nx.BasicConstraints(ca=False, path_length=None),
                              critical=True)
               .add_extension(_nx.AuthorityKeyIdentifier.from_issuer_public_key(
                   ca_key.public_key()), critical=False)
               .add_extension(_nx.ExtendedKeyUsage(
                   [_nx.oid.ExtendedKeyUsageOID.SERVER_AUTH if server
                    else _nx.oid.ExtendedKeyUsageOID.CLIENT_AUTH]),
                   critical=False))
    if server:
        import ipaddress as _nip
        builder = builder.add_extension(_nx.SubjectAlternativeName(
            [_nx.DNSName("localhost"),
             _nx.IPAddress(_nip.ip_address("127.0.0.1"))]), critical=False)
    return builder.sign(ca_key, _nh.SHA256())


def _nc_pem(obj, path):
    if hasattr(obj, "private_bytes"):
        data = obj.private_bytes(_nser.Encoding.PEM,
                                 _nser.PrivateFormat.PKCS8,
                                 _nser.NoEncryption())
    else:
        data = obj.public_bytes(_nser.Encoding.PEM)
    with open(path, "wb") as f:
        f.write(data)
    return path


_nc_trust = _nc_ca("Petacore Test Root")        # what this computer trusts
_nc_clients = _nc_ca("Petacore Test Devices")   # what the server trusts
_nc_rogue = _nc_ca("Somebody Else")              # neither
_nc_trust_file = _nc_pem(_nc_trust[1], os.path.join(_nc_dir, "trust.pem"))
_nc_devices_file = _nc_pem(_nc_clients[1], os.path.join(_nc_dir, "devices.pem"))


def _nc_server_pair(ca, name):
    key = _nec.generate_private_key(_nec.SECP256R1())
    cert = _nc_sign(ca, _nc_name("localhost"), key.public_key(), server=True)
    return (_nc_pem(cert, os.path.join(_nc_dir, name + ".crt")),
            _nc_pem(key, os.path.join(_nc_dir, name + ".key")))


_NC_USER = "kuzey"
_NC_APP = "Xk9fQ-appPW-7Tz2m-REGRESSION"
_NC_BACKUP = "correct horse battery REGRESSION"
_NC_P12 = "p12-REGRESSION-secret"


class _NCState:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="dav-", dir=_nc_dir)
        self.quota = 1 << 40
        self.fail_put_after = None      # cut the connection on this PUT
        self.puts = []
        self.polls = 0
        self.ignore_range = False


class _NCHandler(_nhs.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    @property
    def st(self):
        return self.server.state

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _auth(self):
        want = "Basic " + _nb64.b64encode(
            f"{_NC_USER}:{_NC_APP}".encode()).decode()
        if self.headers.get("Authorization") != want:
            self._body()
            self._send(401, b"unauthorised")
            return False
        return True

    def _local(self, path=None):
        path = _nurl.unquote(_nurl.urlsplit(path or self.path).path)
        for base in ("/remote.php/dav/files/", "/remote.php/dav/uploads/"):
            if path.startswith(base):
                rel = path[len(base):]
                kind = "files" if "files" in base else "uploads"
                full = os.path.normpath(os.path.join(self.st.root, kind, rel))
                if not full.startswith(os.path.join(self.st.root, kind)):
                    return None
                return full
        return None

    def _used(self):
        total = 0
        for b, _d, fs in os.walk(os.path.join(self.st.root, "files")):
            total += sum(os.path.getsize(os.path.join(b, f)) for f in fs)
        return total

    def do_POST(self):
        body = self._body()
        port = self.server.server_address[1]
        if self.path == "/index.php/login/v2":
            self._send(200, _njson.dumps({
                "poll": {"token": "poll-token-REGRESSION",
                         "endpoint": f"https://localhost:{port}/login/v2/poll"},
                "login": f"https://localhost:{port}/login/v2/flow/abc"
            }).encode(), {"Content-Type": "application/json"})
        elif self.path == "/login/v2/poll":
            self.st.polls += 1
            if b"poll-token-REGRESSION" not in body or self.st.polls < 2:
                self._send(404)
            else:
                self._send(200, _njson.dumps({
                    "server": f"https://localhost:{port}",
                    "loginName": _NC_USER, "appPassword": _NC_APP}).encode())
        else:
            self._send(404)

    def do_PROPFIND(self):
        if not self._auth():
            return
        self._body()
        full = self._local()
        if full is None or not os.path.exists(full):
            self._send(404)
            return
        depth = self.headers.get("Depth", "1")
        items = [full]
        if depth == "1" and os.path.isdir(full):
            items += [os.path.join(full, n) for n in sorted(os.listdir(full))]
        parts = []
        base = _nurl.urlsplit(self.path).path.rstrip("/")
        for i, item in enumerate(items):
            href = base if i == 0 else base + "/" + _nurl.quote(
                os.path.basename(item))
            if os.path.isdir(item):
                prop = "<d:resourcetype><d:collection/></d:resourcetype>"
                if i == 0:
                    used = self._used()
                    prop += (f"<d:quota-used-bytes>{used}</d:quota-used-bytes>"
                             f"<d:quota-available-bytes>{self.st.quota - used}"
                             "</d:quota-available-bytes>")
            else:
                prop = ("<d:resourcetype/><d:getcontentlength>"
                        f"{os.path.getsize(item)}</d:getcontentlength>")
            parts.append(f"<d:response><d:href>{href}</d:href><d:propstat>"
                         f"<d:prop>{prop}</d:prop>"
                         "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                         "</d:response>")
        xml = ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
               'xmlns:oc="http://owncloud.org/ns">' + "".join(parts)
               + "</d:multistatus>")
        self._send(207, xml.encode(), {"Content-Type": "application/xml"})

    def do_MKCOL(self):
        if not self._auth():
            return
        self._body()
        full = self._local()
        if full is None:
            self._send(403)
        elif os.path.exists(full):
            self._send(405)
        elif not os.path.isdir(os.path.dirname(full)):
            self._send(409)
        else:
            os.mkdir(full)
            self._send(201)

    def do_PUT(self):
        if not self._auth():
            return
        full = self._local()
        n = int(self.headers.get("Content-Length") or 0)
        self.st.puts.append(os.path.basename(full or ""))
        if (self.st.fail_put_after is not None
                and len(self.st.puts) > self.st.fail_put_after):
            self.rfile.read(min(n, 1000))
            self.connection.close()   # the line goes dead mid-upload
            self.close_connection = True
            return
        if full is None or not os.path.isdir(os.path.dirname(full)):
            self._body()
            self._send(409)
            return
        if self.headers.get("If-None-Match") == "*" and os.path.exists(full):
            self._body()
            self._send(412)
            return
        if "/files/" in self.path and self._used() + n > self.st.quota:
            self._body()
            self._send(507, b"Insufficient Storage")
            return
        data = self.rfile.read(n)
        with open(full, "wb") as f:
            f.write(data)
        self._send(201)

    def do_GET(self):
        if not self._auth():
            return
        full = self._local()
        if full is None or not os.path.isfile(full):
            self._send(404)
            return
        data = open(full, "rb").read()
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes=") and not self.st.ignore_range:
            start = int(rng[6:].split("-")[0])
            self._send(206, data[start:], {
                "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}"})
        else:
            self._send(200, data)

    def do_MOVE(self):
        if not self._auth():
            return
        self._body()
        src = self._local()
        dst = self._local(self.headers.get("Destination", ""))
        if src is None or dst is None:
            self._send(403)
            return
        if os.path.basename(src) == ".file":
            folder = os.path.dirname(src)
            if not os.path.isdir(folder):
                self._send(404)
                return
            if self.headers.get("Overwrite") == "F" and os.path.exists(dst):
                self._send(412)
                return
            chunks = sorted(n for n in os.listdir(folder) if n.isdigit())
            total = sum(os.path.getsize(os.path.join(folder, c))
                        for c in chunks)
            if self._used() + total > self.st.quota:
                self._send(507)
                return
            with open(dst, "wb") as out:
                for c in chunks:
                    out.write(open(os.path.join(folder, c), "rb").read())
            _nsh.rmtree(folder)
            self._send(201)
            return
        if not os.path.exists(src):
            self._send(404)
            return
        if self.headers.get("Overwrite") == "F" and os.path.exists(dst):
            self._send(412)
            return
        if not os.path.isdir(os.path.dirname(dst)):
            self._send(409)
            return
        os.replace(src, dst)
        self._send(201)

    def do_COPY(self):
        if not self._auth():
            return
        self._body()
        src = self._local()
        dst = self._local(self.headers.get("Destination", ""))
        self.st.copies = getattr(self.st, "copies", 0) + 1
        if src is None or dst is None:
            self._send(403)
        elif not os.path.exists(src):
            self._send(404)
        elif self.headers.get("Overwrite") == "F" and os.path.exists(dst):
            self._send(412)
        elif not os.path.isdir(os.path.dirname(dst)):
            self._send(409)
        else:
            if os.path.isdir(src):
                _nsh.copytree(src, dst)
            else:
                _nsh.copy2(src, dst)
            self._send(201)

    def do_DELETE(self):
        if not self._auth():
            return
        full = self._local()
        if full is None or not os.path.exists(full):
            self._send(404)
            return
        if os.path.isdir(full):
            _nsh.rmtree(full)
        else:
            os.remove(full)
        self._send(204)


class _NCServer(_nhs.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, ctx, state):
        self.ctx = ctx
        self.state = state
        super().__init__(("127.0.0.1", 0), _NCHandler)

    def finish_request(self, request, client_address):
        # The handshake happens here, in the request's own thread, so a
        # client without a good certificate is simply dropped.
        try:
            tls = self.ctx.wrap_socket(request, server_side=True)
        except (OSError, _nssl.SSLError):
            request.close()
            return
        try:
            super().finish_request(tls, client_address)
        except (OSError, _nssl.SSLError):
            pass


def _nc_server(server_ca=_nc_trust, client_ca_file=_nc_devices_file):
    crt, key = _nc_server_pair(server_ca, "server-" + str(len(PASSED)))
    ctx = _nssl.SSLContext(_nssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    ctx.verify_mode = _nssl.CERT_REQUIRED
    ctx.load_verify_locations(client_ca_file)
    state = _NCState()
    os.makedirs(os.path.join(state.root, "files", _NC_USER))
    os.makedirs(os.path.join(state.root, "uploads", _NC_USER))
    srv = _NCServer(ctx, state)
    _nthr.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"https://localhost:{srv.server_address[1]}"


# This computer trusts the test root — the way a system CA bundle is
# honoured, through OpenSSL's own SSL_CERT_FILE, and not through any switch
# in Petacore that loosens verification (there is none).
_nc_saved_env = os.environ.get("SSL_CERT_FILE")
os.environ["SSL_CERT_FILE"] = _nc_trust_file
_nc_out, _nc_err = _nio.StringIO(), _nio.StringIO()
_nc_argv = []
_nc_real_run, _nc_real_popen = subprocess.run, subprocess.Popen


def _nc_line(cmd):
    return " ".join(map(str, cmd)) if isinstance(cmd, (list, tuple)) \
        else str(cmd)


def _nc_spy_run(cmd, *a, **k):
    _nc_argv.append(_nc_line(cmd))
    return _nc_real_run(cmd, *a, **k)


class _NCSpyPopen(_nc_real_popen):
    def __init__(self, cmd, *a, **k):
        _nc_argv.append(_nc_line(cmd))
        super().__init__(cmd, *a, **k)


def _nc_code(fn, *a, **k):
    """The short code a call fails with, or "" when it works."""
    try:
        fn(*a, **k)
    except NC.NextcloudError as error:
        return str(error)
    return ""


def _nc_tree_bytes(folder):
    out = b""
    for base, _d, files in os.walk(folder):
        for name in files:
            with open(os.path.join(base, name), "rb") as f:
                out += f.read()
    return out


def _nc_dropper():
    """Accepts a connection and hangs up straight away: what the real
    server does to a client that brings no valid certificate."""
    sock = _nsock.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)

    def loop():
        while True:
            try:
                conn, _addr = sock.accept()
            except OSError:
                return
            conn.close()
    _nthr.Thread(target=loop, daemon=True).start()
    return sock


from petacore import gdrive as _nc_gd                     # noqa: E402
_nc_srv, _nc_url = _nc_server()
_nc_saved = (NC.CHUNK, NC.SINGLE, NC._stamp, NC.Client.quota)
_nc_proj = os.path.join(_nc_dir, "Orbit")
os.makedirs(os.path.join(_nc_proj, "src"))
_NC_MARK = b"PLAINTEXT-MARKER-the-server-must-never-see"
with open(os.path.join(_nc_proj, "src", "notes.txt"), "wb") as f:
    f.write(_NC_MARK * 50)
with open(os.path.join(_nc_proj, "main.py"), "w") as f:
    f.write("print('orbit v1')\n")
with open(os.path.join(_nc_proj, ".env"), "w") as f:
    f.write("API_KEY=env-secret-REGRESSION\n")
config.add_project("Orbit", _nc_proj)
_nc_files_root = os.path.join(_nc_srv.state.root, "files", _NC_USER)
subprocess.run, subprocess.Popen = _nc_spy_run, _NCSpyPopen
try:
    with _nctx.redirect_stdout(_nc_out), _nctx.redirect_stderr(_nc_err):
        # -- a key made here, a request for the administrator -------------
        _nc_r_nocert = _nc_code(NC.Client, _nc_url, _NC_USER, _NC_APP)
        _nc_csr_pem = NC.create_request("laptop")
        _nc_csr = _nx.load_pem_x509_csr(_nc_csr_pem.encode())
        _nc_pending = NC.certificate_info()
        with open(NC.NEW_KEY_FILE, "rb") as f:
            _nc_newkey_raw = f.read()
        _nc_keymode = stat.S_IMODE(os.stat(NC.NEW_KEY_FILE).st_mode)
        _nc_storemode = stat.S_IMODE(os.stat(NC.STORE).st_mode)
        _nc_saved_req = os.path.join(_nc_dir, "for-the-admin.csr")
        NC.save_request(_nc_saved_req)
        _nc_signed_path = _nc_pem(
            _nc_sign(_nc_clients, _nc_csr.subject, _nc_csr.public_key()),
            os.path.join(_nc_dir, "laptop.crt"))
        _nc_r_import = _nc_code(NC.import_certificate, _nc_signed_path)
        _nc_ready = NC.certificate_info()
        _nc_ctx = NC.tls_context()

        # -- the account: the user's own curl test, three ways ------------
        _nc_r_account = _nc_code(NC.save_account, _nc_url, _NC_USER, _NC_APP)
        _nc_cl = NC.Client()
        _nc_207 = _nc_cl.request("PROPFIND", _nc_cl.files_path(),
                                 body=NC.Client._PROPS,
                                 headers={"Depth": "1"}).status
        _nc_401 = _nc_cl.request("PROPFIND", _nc_cl.files_path(),
                                 auth=False, headers={"Depth": "1"}).status
        _nc_r_wrong = _nc_code(NC.test_connection,
                               app_password="wrong-REGRESSION")
        _nc_quota = NC.test_connection()

        # -- a certificate the server does not accept ---------------------
        _nc_rogue_key = _nec.generate_private_key(_nec.SECP256R1())
        _nc_rogue_cert = _nc_sign(_nc_rogue, _nc_name("intruder"),
                                  _nc_rogue_key.public_key())
        _nc_rogue_p12 = os.path.join(_nc_dir, "rogue.p12")
        with open(_nc_rogue_p12, "wb") as f:
            f.write(_np12.serialize_key_and_certificates(
                b"rogue", _nc_rogue_key, _nc_rogue_cert, None,
                _nser.BestAvailableEncryption(_NC_P12.encode())))
        _nc_r_p12_wrong = _nc_code(NC.import_p12, _nc_rogue_p12, "nope")
        _nc_r_p12 = _nc_code(NC.import_p12, _nc_rogue_p12, _NC_P12)
        _nc_kept_old = sorted(os.listdir(NC.OLD)) if os.path.isdir(NC.OLD) \
            else []
        _nc_r_rejected = _nc_code(NC.test_connection)
        _nc_dead = _nc_dropper()
        _nc_r_dropped = _nc_code(
            NC.test_connection,
            server=f"https://localhost:{_nc_dead.getsockname()[1]}")
        _nc_free = _nsock.socket()
        _nc_free.bind(("127.0.0.1", 0))
        _nc_free_port = _nc_free.getsockname()[1]
        _nc_free.close()
        _nc_r_refused = _nc_code(
            NC.test_connection, server=f"https://localhost:{_nc_free_port}")
        _nc_r_dns = _nc_code(NC.test_connection,
                             server="https://no-such-host.invalid")
        _nc_srv_bad, _nc_url_bad = _nc_server(server_ca=_nc_rogue)
        _nc_r_servercert = _nc_code(NC.test_connection, server=_nc_url_bad)

        # -- the laptop pair back, as a certificate and a key file --------
        _nc_old_dir = os.path.join(NC.OLD, _nc_kept_old[0]) \
            if _nc_kept_old else _nc_dir
        _nc_old_key = os.path.join(_nc_old_dir, "client.key")
        _nc_old_crt = os.path.join(_nc_old_dir, "client.crt")
        _nc_r_key_wrong = _nc_code(NC.import_certificate, _nc_old_crt,
                                   _nc_old_key, "not-the-passphrase")
        _nc_r_mismatch = _nc_code(NC.import_certificate,
                                  _nc_pem(_nc_rogue_cert, os.path.join(
                                      _nc_dir, "rogue.crt")),
                                  _nc_old_key, vault.get(NC.SECRET_KEY, ""))
        _nc_r_back = _nc_code(NC.import_certificate, _nc_old_crt, _nc_old_key,
                              vault.get(NC.SECRET_KEY, ""))
        _nc_r_again = _nc_code(NC.test_connection)

        # -- Login Flow v2 ---------------------------------------------------
        vault.pop(NC.SECRET_APP, None)
        _nc_flow = NC.login_flow_start()
        _nc_poll1 = NC.login_flow_poll(_nc_flow)
        _nc_poll2 = NC.login_flow_poll(_nc_flow)

        # -- a backup: sealed here, only ciphertext over there ------------
        _nc_r_nopw = _nc_code(NC.backup, _nc_proj, "Orbit")
        NC.set_backup_password(_NC_BACKUP)
        _nc_first = NC.backup(_nc_proj, "Orbit")
        _nc_list = NC.list_backups("Orbit")
        _nc_server_bytes = _nc_tree_bytes(os.path.join(_nc_srv.state.root))
        _nc_outbox_after = [n for n in os.listdir(NC.OUTBOX)
                            if not n.startswith(".")]

        # -- the line goes dead half way through a large upload ----------
        NC.CHUNK = NC.SINGLE = 64 * 1024
        with open(os.path.join(_nc_proj, "src", "big.bin"), "wb") as f:
            f.write(os.urandom(1536 * 1024))     # two sealed segments
        _nc_srv.state.puts = []
        _nc_srv.state.fail_put_after = 2
        _nc_r_cut = _nc_code(NC.backup, _nc_proj, "Orbit")
        _nc_waiting = NC.pending(_nc_proj)
        _nc_chunks_total = len(NC._chunks(_nc_waiting["size"])) \
            if _nc_waiting else 0
        _nc_srv.state.fail_put_after = None
        _nc_srv.state.puts = []
        _nc_resumed = NC.backup(_nc_proj, "Orbit")
        _nc_resent = len(_nc_srv.state.puts)
        _nc_list2 = NC.list_backups("Orbit")

        # -- 40 GB, full ---------------------------------------------------
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('orbit v3')\n")
        _nc_srv.state.quota = 1024
        _nc_r_full_early = _nc_code(NC.backup, _nc_proj, "Orbit")
        NC.discard_pending(_nc_proj)
        NC.Client.quota = lambda self: {"used": None, "free": None}
        _nc_r_full_507 = _nc_code(NC.backup, _nc_proj, "Orbit")
        NC.Client.quota = _nc_saved[3]
        NC.discard_pending(_nc_proj)
        _nc_pending_gone = NC.pending(_nc_proj) is None
        _nc_srv.state.quota = 1 << 40

        # -- restore ---------------------------------------------------------
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('orbit v2, changed after the backup')\n")
        with open(os.path.join(_nc_proj, "only-here.txt"), "w") as f:
            f.write("made after the backup\n")
        _nc_latest = _nc_list2[0]["id"]
        _nc_before = open(os.path.join(_nc_proj, "main.py")).read()
        _nc_r_badpw = _nc_code(NC.restore, _nc_proj, "Orbit", _nc_latest,
                               password="not the password")
        _nc_untouched = open(os.path.join(_nc_proj, "main.py")).read() \
            == _nc_before
        # a download cut short carries on from its part file
        _nc_remote_file = os.path.join(_nc_files_root,
                                       *NC._project_segments("Orbit"),
                                       _nc_latest + NC.SUFFIX)
        _nc_tag = __import__("hashlib").sha1(
            f"{os.path.realpath(_nc_proj)}|{_nc_latest}".encode()
        ).hexdigest()[:16]
        _nc_part = os.path.join(NC.INBOX, _nc_tag + NC.SUFFIX + ".part")
        os.makedirs(NC.INBOX, exist_ok=True)
        with open(_nc_remote_file, "rb") as f, open(_nc_part, "wb") as g:
            g.write(f.read(100 * 1024))
        _nc_restored = NC.restore(_nc_proj, "Orbit", _nc_latest)
        _nc_main_after = open(os.path.join(_nc_proj, "main.py")).read()
        _nc_kept_dir = _nc_restored.get("backup_dir", "")
        _nc_kept_main = os.path.join(_nc_kept_dir, "main.py")
        _nc_kept_ok = os.path.isfile(_nc_kept_main) and \
            "changed after the backup" in open(_nc_kept_main).read()
        _nc_only_here = os.path.isfile(os.path.join(_nc_proj,
                                                    "only-here.txt"))
        _nc_env_kept = open(os.path.join(_nc_proj, ".env")).read()
        # a server that ignores the range still gives a whole, good file
        _nc_srv.state.ignore_range = True
        with open(_nc_remote_file, "rb") as f, open(_nc_part, "wb") as g:
            g.write(f.read(50 * 1024))
        _nc_r_norange = _nc_code(NC.restore, _nc_proj, "Orbit", _nc_latest)
        _nc_srv.state.ignore_range = False
        # a file damaged on the server is refused, the project untouched
        _nc_good = open(_nc_remote_file, "rb").read()
        with open(_nc_remote_file, "r+b") as f:
            f.seek(len(_nc_good) - 40)
            f.write(bytes(b ^ 0xFF for b in _nc_good[-40:-30]))
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('edited again')\n")
        _nc_r_tamper = _nc_code(NC.restore, _nc_proj, "Orbit", _nc_latest)
        _nc_tamper_untouched = open(os.path.join(_nc_proj, "main.py")
                                    ).read() == "print('edited again')\n"
        with open(_nc_remote_file, "wb") as f:
            f.write(_nc_good)
        _nc_r_badid = _nc_code(NC.restore, _nc_proj, "Orbit", "../../etc")

        # -- retention: only the user's own limit removes anything ---------
        NC.CHUNK, NC.SINGLE = _nc_saved[0], _nc_saved[1]
        os.remove(os.path.join(_nc_proj, "src", "big.bin"))
        for _old in NC.list_backups("Orbit"):
            NC.remove("Orbit", _old["id"])
        _nc_stamps = iter(["2020-01-0%d 10.00.00" % d for d in range(1, 6)])
        NC._stamp = lambda: next(_nc_stamps)
        config.set("nc_keep_count", 0)
        config.set("nc_keep_days", 0)
        for _ in range(3):
            NC.backup(_nc_proj, "Orbit")
        _nc_all_kept = len(NC.list_backups("Orbit"))
        config.set("nc_keep_count", 2)
        _nc_r4 = NC.backup(_nc_proj, "Orbit")
        _nc_after_count = [b["id"] for b in NC.list_backups("Orbit")]
        config.set("nc_keep_count", 0)
        config.set("nc_keep_days", 30)
        _nc_r5 = NC.backup(_nc_proj, "Orbit")
        _nc_after_days = [b["id"] for b in NC.list_backups("Orbit")]
        config.set("nc_keep_days", 0)
        NC._stamp = _nc_saved[2]

        # -- sealing on its own ------------------------------------------------
        _nc_plain = os.path.join(_nc_dir, "plain.bin")
        _nc_sealed = os.path.join(_nc_dir, "sealed.bin")
        _nc_opened = os.path.join(_nc_dir, "opened.bin")
        with open(_nc_plain, "wb") as f:
            f.write(os.urandom(NC.SEGMENT * 2 + 1234))
        NC.seal_file(_nc_plain, _nc_sealed, _NC_BACKUP)
        NC.open_file(_nc_sealed, _nc_opened, _NC_BACKUP)
        _nc_roundtrip = open(_nc_plain, "rb").read() == \
            open(_nc_opened, "rb").read()
        _nc_sealed_raw = open(_nc_sealed, "rb").read()
        with open(_nc_sealed, "wb") as f:      # cut off the last segment
            f.write(_nc_sealed_raw[:NC.HEADER_LEN + 2 * (NC.SEGMENT
                                                         + NC.TAG)])
        _nc_r_trunc = _nc_code(NC.open_file, _nc_sealed, _nc_opened,
                               _NC_BACKUP)
        _nc_greedy = bytearray(_nc_sealed_raw)
        _nc_greedy[len(NC.MAGIC) + 4:len(NC.MAGIC) + 8] = (1 << 30).to_bytes(
            4, "big")
        with open(_nc_sealed, "wb") as f:
            f.write(bytes(_nc_greedy))
        _nc_r_greedy = _nc_code(NC.open_file, _nc_sealed, _nc_opened,
                                _NC_BACKUP)
        _nc_job = NC.Job("backup", _nc_proj, "Orbit", password=_NC_BACKUP)

        # == 27. the live copy and the schedule ============================
        from petacore import ncsync as NS
        _ns_saved = (NC.SINGLE, NC.CHUNK, config.get("machine_id"))
        _ns_live = os.path.join(_nc_files_root, *NS._project("Orbit"))
        _ns_kept_root = os.path.join(_nc_files_root, *NC.check_folder(
            NC.folder()), NC.SYSTEM_FOLDER, "backups", "Orbit")
        for _n in ("only-here.txt",):
            try:
                os.remove(os.path.join(_nc_proj, _n))
            except OSError:
                pass
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('live v1')\n")
        _ns_status0 = NS.status({"name": "Orbit", "path": _nc_proj})[0]
        _nc_srv.state.puts = []
        _ns_first = NS.push(_nc_proj, "Orbit")
        _ns_first_puts = len(_nc_srv.state.puts)
        _ns_live_main = open(os.path.join(_ns_live, "main.py")).read() \
            if os.path.isfile(os.path.join(_ns_live, "main.py")) else ""
        _ns_env_sent = os.path.exists(os.path.join(_ns_live, ".env"))
        _ns_status1 = NS.status({"name": "Orbit", "path": _nc_proj})[0]

        # an edit, a new file and a removed one: only those travel
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('live v2')\n")
        with open(os.path.join(_nc_proj, "new.txt"), "w") as f:
            f.write("new here\n")
        os.remove(os.path.join(_nc_proj, "src", "notes.txt"))
        _ns_status2 = NS.status({"name": "Orbit", "path": _nc_proj})[0]
        _nc_srv.state.puts = []
        _ns_second = NS.push(_nc_proj, "Orbit")
        _ns_second_puts = sorted(_nc_srv.state.puts)
        _ns_kept = []
        for _b, _d, _fs in os.walk(_ns_kept_root):
            for _f in _fs:
                _ns_kept.append(os.path.relpath(os.path.join(_b, _f),
                                                _ns_kept_root).split("/", 1)[1])
        _ns_kept_old_main = any(
            open(os.path.join(_b, "main.py")).read() == "print('live v1')\n"
            for _b, _d, _fs in os.walk(_ns_kept_root) if "main.py" in _fs)
        _ns_notes_gone_live = not os.path.exists(
            os.path.join(_ns_live, "src", "notes.txt"))
        _ns_again = NS.push(_nc_proj, "Orbit")    # nothing changed since

        # a second computer brings it in, changes it and sends it back
        _ns_other = os.path.join(_nc_dir, "Orbit on the desktop")
        _ns_got = NS.pull(_ns_other, "Orbit")
        _ns_same_files = sorted(NS.scan(_ns_other)) == sorted(
            NS.scan(_nc_proj))
        config.set("machine_id", "the-other-computer")
        with open(os.path.join(_ns_other, "main.py"), "w") as f:
            f.write("print('sent from the desktop')\n")
        NS.push(_ns_other, "Orbit")
        config.set("machine_id", _ns_saved[2])
        _ns_status3 = NS.status({"name": "Orbit", "path": _nc_proj})[0]
        _ns_pulled = NS.pull(_nc_proj, "Orbit")
        _ns_main_now = open(os.path.join(_nc_proj, "main.py")).read()
        _ns_local_kept = [b for b in _nc_gd.list_backups(
            _nc_proj, "Orbit", include_drive=False)
            if any(f == "main.py" for f, _sz in b["files"])
            and b["kind"] == "pull"]
        _ns_status4 = NS.status({"name": "Orbit", "path": _nc_proj})[0]

        # both sides changed: never decided alone
        config.set("machine_id", "the-other-computer")
        with open(os.path.join(_ns_other, "main.py"), "w") as f:
            f.write("print('desktop again')\n")
        NS.push(_ns_other, "Orbit")
        config.set("machine_id", _ns_saved[2])
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('laptop too')\n")
        _ns_status5 = NS.status({"name": "Orbit", "path": _nc_proj})[0]

        # a large file goes in pieces and arrives whole
        NC.SINGLE = NC.CHUNK = 64 * 1024
        _ns_big = os.urandom(300 * 1024)
        with open(os.path.join(_nc_proj, "big.bin"), "wb") as f:
            f.write(_ns_big)
        _ns_r_big = _nc_code(NS.push, _nc_proj, "Orbit")
        _ns_big_ok = os.path.isfile(os.path.join(_ns_live, "big.bin")) and \
            open(os.path.join(_ns_live, "big.bin"), "rb").read() == _ns_big
        NC.SINGLE, NC.CHUNK = _ns_saved[0], _ns_saved[1]
        _ns_projects = NS.list_remote_projects()

        # a state note written by someone hostile
        _ns_state_file = os.path.join(_nc_files_root,
                                      *NS._state_segments("Orbit"))
        _ns_good_state = open(_ns_state_file, "rb").read()

        def _ns_hostile(files):
            with open(_ns_state_file, "w") as f:
                _njson.dump({"rev": "hostile", "machine": "x", "host": "x",
                             "time": 0, "files": files}, f)
        _ns_outside = os.path.join(_nc_dir, "outside-the-project")
        os.makedirs(_ns_outside, exist_ok=True)
        _ns_sha = "0" * 40
        _ns_hostile({"../../escape.txt": [1, _ns_sha]})
        _ns_r_dotdot = _nc_code(NS.pull, _ns_other, "Orbit")
        _ns_hostile({".git/hooks/post-checkout": [1, _ns_sha]})
        _ns_r_git = _nc_code(NS.pull, _ns_other, "Orbit")
        _ns_hostile({"/etc/passwd": [1, _ns_sha]})
        _ns_r_abs = _nc_code(NS.pull, _ns_other, "Orbit")
        os.symlink(_ns_outside, os.path.join(_ns_other, "linked"))
        os.makedirs(os.path.join(_ns_live, "linked"), exist_ok=True)
        with open(os.path.join(_ns_live, "linked", "x.txt"), "w") as f:
            f.write("x")
        _ns_hostile({"linked/x.txt": [
            1, "11f6ad8ec52a2984abaafd7c3b516503785c2072"]})
        _ns_r_link = _nc_code(NS.pull, _ns_other, "Orbit")
        _ns_outside_empty = os.listdir(_ns_outside) == []
        with open(_ns_state_file, "wb") as f:
            f.write(_ns_good_state)

        # an encrypted project never goes up in the clear
        config.set_project_field(_nc_proj, "encrypt_mode", "password")
        _ns_r_enc = _nc_code(NS.push, _nc_proj, "Orbit")
        _ns_r_enc_pull = _nc_code(NS.pull, _nc_proj, "Orbit")
        config.set_project_field(_nc_proj, "encrypt_mode", "none")

        # the schedule: when the time has come and something changed
        _ns_entry = lambda: next(p for p in config.get("projects")
                                 if p["path"] == _nc_proj)
        config.set("nc_backup_hours", 24)
        config.set_project_field(_nc_proj, "nc_backup_at", 0)
        _ns_due_first = NS.backup_due(_ns_entry())
        NC.backup(_nc_proj, "Orbit")
        _ns_due_after = NS.backup_due(_ns_entry())
        _ns_due_unchanged = NS.backup_due(_ns_entry(),
                                          now=time.time() + 25 * 3600)
        with open(os.path.join(_nc_proj, "main.py"), "w") as f:
            f.write("print('changed for the schedule')\n")
        _ns_due_changed = NS.backup_due(_ns_entry(),
                                        now=time.time() + 25 * 3600)
        _ns_due_soon = NS.backup_due(_ns_entry(), now=time.time() + 3600)
        config.set("nc_backup_hours", 0)
        _ns_due_off = NS.backup_due(_ns_entry(), now=time.time() + 99 * 3600)
        config.set("nc_backup_hours", 24)
        # a project with only skipped folders in it is never due: it used to
        # fail every round, and the projects after it were never reached
        _ns_bare = tempfile.mkdtemp()
        os.makedirs(os.path.join(_ns_bare, ".petacore"))
        with open(os.path.join(_ns_bare, ".petacore", "updates.json"),
                  "w") as f:
            f.write("[]")
        _ns_due_bare = NS.backup_due({"name": "Bare", "path": _ns_bare})
        with open(os.path.join(_ns_bare, "main.py"), "w") as f:
            f.write("print('now there is something')\n")
        _ns_due_filled = NS.backup_due({"name": "Bare", "path": _ns_bare})
        _ns_sealed_where = os.path.isdir(os.path.join(
            _nc_files_root, *NC._project_segments("Orbit")))

        # == 27b. plans, public keys and site archives on Nextcloud =======
        from petacore import ncarchive as NA                # noqa: E402
        from petacore import plans as _np                    # noqa: E402
        from petacore import sitearchive as _nsa             # noqa: E402
        _na_saved = (config.get("backup_provider"), _nsa.on_sync_due)
        config.set("backup_provider", "nextcloud")
        try:
            # the plans of two computers meet in Petacore's own corner
            _np.save(_nc_proj, [{"title": "Fix & ship", "created": 1.0,
                                 "priority": 1}])
            _np.sync(_nc_proj, "Orbit")
            _np_doc = os.path.join(_nc_files_root, *NS._document_segments(
                "Orbit", "petacore-updates.json"))
            _np_other = tempfile.mkdtemp(prefix="plans-", dir=_nc_dir)
            _np.save(_np_other, [{"title": "Second", "created": 2.0}])
            _np_count = _np.sync(_np_other, "Orbit")
            _np_merged = sorted(p["title"] for p in _np.load(_np_other))
            _np_doc_there = os.path.isfile(_np_doc)
            _np_not_live = not os.path.exists(
                os.path.join(_ns_live, "petacore-updates.json"))
            _np_r_other_name = _nc_code(NS.put_json, "Orbit",
                                        "../../escape.json", {})
            _nk_count = NS.push_public_keys("Orbit")
            _nk_doc = open(os.path.join(_nc_files_root, *NS._document_segments(
                "Orbit", "petacore-public-keys.json")), encoding="utf-8").read()

            # an archive of a copy Nextcloud already holds sends no file
            NS.push(_nc_proj, "Orbit")
            _na_root = os.path.join(_nc_files_root, *NA._root("Orbit"))
            _na_quick = NA.current(_nc_proj, "Orbit")
            _na_preview_quick = _nsa.preview(_nc_proj, "Orbit")["quick"]
            _nc_srv.state.puts = []
            _nc_srv.state.copies = 0
            _na_main_then = open(os.path.join(_nc_proj, "main.py")).read()
            _na_e1 = _nsa.create(_nc_proj, "Orbit", note="first & best")
            _na_e1_file_puts = [n for n in _nc_srv.state.puts
                                if not n.endswith(".json")]
            _na_e1_copies = _nc_srv.state.copies

            # changed here and not sent: the site goes up from this computer
            with open(os.path.join(_nc_proj, "main.py"), "w") as f:
                f.write("print('archived from here')\n")
            _na_quick_after = NA.current(_nc_proj, "Orbit")
            _na_e2 = _nsa.create(_nc_proj, "Orbit", note="second")
            _na_e2_dir = os.path.join(_na_root, _na_e2["id"])
            _na_e2_main = open(os.path.join(_na_e2_dir, "main.py")).read()
            _na_e2_env = os.path.exists(os.path.join(_na_e2_dir, ".env"))
            _na_live_untouched = open(os.path.join(_ns_live, "main.py")).read() \
                == _na_main_then
            _na_list = _nsa.list_archives("Orbit")

            # putting one back keeps what it replaces, and only that
            with open(os.path.join(_nc_proj, "main.py"), "w") as f:
                f.write("print('after the archives')\n")
            _na_before = {b["id"] for b in _nc_gd.list_backups(
                _nc_proj, "Orbit", include_drive=False)}
            # a backup made this very second must not be mixed into
            _na_same_second = os.path.join(
                _nc_gd._local_backups(_nc_proj), _nc_gd._stamp())
            os.makedirs(_na_same_second, exist_ok=True)
            with open(os.path.join(_na_same_second, "main.py"), "w") as f:
                f.write("an earlier backup's main.py\n")
            _nsa.restore(_nc_proj, "Orbit", _na_e1["id"])
            _na_earlier_intact = open(os.path.join(
                _na_same_second, "main.py")).read() == \
                "an earlier backup's main.py\n"
            _na_before.add(os.path.basename(_na_same_second))
            _na_main_back = open(os.path.join(_nc_proj, "main.py")).read()
            _na_restore_kept = [b for b in _nc_gd.list_backups(
                _nc_proj, "Orbit", include_drive=False)
                if b["id"] not in _na_before and b["kind"] == "restore"]
            _na_kept_files = sorted(f for b in _na_restore_kept
                                    for f, _sz in b["files"])

            # brought down into a folder of its own
            _na_dl_dir = tempfile.mkdtemp(prefix="dl-", dir=_nc_dir)
            _na_dl = _nsa.download("Orbit", _na_e2["id"], _na_dl_dir)
            _na_dl_main = open(os.path.join(_na_dl, "main.py")).read()

            # a file list written by someone hostile goes nowhere
            _na_outside = os.path.join(_nc_dir, "archive-escape.txt")
            with open(os.path.join(_na_root, _na_e2["id"] + NA.FILES),
                      "w") as f:
                _njson.dump({"files": {"../../archive-escape.txt":
                                       [1, "0" * 40]}}, f)
            _na_r_hostile = _nc_code(_nsa.download, "Orbit", _na_e2["id"],
                                     _na_dl_dir)
            _na_escaped = os.path.exists(_na_outside)

            # deleting one leaves the others; a made-up name is refused
            try:
                _nsa.remove("Orbit", "../Orbit")
                _na_r_bad_id = ""
            except _nsa.ArchiveError as error:
                _na_r_bad_id = str(error)
            _nsa.remove("Orbit", _na_e2["id"])
            _na_after_remove = [a["id"] for a in _nsa.list_archives("Orbit")]
            _na_live_still = os.path.isfile(os.path.join(_ns_live, "main.py"))

            # an encrypted project has no plain archive here either
            config.set_project_field(_nc_proj, "encrypt_mode", "password")
            try:
                _nsa.create(_nc_proj, "Orbit")
                _na_r_enc = ""
            except _nsa.ArchiveError as error:
                _na_r_enc = str(error)
            config.set_project_field(_nc_proj, "encrypt_mode", "none")
            try:
                _nsa.create(_nc_proj, "Never Sent", of="drive")
                _na_r_never = ""
            except _nsa.ArchiveError as error:
                _na_r_never = str(error)

            # archives on sync: once a day, of the copy about to be replaced
            _nsa.on_sync_due = lambda path: True
            config.set_project_field(_nc_proj, "nc_arch_at", 0)
            _na_n0 = len(_nsa.list_archives("Orbit"))
            _na_daily1 = _nsa.before_nc_push(_ns_entry(), "before upload")
            _na_daily2 = _nsa.before_nc_push(_ns_entry(), "before upload")
            _na_n1 = len(_nsa.list_archives("Orbit"))
        finally:
            config.set("backup_provider", _na_saved[0])
            _nsa.on_sync_due = _na_saved[1]
finally:
    subprocess.run, subprocess.Popen = _nc_real_run, _nc_real_popen
    (NC.CHUNK, NC.SINGLE, NC._stamp, NC.Client.quota) = _nc_saved
    if "_ns_saved" in globals():
        config.set("machine_id", _ns_saved[2])
    if _nc_saved_env is None:
        os.environ.pop("SSL_CERT_FILE", None)
    else:
        os.environ["SSL_CERT_FILE"] = _nc_saved_env

check("no connection is attempted before a client certificate exists",
      _nc_r_nocert == "no-cert")
check("the certificate request is for an ECDSA P-256 key made here",
      isinstance(_nc_csr.public_key(), _nec.EllipticCurvePublicKey)
      and _nc_csr.public_key().curve.name == "secp256r1"
      and _nc_csr.is_signature_valid)
check("the request names this device",
      _nc_csr.subject.get_attributes_for_oid(_nOID.COMMON_NAME)[0].value
      == "laptop")
check("the request is offered as a file to send to the administrator",
      open(_nc_saved_req).read() == _nc_csr_pem)
check("while it waits for its certificate the page can say so",
      _nc_pending["state"] == "pending")
check("the private key is written encrypted, never in the clear",
      b"BEGIN ENCRYPTED PRIVATE KEY" in _nc_newkey_raw
      and b"BEGIN PRIVATE KEY" not in _nc_newkey_raw)
check("the private key file is owner-only (0600) in an owner-only folder",
      _nc_keymode == 0o600 and _nc_storemode == 0o700)
check("the passphrase that opens the key lives in the keyring",
      bool(vault.get(NC.SECRET_KEY)))
check("the administrator's signed certificate is paired with the key",
      _nc_r_import == "" and _nc_ready["state"] == "ready"
      and _nc_ready["subject"] == "laptop")
check("once answered, the request and its key file are not left behind",
      not os.path.exists(NC.NEW_KEY_FILE) and not os.path.exists(NC.CSR_FILE))
check("server certificates are always verified, host name included",
      _nc_ctx.verify_mode == _nssl.CERT_REQUIRED and _nc_ctx.check_hostname)
check("only TLS 1.2 and 1.3 are offered",
      _nc_ctx.minimum_version >= _nssl.TLSVersion.TLSv1_2)
_nc_src = open(NC.__file__, encoding="utf-8").read()
check("there is no way in the code to turn server verification off",
      not any(bad in _nc_src for bad in (
          "CERT_NONE", "check_hostname = False", "_create_unverified_context",
          "verify=False", "insecure")))
check("a server whose certificate does not verify is refused, and said so",
      _nc_r_servercert == "server-cert")
check("the user's curl test: certificate and app password give 207",
      _nc_207 == 207)
check("the user's curl test: certificate without a password gives 401",
      _nc_401 == 401)
check("a wrong app password is reported as a sign-in problem",
      _nc_r_wrong == "auth")
check("the quota is read back from the server",
      isinstance(_nc_quota.get("free"), int) and _nc_quota["free"] > 0)
check("a .p12 with the wrong password is refused with that reason",
      _nc_r_p12_wrong == "p12-password")
check("a .p12 bundle is imported with its password",
      _nc_r_p12 == "")
check("a new certificate moves the old pair aside instead of deleting it",
      len(_nc_kept_old) == 1 and os.path.isfile(os.path.join(
          NC.OLD, _nc_kept_old[0], "client.key")))
check("a certificate the server rejects in the handshake is named as such",
      _nc_r_rejected == "client-cert")
check("a connection dropped right after it opens means the certificate",
      _nc_r_dropped == "client-cert")
check("a server that cannot be reached is not blamed on the certificate",
      _nc_r_refused == "unreachable" and _nc_r_dns == "unreachable")
check("the two are different sentences for the user",
      _i18n.translator(NC.message_key("client-cert"))
      != _i18n.translator(NC.message_key("unreachable")))
_was_nc = _i18n.translator.lang
_i18n.translator.set_language("tr")
check("the certificate message reads as the owner wrote it (Turkish)",
      _i18n.translator(NC.message_key("client-cert"))
      == "İstemci sertifikası eksik, geçersiz veya iptal edilmiş.")
_i18n.translator.set_language(_was_nc)
check("an encrypted key with the wrong password is refused",
      _nc_r_key_wrong == "key-password")
check("a certificate that does not match its key is refused",
      _nc_r_mismatch == "cert-mismatch")
check("a certificate and key file are imported, and they work",
      _nc_r_back == "" and _nc_r_again == "")
check("Login Flow v2 waits until the user has approved",
      _nc_poll1 is None and _nc_poll2 == _NC_USER)
check("Login Flow v2 keeps the app password in the keyring",
      vault.get(NC.SECRET_APP) == _NC_APP)
check("a login page on another host is refused",
      not NC._same_host("https://elsewhere.example/login", _nc_url)
      and NC._same_host(_nc_url + "/login", _nc_url))
check("no backup is made without a backup password",
      _nc_r_nopw == "no-password")
check("a backup is listed once it is on the server",
      len(_nc_list) == 1 and _nc_list[0]["id"] == _nc_first["ident"])
check("the server receives only ciphertext",
      _NC_MARK not in _nc_server_bytes and b"orbit v1" not in _nc_server_bytes
      and b"notes.txt" not in _nc_server_bytes)
check("the sealed file starts with Petacore's own header",
      _nc_server_bytes.count(NC.MAGIC) >= 1)
check("credential files are left out of a backup, encrypted or not",
      _nc_first["left_out"] == 1
      and b"env-secret-REGRESSION" not in _nc_server_bytes)
check("what arrived on the server is the size that was sent",
      _nc_list[0]["bytes"] == _nc_first["size"])
check("the sealed copy here is removed once the server has it",
      _nc_outbox_after == [])
check("a connection lost mid-upload is reported as interrupted",
      _nc_r_cut == "interrupted")
check("the interrupted backup waits to carry on",
      _nc_waiting is not None and _nc_chunks_total >= 5)
check("carrying on sends only the pieces the server is missing",
      _nc_resent == _nc_chunks_total - 2,
      f"{_nc_resent} PUTs for {_nc_chunks_total} chunks")
check("the resumed backup is the same one, finished",
      _nc_waiting is not None
      and _nc_resumed["ident"] == _nc_waiting["ident"]
      and _nc_list2[0]["id"] == _nc_waiting["ident"])
check("a full account is said plainly before uploading",
      _nc_r_full_early == "quota")
check("507 Insufficient Storage becomes the same plain message",
      _nc_r_full_507 == "quota" and NC.message_key("quota") == "nc_err_quota")
check("a backup that cannot finish can be given up without leftovers",
      _nc_pending_gone)
check("a wrong backup password is named, and nothing is changed",
      _nc_r_badpw == "bad-password" and _nc_untouched)
check("a restore puts the backed-up files back",
      _nc_main_after == "print('orbit v1')\n")
check("a restore keeps every file it overwrites",
      _nc_kept_ok and _nc_restored.get("kept", 0) >= 1)
check("the kept files are listed with the other local backups",
      _nc_kept_dir.startswith(_nc_gd.LOCAL_BACKUPS)
      and os.path.isfile(_nc_kept_dir + ".json"))
check("a restore never removes files the backup does not have",
      _nc_only_here and "env-secret-REGRESSION" in _nc_env_kept)
check("an interrupted download carries on from its part file",
      _nc_restored.get("ident") == _nc_latest)
check("a server that ignores the range still gives a good restore",
      _nc_r_norange == "")
check("a file damaged on the server is refused before anything changes",
      _nc_r_tamper == "corrupt" and _nc_tamper_untouched)
check("a backup name that is not Petacore's own is refused",
      _nc_r_badid == "bad-id")
check("with no limit set, every backup is kept",
      _nc_all_kept == 3)
check("'keep the newest N' keeps exactly that many",
      len(_nc_after_count) == 2
      and _nc_after_count[0] == _nc_r4["ident"])
check("'keep N days' still keeps the newest backup",
      _nc_after_days == [_nc_r5["ident"]])
check("sealing and opening give back the same bytes",
      _nc_roundtrip)
check("a sealed file cut short is refused, not half opened",
      _nc_r_trunc == "corrupt")
check("a header asking for absurd memory is refused",
      _nc_r_greedy == "corrupt")

_nc_secrets = [_NC_APP, _NC_BACKUP, _NC_P12, vault.get(NC.SECRET_KEY, "x"),
               "poll-token-REGRESSION"]
_nc_said = _nc_out.getvalue() + _nc_err.getvalue()
check("no password, passphrase or token appears in any output",
      not any(s in _nc_said for s in _nc_secrets))
check("no secret is ever on a command line",
      not any(s in line for s in _nc_secrets for line in _nc_argv))
with open(CONFIG_FILE, encoding="utf-8") as f:
    _nc_cfg = f.read()
check("no secret is written to config.json",
      not any(s in _nc_cfg for s in _nc_secrets))
_nc_disk = _nc_tree_bytes(os.environ["XDG_CONFIG_HOME"]) + _nc_tree_bytes(
    os.environ["XDG_DATA_HOME"])
_nc_store_bytes = _nc_tree_bytes(NC.STORE)
check("no secret is written anywhere in Petacore's own folders",
      not any(s.encode() in _nc_disk for s in _nc_secrets))
check("no private key is ever written unencrypted",
      b"BEGIN PRIVATE KEY" not in _nc_store_bytes
      and b"BEGIN EC PRIVATE KEY" not in _nc_store_bytes)
check("printing a client, a job or a login flow shows no secret",
      not any(s in repr(_nc_cl) + repr(_nc_job) + repr(_nc_flow)
              for s in _nc_secrets))
check("every failure carries only a short code",
      all(len(c) < 20 and " " not in c for c in (
          _nc_r_wrong, _nc_r_rejected, _nc_r_dropped, _nc_r_full_507,
          _nc_r_badpw)))
from petacore import config as _nc_config_mod             # noqa: E402
check("the defaults hold no secret, only where and how many",
      not any(k in _nc_config_mod.DEFAULTS
              for k in (NC.SECRET_APP, NC.SECRET_BACKUP, NC.SECRET_KEY))
      and _nc_config_mod.DEFAULTS.get("nc_keep_count") == 0
      and _nc_config_mod.DEFAULTS.get("nc_keep_days") == 0)
check("every message the backups can show is translated",
      all(k in _i18n._S for k in set(NC.MESSAGES.values()) | {"nc_err_other"}))
_nc_gtk = open(os.path.join("petacore", "pages.py"), encoding="utf-8").read()
_nc_gw = open(os.path.join("petacore", "window.py"), encoding="utf-8").read()
_nc_gd_src = open(os.path.join("petacore", "dialogs.py"),
                  encoding="utf-8").read()
check("Nextcloud is not a separate page in the sidebar",
      '"nextcloud_page"' not in _nc_gw
      and "class NextcloudPage" not in _nc_gtk)
check("failures are worded through the backend's own table",
      "nextcloud.message_key" in _nc_gd_src)

section("27. Nextcloud: the live copy and the schedule")
check("a project never sent is one to send", _ns_status0 == "push")
check("the live copy is the project's own files, readable in Nextcloud",
      _ns_live_main == "print('live v1')\n" and _ns_first["sent"] >= 2)
check("credential files never go into the live copy",
      not _ns_env_sent)
check("once sent, the project and Nextcloud are in step",
      _ns_status1 == "same")
check("a change here is noticed as one to send", _ns_status2 == "push")
check("only what changed is sent again",
      _ns_second_puts == sorted(["main.py", "new.txt", "Orbit.json"]),
      str(_ns_second_puts))
check("a file an upload replaces is kept on Nextcloud, not overwritten",
      _ns_kept_old_main)
check("a file removed here is moved aside on Nextcloud, never deleted",
      _ns_notes_gone_live and any(k.endswith("src/notes.txt")
                                  for k in _ns_kept))
check("another computer brings the project in whole",
      _ns_same_files and _ns_got["fetched"] >= 2)
check("a newer copy from another computer, nothing changed here: pull",
      _ns_status3 == "pull")
check("bringing it in updates the project",
      _ns_main_now == "print('sent from the desktop')\n"
      and _ns_status4 == "same")
check("what bringing it in replaced is kept in the local backups",
      len(_ns_local_kept) >= 1)
check("changes on both sides are a conflict for the user to decide",
      _ns_status5 == "conflict")
check("a large file goes in pieces and arrives whole",
      _ns_r_big == "" and _ns_big_ok)
check("Petacore's own folder is never listed as a project",
      _ns_projects == ["Orbit"])
check("a path climbing out of the project is refused",
      _ns_r_dotdot == "bad-path" and _ns_r_abs == "bad-path")
check("a .git folder from the server is refused",
      _ns_r_git == "bad-path")
check("a symlink in the project cannot carry a download outside it",
      _ns_r_link == "bad-path" and _ns_outside_empty)
check("an encrypted project is never sent in the clear, nor pulled plainly",
      _ns_r_enc == "encrypted" and _ns_r_enc_pull == "encrypted")
check("an automatic backup is due the first time",
      _ns_due_first)
check("right after a backup, none is due",
      not _ns_due_after)
check("an unchanged project gets no new backup, however long it waits",
      not _ns_due_unchanged)
check("a changed project gets one once the interval has passed",
      _ns_due_changed and not _ns_due_soon)
check("with the schedule off, backups are left to the user",
      not _ns_due_off)
check("a project with no files is never due, so it cannot hold up the rest",
      not _ns_due_bare and _ns_due_filled)
check("sealed backups live in Petacore's own corner of the folder",
      _ns_sealed_where)
check("Google Drive stays the default; Nextcloud syncs and backs up daily",
      _nc_config_mod.DEFAULTS.get("backup_provider") == "gdrive"
      and _nc_config_mod.DEFAULTS.get("nc_autosync") is True
      and _nc_config_mod.DEFAULTS.get("nc_backup_hours") == 24)
check("the setup asks where projects go",
      "backup_provider" in _nc_gd_src)
check("the header swaps the Drive button for Nextcloud's",
      '"nextcloud"' in _nc_gw)
check("every new message is translated",
      all(k in _i18n._S for k in ("nc_err_encrypted", "nc_err_bad_path")))

# Rust's build output is rebuilt by cargo and can run to many gigabytes;
# a folder of the user's own called "target" is still theirs to keep.
_ns_rust = tempfile.mkdtemp(prefix="nc-rust-")
os.makedirs(os.path.join(_ns_rust, "target", "debug"))
os.makedirs(os.path.join(_ns_rust, "docs", "target"))
for _rel in ("Cargo.toml", "src.rs", "target/debug/big.o",
             "docs/target/plan.md"):
    open(os.path.join(_ns_rust, _rel), "w").write("x\n")
_ns_rust_take = sorted(NC._walk(_ns_rust)[0])
check("Rust's build folder stays home, a folder merely named so does not",
      _ns_rust_take == ["Cargo.toml", "docs/target/plan.md", "src.rs"],
      str(_ns_rust_take))
check("after sending, the user is told how many files went up",
      NS.sent_message(_ns_second) == ("nc_sync_done", 2),
      str(NS.sent_message(_ns_second)))
check("a send that found nothing new says so, never 'sent'",
      _ns_again["sent"] == 0 and _ns_again["removed"] == 0
      and NS.sent_message(_ns_again)[0] == "nc_sync_same")
check("a send that only put removed files aside says that",
      NS.sent_message({"sent": 0, "removed": 3}) == ("nc_sync_removed", 3))
check("an automatic round reports what it sent",
      all("sent.append((project, result))" in src
          and "ncsync.sent_message(pushed)" in src
          for src in (_nc_gw,)))
# The watcher: a save goes up once the folder has settled, not mid-burst.
_nw_dir = tempfile.mkdtemp(prefix="nc-watch-")
open(os.path.join(_nw_dir, "a.txt"), "w").write("one\n")
_nw_project = {"name": "W", "path": _nw_dir}
_nw = NS.Watch()
_nw_first = _nw.look([_nw_project])            # learns how it stands
open(os.path.join(_nw_dir, "a.txt"), "w").write("one and two\n")
_nw_changing = _nw.look([_nw_project])         # changed: wait a look
_nw_settled = _nw.look([_nw_project])          # unchanged since: send
_nw.handled([_nw_dir])
_nw_after = _nw.look([_nw_project])
check("a project is not sent just because Petacore started",
      _nw_first == [])
check("a change still being made is not sent half-way",
      _nw_changing == [])
check("a change that has settled is sent within seconds",
      _nw_settled == [_nw_project] and NS.WATCH_SECONDS <= 10)
check("once sent, an unchanged project is left alone",
      _nw_after == [])
check("other computers' changes are looked for every minute by default",
      _nc_config_mod.DEFAULTS.get("nc_check_minutes") == 1
      and "nc_sync_minutes" not in _nc_config_mod.DEFAULTS)
check("the window watches the projects and sends what settled",
      all("_nc_watch_tick" in src and "WATCH_SECONDS" in src
          and "nc_autosync(only=settled)" in src for src in (_nc_gw,)))
check("one project's failure does not stop the round for the others",
      all("except Exception as error:" in src
          and "nextcloud sync:" in src for src in (_nc_gw,)))
check("signing in from Settings closes the sign-in window",
      "say(self.parent_window" in _nc_gd_src)
_nc_srv.shutdown()
_nc_srv_bad.shutdown()
_nc_dead.close()

section("27b. Nextcloud: plans, public keys and site archives")
check("plans go to Petacore's own corner on Nextcloud",
      _np_doc_there and _np_not_live)
check("the plans of two computers are merged, not overwritten",
      _np_merged == ["Fix & ship", "Second"] and _np_count == 2)
check("only Petacore's own documents can be written there",
      _np_r_other_name == "bad-path")
check("only the public halves of the signing keys go to Nextcloud",
      "PRIVATE KEY" not in _nk_doc and _nk_count >= 0)
check("an archive of the copy Nextcloud already has is made on the server",
      _na_quick and _na_preview_quick and _na_e1_copies == 1
      and _na_e1_file_puts == [])
check("a site changed here is archived from here, credential files left out",
      not _na_quick_after and _na_e2_main == "print('archived from here')\n"
      and not _na_e2_env)
check("archiving never changes the live copy",
      _na_live_untouched)
check("archives are listed newest first, with their labels",
      [a["id"] for a in _na_list][:2] == [_na_e2["id"], _na_e1["id"]]
      and _na_list[1]["note"] == "first best" and _na_list[0]["files"] >= 2)
check("putting an archive back restores its files",
      _na_main_back == _na_main_then)
check("what a restore replaces is kept as a backup, and nothing else",
      _na_kept_files == ["main.py"],
      f"kept {_na_kept_files} in {len(_na_restore_kept)} backup(s)")
check("a restore never mixes its files into a backup of the same second",
      _na_earlier_intact)
check("an archive can be brought down into a folder of its own",
      _na_dl_main == "print('archived from here')\n"
      and os.path.dirname(_na_dl) == _na_dl_dir)
check("a hostile archive file list cannot write outside the folder",
      _na_r_hostile == "bad-path" and not _na_escaped)
check("deleting an archive leaves the others and the project alone",
      _na_e2["id"] not in _na_after_remove and _na_e1["id"] in _na_after_remove
      and _na_live_still)
check("an archive name Petacore did not make is refused",
      _na_r_bad_id == "bad-id")
check("an encrypted project is never archived in the clear on Nextcloud",
      _na_r_enc == "encrypted")
check("a project never sent has no live copy to archive",
      _na_r_never == "not-on-drive")
check("archives on sync come once a day, not with every save",
      _na_daily1 is not None and _na_daily2 is None and _na_n1 == _na_n0 + 1)
check("the window archives before a push, never instead of it",
      "sitearchive.before_nc_push(project, auto_note)" in _nc_gw
      and _nc_gw.count("before_nc_push") == 2)

# --------------------------------------------------------------------------- #
section("28. Text is shown as it is written")
# A plan named "Fix & ship" or a key "Name <mail@example.com>" once vanished
# from the window: Pango refused the markup. One module fixes it for every
# widget; each module that builds widgets must load it first.
_pl_src = {p: open(os.path.join("petacore", *p.split("/")),
                   encoding="utf-8").read()
           for p in ("window.py", "pages.py", "dialogs.py", "gtkplain.py")}
check("every module that builds widgets loads the plain-text fix",
      all("from . import gtkplain" in _pl_src[p]
          for p in ("window.py", "pages.py", "dialogs.py")))
check("rows, groups, status pages and toasts all read text plainly",
      all(name in _pl_src["gtkplain.py"]
          for name in ("Adw.PreferencesRow", "Adw.Toast",
                       "Adw.PreferencesGroup", "Adw.StatusPage")))
check("no text is escaped by hand, which would now show '&amp;'",
      not any("markup_escape_text" in _pl_src[p]
              for p in ("window.py", "pages.py", "dialogs.py")))

# --------------------------------------------------------------------------- #
section("29. One interface")
# --------------------------------------------------------------------------- #
# The KDE build is gone. An older install may still say "ui": "kde" in its
# config or pass --kde from a desktop shortcut; it must open the one window
# there is instead of looking for one that is not there.
_one_launch = open(os.path.join(ROOT, "petacore", "launcher.py"),
                   encoding="utf-8").read()
_one_main = open(os.path.join(ROOT, "petacore", "main.py"),
                 encoding="utf-8").read()
check("the KDE build is not shipped any more",
      not os.path.exists(os.path.join(ROOT, "petacore", "qt")))
check("nothing in Petacore still imports Qt",
      not any(_re.search(r"^\s*(from|import) PySide6", open(
          os.path.join(ROOT, "petacore", f), encoding="utf-8").read(), _re.M)
              for f in os.listdir(os.path.join(ROOT, "petacore"))
              if f.endswith(".py")))
check("an old 'ui: kde' setting or --kde flag opens the GNOME window",
      "qt" not in _one_launch.split("def main", 1)[1]
      and '"ui"' not in _one_launch
      and '"--kde"' in _one_main and "own_flags" in _one_main)
check("the installer no longer asks for Qt",
      "PySide6" not in open(os.path.join(ROOT, "install.sh"),
                            encoding="utf-8").read()
      and "pyside" not in open(os.path.join(ROOT, "install.sh"),
                               encoding="utf-8").read())
check("Settings offers no switch to an interface that is gone",
      not any(k in _i18n._S for k in ("switch_ui", "ui_kde"))
      and "_switch_ui" not in _nc_gd_src)

# --------------------------------------------------------------------------- #
section("30. Transfers hold against a quantum computer")
# --------------------------------------------------------------------------- #
# Real connections on this machine only: Python's TLS against small servers,
# the installed rclone and git against a port that reads their first
# message, and the installed ssh against a server that speaks just enough of
# the protocol to agree on a key exchange, or to have none in common.
import http.server as _pq_http                              # noqa: E402
import socket as _pq_socket                                 # noqa: E402
import ssl as _pq_ssl                                       # noqa: E402
import struct as _pq_struct                                 # noqa: E402
import threading as _pq_threading                           # noqa: E402
import urllib.error as _pq_ue                               # noqa: E402
from petacore import pq as PQ                               # noqa: E402

check("a sync with Nextcloud was seen to be post-quantum, or said not to be",
      PQ.seen.get("Nextcloud") is (_pq_ssl.OPENSSL_VERSION_INFO >= (3, 5)),
      str(PQ.seen))


def _pq_certificate(folder):
    import datetime as _dt
    import ipaddress as _ip
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _dt.timedelta(days=1))
            .not_valid_after(now + _dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(_ip.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(True, None), True)
            .sign(key, hashes.SHA256()))
    path = os.path.join(folder, "pq.pem")
    with open(path, "wb") as f:
        f.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    return path


class _PQHandler(_pq_http.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class _PQServer(_pq_http.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def _pq_visit(pem, prepare):
    """What `seen` says after one request to a server set up by `prepare`."""
    server_ctx = _pq_ssl.SSLContext(_pq_ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(pem)
    prepare(server_ctx)
    server = _PQServer(("127.0.0.1", 0), _PQHandler)
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    _pq_threading.Thread(target=server.serve_forever, daemon=True).start()
    PQ.seen.pop("localhost", None)
    try:
        with PQ.urlopen(f"https://localhost:{server.server_address[1]}/",
                        timeout=5) as reply:
            reply.read()
    finally:
        server.shutdown()
        server.server_close()
    return PQ.seen.get("localhost")


_pq_dir = tempfile.mkdtemp()
_pq_pem = _pq_certificate(_pq_dir)
_pq_told = []
PQ.listen(_pq_told.append)
_pq_refused = False
try:
    _pq_visit(_pq_pem, lambda ctx: None)
except _pq_ue.URLError as _e:
    _pq_refused = isinstance(_e.reason, _pq_ssl.SSLCertVerificationError)
check("a watched connection still refuses a certificate nobody vouches for",
      _pq_refused)
_pq_cert_env = os.environ.get("SSL_CERT_FILE")
os.environ["SSL_CERT_FILE"] = _pq_pem
try:
    _pq_told.clear()
    if _pq_ssl.OPENSSL_VERSION_INFO >= (3, 5):
        check("a server that knows the hybrid exchange gets it",
              _pq_visit(_pq_pem, lambda ctx: None) is True and not _pq_told)
    else:
        skip("a server that knows the hybrid exchange gets it",
             "needs OpenSSL 3.5")
    check("a server without it is still reached, and the user is told",
          _pq_visit(_pq_pem, lambda ctx: ctx.set_ecdh_curve("prime256v1"))
          is False and _pq_told == ["localhost"])

    def _pq_old(ctx):
        ctx.maximum_version = _pq_ssl.TLSVersion.TLSv1_2
    _pq_told.clear()
    check("TLS 1.2, which has no such exchange, is told apart too",
          _pq_visit(_pq_pem, _pq_old) is False and _pq_told == ["localhost"])
finally:
    if _pq_cert_env is None:
        os.environ.pop("SSL_CERT_FILE", None)
    else:
        os.environ["SSL_CERT_FILE"] = _pq_cert_env

check("a Go program is asked for the hybrid without losing its settings",
      PQ.go_env({"GODEBUG": "http2client=0,tlsmlkem=0", "A": "1"})
      == {"GODEBUG": "http2client=0,tlsmlkem=1", "A": "1"})
if _sh20.which("rclone"):
    check("rclone, as Petacore starts it, offers a post-quantum exchange",
          PQ.offers("rclone") is True)
else:
    skip("rclone, as Petacore starts it, offers a post-quantum exchange",
         "rclone is not installed")
_pq_git = PQ.offers("git")
_pq_told.clear()
_pq_was = PQ.seen.pop("GitHub", None)
PQ.record_git("https://github.com/someone/something.git")
check("git's own https connection is measured, and said when it falls short",
      _pq_git in (True, False)
      and _pq_told == ([] if _pq_git else ["GitHub"]))
PQ.seen["GitHub"] = False
_pq_told.clear()
PQ.record_git("https://github.com/someone/something.git")
check("GitHub's own answer counts, whatever git can do",
      _pq_told == ["GitHub"])
PQ.seen.pop("GitHub", None)
if _pq_was is not None:
    PQ.seen["GitHub"] = _pq_was

_pq_sources = {name: open(os.path.join(ROOT, "petacore", name),
                          encoding="utf-8").read()
               for name in ("github.py", "virustotal.py", "gdrive.py",
                            "crypto.py", "nextcloud.py")}
check("every rclone run gets that environment",
      all("pq.go_env(" in part[:420]
          for name in ("gdrive.py", "crypto.py")
          for part in _pq_sources[name].split('(["rclone"] + args')[1:])
      and sum(_pq_sources[n].count('(["rclone"] + args')
              for n in ("gdrive.py", "crypto.py")) == 4)
check("no connection that carries files is opened unwatched",
      not any("urllib.request.urlopen(" in text
              for text in _pq_sources.values())
      and 'pq.watch(ctx, "Nextcloud")' in _pq_sources["nextcloud.py"])


def _pq_ssh_server(kex):
    """Speak SSH up to the key exchange with `kex` as the only choice; give
    back the port and a list that fills with the size of the key sent."""
    listener = _pq_socket.create_server(("127.0.0.1", 0))
    sizes = []

    def serve():
        listener.settimeout(20)
        while True:
            try:
                conn, _address = listener.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as stream:
                try:
                    conn.settimeout(5)
                    conn.sendall(b"SSH-2.0-Test\r\n")
                    stream.readline()

                    def names(text):
                        return _pq_struct.pack(">I", len(text)) + text.encode()
                    lists = [kex, "ssh-ed25519"] + ["aes256-gcm@openssh.com"
                                                    ] * 2 + [
                        "hmac-sha2-256"] * 2 + ["none"] * 2 + ["", ""]
                    body = (b"\x14" + os.urandom(16)
                            + b"".join(map(names, lists)) + b"\0" * 5)
                    pad = 8 - (len(body) + 5) % 8 + 4
                    pad += (8 - (len(body) + 5 + pad) % 8) % 8
                    conn.sendall(_pq_struct.pack(">IB", len(body) + pad + 1,
                                                 pad) + body + b"\0" * pad)
                    while True:
                        size = _pq_struct.unpack(">I", stream.read(4))[0]
                        packet = stream.read(size)
                        if packet[1] == 30:          # the client's own key
                            sizes.append(_pq_struct.unpack(
                                ">I", packet[2:6])[0])
                            break
                except (OSError, _pq_struct.error, IndexError):
                    pass
    _pq_threading.Thread(target=serve, daemon=True).start()
    return listener, listener.getsockname()[1], sizes


_pq_hybrids = [k for k in R._choose("kex") if k in R.POST_QUANTUM]
if _pq_hybrids:
    _pq_saved = (R.check_host, R.Session.connected)
    R.check_host = lambda target: None
    R.Session.connected = lambda self: False
    try:
        for _pq_kex, _pq_want in ((_pq_hybrids[0], "hybrid"),
                                  ("curve25519-sha256", "older")):
            _pq_listen, _pq_port, _pq_sizes = _pq_ssh_server(_pq_kex)
            _pq_target = dict(_good, host="127.0.0.1", port=_pq_port)
            try:
                R.Session(_pq_target).connect()
            except R.RemoteError:
                pass                # the pretend server goes no further
            _pq_session = list(_pq_sizes)
            try:
                _pq_args = repo._rsync_args(_pq_dir, "x@127.0.0.1:/x", True)
                _pq_at = _pq_args.index("-e") + 1
                _pq_real_args = repo._rsync_args
                repo._rsync_args = lambda *a, **k: [
                    (v + f" -F /dev/null -o StrictHostKeyChecking=no"
                     f" -o UserKnownHostsFile=/dev/null -p {_pq_port}"
                     if i == _pq_at else v)
                    for i, v in enumerate(_pq_real_args(*a, **k))]
                if _sh20.which("rsync"):
                    repo._rsync(_pq_dir, "x@127.0.0.1:/x", True, 20)
            except repo.RepoError:
                pass
            finally:
                repo._rsync_args = _pq_real_args
            _pq_listen.close()
            _pq_long = [size > 1000 for size in _pq_sizes]
            if _pq_want == "hybrid":
                check("ssh agrees on a post-quantum key exchange",
                      len(_pq_session) == 1 and all(_pq_long),
                      str(_pq_sizes))
            else:
                check("a server that knows no hybrid is reached the old way",
                      len(_pq_session) == 1 and not any(_pq_long)
                      and len(_pq_sizes) == 1 + bool(_sh20.which("rsync")),
                      str(_pq_sizes))
    finally:
        R.check_host, R.Session.connected = _pq_saved
else:
    skip("ssh agrees on a post-quantum key exchange",
         "this ssh knows none")
PQ.unlisten(_pq_told.append)
shutil.rmtree(_pq_dir, ignore_errors=True)

# --------------------------------------------------------------------------- #
section("31. A package starts the program it carries")
# --------------------------------------------------------------------------- #
# The menu entry used to point at /opt/<name>/<name>, which in a Python
# project is usually a folder: the package installed and nothing opened.
import re                     # noqa: E402
_pk_dir = tempfile.mkdtemp()


def _pk_build(name, files, **kw):
    """Build a .deb of `files` and unpack it. {path: text}; a path ending in
    "*" is made executable."""
    src = tempfile.mkdtemp(dir=_pk_dir)
    for rel, text in files.items():
        path = os.path.join(src, rel.rstrip("*"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        if rel.endswith("*"):
            os.chmod(path, 0o755)
    if kw.get("git"):
        subprocess.run(["git", "init", "-q", src], check=True)
        subprocess.run(["git", "add", "-A"], cwd=src, check=True)
    out = tempfile.mkdtemp(dir=_pk_dir)
    deb = debbuild.build_deb(src, out, name, "1.0", "A <a@b.c>", "A thing",
                             "MIT")
    root = tempfile.mkdtemp(dir=_pk_dir)
    subprocess.run(["dpkg-deb", "-x", deb, root], check=True)
    control = subprocess.run(["dpkg-deb", "-f", deb], capture_output=True,
                             text=True).stdout
    apps = os.path.join(root, "usr/share/applications")
    entries = {n: open(os.path.join(apps, n)).read()
               for n in (os.listdir(apps) if os.path.isdir(apps) else [])}
    meta_dir = os.path.join(root, "usr/share/metainfo")
    meta_text = "".join(open(os.path.join(meta_dir, n)).read()
                        for n in os.listdir(meta_dir))
    return root, control, entries, meta_text


def _pk_exec(entry):
    return re.search(r"^Exec=(.*)$", entry, re.M).group(1)


if _sh20.which("dpkg-deb"):
    _pk = _pk_build("demo", {"demo/__init__.py": "", "demo-app*":
                             "#!/usr/bin/env python3\nprint('ran')\n"})
    check("a folder named like the package is not what the menu starts",
          _pk_exec(_pk[2]["demo.desktop"]) == "/opt/demo/demo-app",
          str(_pk[2]))
    check("a program in Python asks for Python",
          "Depends: python3\n" in _pk[1], _pk[1])
    check("only root may change what was installed",
          not any(os.stat(os.path.join(b, n)).st_mode & 0o022
                  for b, d, f in os.walk(os.path.join(_pk[0], "opt"))
                  for n in d + f)
          and os.access(os.path.join(_pk[0], "opt/demo/demo-app"), os.X_OK))
    _pk = _pk_build("demo", {"main.py": "print(1)\n"})
    check("a plain script is started with its interpreter",
          _pk_exec(_pk[2]["demo.desktop"])
          == "/usr/bin/python3 /opt/demo/main.py")
    _pk = _pk_build("demo", {"demo.py/notes.txt": "x", "lib.c": "int a;\n"})
    check("a project with nothing to start gets no menu entry",
          not _pk[2] and "launchable" not in _pk[3]
          and 'type="generic"' in _pk[3], str(_pk[2]))
    _pk = _pk_build("demo", {
        "bin/tool*": "#!/bin/sh\n", "icons/48x48/org.x.Demo.png": "png",
        "data/org.x.Demo.desktop":
            "[Desktop Entry]\nType=Application\nName=My Demo\n"
            "Name[tr]=Demom\nExec=tool --open %U\nTryExec=tool\n"
            "Icon=org.x.Demo\n"})
    _pk_own = _pk[2].get("org.x.Demo.desktop", "")
    check("the project's own menu entry is kept, pointing at the program",
          list(_pk[2]) == ["org.x.Demo.desktop"]
          and _pk_exec(_pk_own) == "/opt/demo/bin/tool --open %U"
          and "Name[tr]=Demom" in _pk_own and "TryExec" not in _pk_own,
          str(_pk[2]))
    check("its icon goes where the desktop looks for it",
          os.path.isfile(os.path.join(
              _pk[0], "usr/share/icons/hicolor/48x48/apps/org.x.Demo.png"))
          and ">org.x.Demo.desktop</launchable>" in _pk[3])
    _pk = _pk_build("demo", {
        "main.py": "print(1)\n", "debian/control":
            "Source: demo\n\nPackage: demo\nDepends: python3 (>= 3.9), git,\n"
            " ${misc:Depends}, bad name, x; rm -rf /,\n git | mercurial\n"
            "Recommends: rclone\nDescription: x\n"})
    check("what debian/control asks for is asked of apt, and nothing else",
          "\nDepends: python3 (>= 3.9), git, git | mercurial\n" in _pk[1]
          and "\nRecommends: rclone\n" in _pk[1]
          and "rm -rf" not in _pk[1], _pk[1])
    _pk = _pk_build("demo", {
        "main.py": "print(1)\n", "NOTES.md": "mine", "server/a/b.txt": "mine",
        ".gitattributes": "NOTES.md export-ignore\nserver export-ignore\n"},
        git=True)
    check("files marked export-ignore stay out of the package",
          not os.path.exists(os.path.join(_pk[0], "opt/demo/NOTES.md"))
          and not os.path.exists(os.path.join(_pk[0], "opt/demo/server"))
          and os.path.isfile(os.path.join(_pk[0], "opt/demo/main.py")))

    _pk_src = os.path.dirname(os.path.abspath(__file__))
    _pk_deb = debbuild.build_deb(_pk_src, tempfile.mkdtemp(dir=_pk_dir),
                                 "petacore", "1.0", "P", "Petacore",
                                 "GPL-3.0-only")
    _pk_root = tempfile.mkdtemp(dir=_pk_dir)
    subprocess.run(["dpkg-deb", "-x", _pk_deb, _pk_root], check=True)
    _pk_entry = open(os.path.join(
        _pk_root, "usr/share/applications/io.petacore.Petacore.desktop")
    ).read()
    _pk_start = _pk_root + _pk_exec(_pk_entry)
    check("Petacore's own package starts Petacore",
          os.access(_pk_start, os.X_OK) and os.path.isfile(_pk_start)
          and "petacore.main" in open(_pk_start).read(), _pk_entry)
    _pk_fields = subprocess.run(["dpkg-deb", "-f", _pk_deb],
                                capture_output=True, text=True).stdout
    _pk_named = set(re.findall(r"[a-z0-9][a-z0-9+.-]+", " ".join(
        line.partition(":")[2] for line in _pk_fields.splitlines()
        if line.startswith(("Depends:", "Recommends:")))))
    _pk_script = open(os.path.join(_pk_src, "install.sh")).read()
    _pk_wanted = set(" ".join(re.findall(
        r'^(?:COMMON|GNOME_PKGS)="([^"]*)"', _pk_script, re.M)).split())
    check("the package asks for everything install.sh installs",
          len(_pk_wanted) > 15 and not _pk_wanted - _pk_named,
          str(_pk_wanted - _pk_named))
else:
    skip("package contents", "dpkg-deb not installed")
shutil.rmtree(_pk_dir, ignore_errors=True)

_lic_root = os.path.dirname(os.path.abspath(__file__))
_lic_texts = [open(os.path.join(_lic_root, n), encoding="utf-8").read()
              for n in ("README.md", "petacore/dialogs.py",
                        "petacore/main.py")]
check("one licence everywhere: GPL-3.0",
      "Version 3, 29 June 2007" in open(os.path.join(
          _lic_root, "LICENSE"), encoding="utf-8").read()
      and not any("rights reserved" in t.lower() for t in _lic_texts)
      and "GPL-3.0-only" in _lic_texts[0] and "GPL-3.0" in _lic_texts[1]
      and "GPL_3_0_ONLY" in _lic_texts[2])

# --------------------------------------------------------------------------- #
section("32. Publishing to a repository with a history of its own")
# --------------------------------------------------------------------------- #
from petacore import github  # noqa: E402
_sn = tempfile.mkdtemp()


def _sg(*args, cwd):
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=cwd,
        check=True, capture_output=True, text=True).stdout.strip()


_sn_bare, _sn_old = os.path.join(_sn, "r.git"), os.path.join(_sn, "old")
_sg("init", "-q", "--bare", "-b", "main", _sn_bare, cwd=_sn)
_sg("clone", "-q", _sn_bare, _sn_old, cwd=_sn)
open(os.path.join(_sn_old, "app.py"), "w").write("old\n")
_sg("add", "-A", cwd=_sn_old)
_sg("commit", "-qm", "Beta 1", cwd=_sn_old)
_sg("push", "-q", "origin", "HEAD:main", cwd=_sn_old)
_sn_first = _sg("rev-parse", "HEAD", cwd=_sn_old)

_sn_new = os.path.join(_sn, "new")
os.makedirs(os.path.join(_sn_new, "notes"))
for _n, _t in (("app.py", "new\n"), ("notes/plan.txt", "mine\n"),
               (".gitattributes", "notes export-ignore\n"
                                  ".gitattributes export-ignore\n")):
    open(os.path.join(_sn_new, _n), "w").write(_t)
gitops.init(_sn_new, _sn_bare)
_sg("add", "-A", cwd=_sn_new)
_sg("commit", "-qm", "mine", cwd=_sn_new)
_sn_head = _sg("rev-parse", "HEAD", cwd=_sn_new)

try:
    gitops.push_branch(_sn_new, "", "main", "Beta 2")
    _sn_stopped = ""
except gitops.GitError as e:
    _sn_stopped = str(e)
check("an unrelated repository is refused, not replaced",
      _sn_stopped == "diverged"
      and _sg("rev-parse", "main", cwd=_sn_bare) == _sn_first
      and _sg("rev-parse", "HEAD", cwd=_sn_new) == _sn_head)

gitops.remember_published(_sn_new, _sn_first)
_sn_commit, _k = gitops.push_branch(_sn_new, "", "main", "Beta 2")
check("the repository it publishes to gets one commit on top of the last",
      _sg("rev-parse", "main", cwd=_sn_bare) == _sn_commit
      and _sg("rev-parse", "main^", cwd=_sn_bare) == _sn_first
      and _sg("show", "main:app.py", cwd=_sn_bare) == "new")
check("private files stay here",
      _sg("ls-tree", "-r", "--name-only", "main", cwd=_sn_bare) == "app.py"
      and os.path.isfile(os.path.join(_sn_new, "notes", "plan.txt")))
check("the project's own history is not touched",
      _sg("rev-parse", "HEAD", cwd=_sn_new) == _sn_head
      and not _sg("status", "--porcelain", cwd=_sn_new))
check("with nothing new, no empty commit is made",
      gitops.push_branch(_sn_new, "", "main", "again")[0] == _sn_commit)
open(os.path.join(_sn_new, "app.py"), "w").write("newer\n")
_sn_second = gitops.push_branch(_sn_new, "", "main", "Beta 3")[0]
check("the next release goes on top of that one",
      _sg("rev-parse", "main^", cwd=_sn_bare) == _sn_commit != _sn_second
      and _sg("show", "main:app.py", cwd=_sn_bare) == "newer")
_sg("pull", "-q", "origin", "main", cwd=_sn_old)
open(os.path.join(_sn_old, "b.txt"), "w").write("someone else\n")
_sg("add", "-A", cwd=_sn_old)
_sg("commit", "-qm", "theirs", cwd=_sn_old)
_sg("push", "-q", "origin", "HEAD:main", cwd=_sn_old)
try:
    gitops.push_branch(_sn_new, "", "main", "Beta 4")
    _sn_stopped = ""
except gitops.GitError as e:
    _sn_stopped = str(e)
check("once someone else has added to it, it stops again",
      _sn_stopped == "diverged"
      and _sg("show", "main:b.txt", cwd=_sn_bare) == "someone else")
shutil.rmtree(_sn, ignore_errors=True)

check("a repository is accepted as an address or as owner/name",
      github.parse_repo("petacomm/Petacore") == ("petacomm", "Petacore")
      and github.parse_repo(" https://github.com/a/b.git ") == ("a", "b")
      and github.parse_repo("git@github.com:a/b") == ("a", "b")
      and github.parse_repo("https://example.com/a/b") is None
      and github.parse_repo("a/b/c") is None and github.parse_repo("") is None)

# --------------------------------------------------------------------------- #
print()
print("=" * 60)
print(f"  {len(PASSED)} passed, {len(FAILED)} failed"
      + (f", {len(SKIPPED)} skipped" if SKIPPED else ""))
if FAILED:
    for name in FAILED:
        print(f"  FAILED: {name}")
print("=" * 60)
sys.exit(1 if FAILED else 0)
