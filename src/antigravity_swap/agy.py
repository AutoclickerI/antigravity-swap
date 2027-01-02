"""Everything that touches the agy binary or an agy directory."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from antigravity_swap import paths
from antigravity_swap.credentials import CredentialError, FileBackend
from antigravity_swap.store import Account, load_cred, owns

QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|Individual quota reached|\bcode 429\b", re.I)
RESET_RE = re.compile(r"Resets in\s+((?:\d+h)?\s*(?:\d+m)?\s*(?:\d+(?:\.\d+)?s)?)", re.I)
SIGNIN_RE = re.compile(r"Authentication required|Please visit the URL to log in|Please sign in", re.I)
VERIFY_RE = re.compile(r"Verify your account|account verification is required|not eligible for Antigravity", re.I)

SHARED_HISTORY = ("conversations", "brain", "annotations", "knowledge")


class AgyNotFound(Exception):
    pass


def find_agy(configured: str = "") -> list[str]:
    """The command that runs agy, as an argv prefix. ``ASWAP_AGY`` beats ``agy.path``."""
    cand = os.environ.get("ASWAP_AGY", "") or configured
    if cand:
        if Path(cand).suffix == ".py":
            import sys

            return [sys.executable, cand]
        return [cand]
    found = shutil.which("agy")
    if found:
        return [found]
    for p in (Path.home() / ".local" / "bin" / "agy",
              Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"):
        if p.is_file():
            return [str(p)]
    raise AgyNotFound("agy not found on PATH; set it with: aswap config set agy.path <path>")


def dir_args(gdir: Path | None) -> list[str]:
    return [f"--gemini_dir={gdir}"] if gdir is not None else []


@dataclass
class Check:
    ok: bool
    kind: str  # ok | signin | verify | error | timeout
    message: str = ""


def classify_failure(text: str) -> str:
    if VERIFY_RE.search(text):
        return "verify"
    if SIGNIN_RE.search(text):
        return "signin"
    if QUOTA_RE.search(text):
        return "quota"
    return "error"


def check_login(agy: list[str], gdir: Path | None, timeout: float = 60) -> Check:
    """Run ``agy models``: proves the login works and renews an expired access token.

    It lists models and spends no quota. agy writes the renewed token back itself.
    """
    return _ask(agy, gdir, ["models"], timeout)[0]


def read_usage(agy: list[str], gdir: Path | None, timeout: float = 60) -> tuple[Check, str]:
    """Run ``agy usage --json`` and return its output. Like ``agy models``, it spends no
    quota and renews an expired access token."""
    return _ask(agy, gdir, ["usage", "--json"], timeout)


def _ask(agy: list[str], gdir: Path | None, args: list[str], timeout: float) -> tuple[Check, str]:
    try:
        r = subprocess.run(agy + dir_args(gdir) + args, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return Check(False, "timeout", f"agy {args[0]} did not answer in {timeout:.0f}s"), ""
    except OSError as e:
        return Check(False, "error", str(e)), ""
    out = (r.stdout or "") + (r.stderr or "")
    kind = classify_failure(out)
    if (r.returncode == 0 and (r.stdout or "").strip() and kind not in ("signin", "verify", "quota")
            and not re.search(r"^\s*Error:", out, re.I | re.M)):
        return Check(True, "ok"), r.stdout
    msg = next((ln.strip() for ln in out.splitlines() if ln.strip() and "Fetching" not in ln), "")
    return Check(False, kind if kind != "quota" else "error", msg[:300]), ""


def parse_reset(text: str) -> float | None:
    """Seconds until reset from 'Resets in 4h42m2s'. The last match wins."""
    matches = [m.group(1) for m in RESET_RE.finditer(text) if m.group(1).strip()]
    if not matches:
        return None
    s = matches[-1].replace(" ", "")
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)([hms])", s):
        total += float(num) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total or None


# --- session directories ---------------------------------------------------------------


def _copy_overwrite(src: str, dst: str) -> str:
    """``shutil.copy2`` that tolerates an existing read-only destination file."""
    if os.path.lexists(dst):
        if os.path.islink(dst):
            os.unlink(dst)
        elif not os.path.isdir(dst):
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
            os.unlink(dst)
    return shutil.copy2(src, dst)


def prepare_session(acct: Account, default_gdir: Path | None = None) -> Path:
    """Make ``sessions/<slot>`` a ready agy directory for that account and return it.

    The directory holds only that account's login (with no login of its own, the session
    starts signed out). Conversations live in the default directory and are linked in, so
    any account can resume any of them."""
    default_gdir = default_gdir or paths.gemini_dir()
    sdir = paths.session_dir(acct.slot)
    scli = paths.cli_dir(sdir)
    scli.mkdir(parents=True, exist_ok=True)

    stored = load_cred(acct)
    fb = FileBackend(sdir)
    try:
        current = fb.read() if fb.exists() else None
    except CredentialError:
        current = None
    if stored is not None and (current is None or not owns(acct, current) or stored.newer_than(current)):
        fb.write(stored)
    elif stored is None and fb.exists() and not owns(acct, current):
        fb.clear()

    dcli = paths.cli_dir(default_gdir)
    if (dcli / "settings.json").is_file():
        shutil.copy2(dcli / "settings.json", scli / "settings.json")
    if (default_gdir / "config").is_dir():
        shutil.copytree(
            default_gdir / "config",
            sdir / "config",
            ignore=shutil.ignore_patterns(".git"),
            copy_function=_copy_overwrite,
            dirs_exist_ok=True,
        )
    _link(dcli / "skills", scli / "skills")
    _carry_onboarding(dcli, scli)
    for name in SHARED_HISTORY:
        _share(dcli / name, scli / name)
    return sdir


def _carry_onboarding(dcli: Path, scli: Path) -> None:
    """A session directory that only ever ran print mode has never finished agy's first-run
    screens, so its TUI would open on the theme picker instead of the conversation. The
    choices made there live server-side per account; the local file only records that the
    screens were done. Copy that record from the default directory when it says so."""
    src = dcli / "cache" / "onboarding.json"
    dst = scli / "cache" / "onboarding.json"
    try:
        done = json.loads(src.read_text(encoding="utf-8")).get("onboardingComplete") is True
    except (OSError, ValueError):
        return
    if not done:
        return
    try:
        if json.loads(dst.read_text(encoding="utf-8")).get("onboardingComplete") is True:
            return
    except (OSError, ValueError):
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _link(src: Path, dst: Path) -> None:
    if not src.exists() or dst.is_symlink() or dst.exists():
        return
    try:
        dst.symlink_to(src, target_is_directory=src.is_dir())
    except OSError:
        pass


def _share(src: Path, dst: Path) -> None:
    """Make ``dst`` a link to ``src``, merging what ``dst`` held into ``src`` first.

    Files are hard-linked into ``src`` before the swap, so every path a running agy holds
    keeps naming the same file (SQLite refuses to write a database whose path moved). A
    second pass after the swap picks up anything written in between."""
    src.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        if dst.resolve() == src.resolve():
            return
        dst.unlink()
    aside = None
    if dst.is_dir():
        _merge_into(dst, src)
        aside = dst.with_name(f".{dst.name}.merging-{os.getpid()}-{time.time_ns()}")
        try:
            dst.rename(aside)
        except OSError:  # another aswap process is sharing this directory right now
            return
    try:
        dst.symlink_to(src, target_is_directory=True)
    except FileExistsError:
        pass
    if aside is not None:
        _merge_into(aside, src)
        shutil.rmtree(aside, ignore_errors=True)


SQLITE_SET = re.compile(r"^(?P<base>.+\.db)(?:-wal|-shm|-journal)?$")
SQLITE_SIDES = ("", "-wal", "-shm", "-journal")


def _merge_into(a: Path, b: Path) -> None:
    """Link what ``a`` holds into ``b``. Where both hold an entry, the newer one is kept.

    A conversation is a SQLite file with ``-wal``/``-shm`` beside it; the set goes as one,
    since a database paired with another copy's write-ahead log is corrupt."""
    groups: dict[str, list[Path]] = {}
    for item in a.iterdir():
        m = None if item.is_dir() else SQLITE_SET.match(item.name)
        groups.setdefault(m["base"] if m else item.name, []).append(item)
    for key, items in groups.items():
        there = b / key
        if items[0].is_dir() and not items[0].is_symlink():
            if there.is_dir() and not there.is_symlink():
                _merge_into(items[0], there)
                continue
            if _exists(there):
                if _newest(items) <= _newest([there]):
                    continue
                _remove(there)
            _clone(items[0], there)
            continue
        sides = SQLITE_SIDES if SQLITE_SET.match(key) else ("",)
        theirs = [p for p in (b / (key + s) for s in sides) if _exists(p)]
        if theirs and _newest(items) <= _newest(theirs):
            continue  # theirs is newer, or the very same files (already linked)
        for p in theirs:
            _remove(p)
        for i in items:
            _clone(i, b / i.name)


def _clone(src: Path, dst: Path) -> None:
    """Hard-link ``src`` (a file, or a directory tree) at ``dst``; copy across filesystems."""
    if src.is_dir() and not src.is_symlink():
        dst.mkdir(parents=True, exist_ok=True)
        for child in src.iterdir():
            _clone(child, dst / child.name)
        return
    try:
        os.link(src, dst, follow_symlinks=False)
    except FileExistsError:
        _remove(dst)
        os.link(src, dst, follow_symlinks=False)
    except OSError:
        shutil.copy2(src, dst, follow_symlinks=False)


def _exists(p: Path) -> bool:
    return p.exists() or p.is_symlink()


def _newest(entries: list[Path]) -> float:
    t = 0.0
    for p in entries:
        try:
            t = max(t, p.lstat().st_mtime)
            if p.is_dir() and not p.is_symlink():
                t = max([t] + [q.lstat().st_mtime for q in p.rglob("*")])
        except OSError:
            pass
    return t


def _remove(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        try:
            p.unlink()
        except OSError:
            pass


def has_conversation(gdir: Path, conv_id: str) -> bool:
    """True if ``--conversation conv_id`` can resume in ``gdir``. Every directory shares one
    conversation store, so a conversation never has to be carried between accounts."""
    return (paths.cli_dir(gdir) / "conversations" / f"{conv_id}.db").is_file()


def last_conversation(cwd: Path, gdirs: list[Path]) -> str | None:
    """The conversation ``agy -c`` should continue in ``cwd``, looked up in every directory.

    agy records the last conversation per working directory in each directory's own
    ``cache/last_conversations.json``; of those, the one written to most recently wins."""
    keys = list(dict.fromkeys([str(cwd), str(cwd.resolve())]))
    best, best_t = None, -1.0
    for g in gdirs:
        try:
            seen = json.loads((paths.cli_dir(g) / "cache" / "last_conversations.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(seen, dict):
            continue
        for k in keys:
            cid = seen.get(k)
            if not isinstance(cid, str):
                continue
            # the store is shared once a directory has been prepared; until then look everywhere
            files = [paths.cli_dir(h) / "conversations" / f"{cid}.db{s}" for h in gdirs for s in SQLITE_SIDES]
            files = [f for f in files if f.is_file()]
            if not any(f.name == f"{cid}.db" for f in files):
                continue
            t = _newest(files)
            if t > best_t:
                best, best_t = cid, t
    return best
