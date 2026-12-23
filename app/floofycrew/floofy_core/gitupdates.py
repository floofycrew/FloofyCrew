"""Update discovery for mods installed straight from a git reference.

A mod installed with ``floofy install ssh://…[@<tag>]`` or ``https://….git[@<tag>]``
(:mod:`floofy_core.gitsource`) is in no registry, so before this module nothing
ever offered it an update. This module finds newer versions with ``git ls-remote``
alone — no clone, the user's own git credentials (ssh agent, ``GIT_SSH_COMMAND``,
an ssh certificate your forge issues, a credential helper), the terminal prompt disabled —
and hands the result to the same surfaces a registry update uses: the App's
update badge and buttons and the dashboard reminder read it through ``GET
/registry`` (:func:`registry_rows`), ``floofy update`` applies it through the
normal installer (a fresh shallow clone at the new tag, ``floofy validate``,
the ``files[]`` check, the disclosure, the swap that keeps the old tree until
the new one is in place).

Only a git-installed mod whose id is **not** in the registry cache is checked
here; one whose id the registry lists keeps the registry update path it had
before this module existed.

What is tracked, from the install record ``mods/<id>/.floofy/source.json``:

* **a tag** (``…@1.2.0``, ``…@v1.2.0``, ``…@<mod-id>-1.2.0``): the newest tag
  with the same prefix whose remainder is a SemVer version above the installed
  one. A stable install is offered stable tags only; an install that is itself
  a pre-release is also offered newer pre-releases (the stable/pre-release
  channel rule of the registry: nobody is moved onto a pre-release unasked).
* **a branch** (``--ref main``) or **the default branch** (a bare reference):
  the branch head's commit, offered when it differs from the installed commit.
* **a commit** (``--ref <sha>``): pinned on purpose, never offered anything.

Installs made by an older FloofyCrew are handled where they are (back-compat):
a record with the ``git`` block (what every git install writes) needs nothing; a
record whose ``git`` block is missing is rebuilt from its ``ref`` text, then
from the newest ``install`` row of ``audit.jsonl`` for that mod, then from a git
URL in the manifest's ``links`` (the tag is then matched to the installed
version on the first check). A recovered record is written back into
``source.json`` once (``recoveredFrom`` says from where). A mod with no record
and no registry entry is shown as *source unknown — reinstall once to enable
updates*; nothing fails.

Checks are cached in ``<data home>/cache/git-updates.json``. The unattended
re-apply trigger (:mod:`floofy_core.freshness`) checks each repository at most
every :data:`CHECK_TTL` seconds while ``updates.check`` is on; a failed check
(remote unreachable, expired credentials) is recorded with its reason and
retried after :data:`RETRY_BASE` seconds, doubling up to :data:`CHECK_TTL`, and
never raises, logs a warning or blocks the gateway. ``floofy update --check``
checks on demand. Standard library only.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .audit import read_audit
from .datahome import DataHome
from .gitsource import GitRef, GitRefError, _git_args, git_env, local_git_allowed
from .modstore import InstalledMod, read_source
from .semver import InvalidVersion, Version

__all__ = [
    "CACHE_NAME",
    "LsRemoteError",
    "CHECK_TTL",
    "LS_REMOTE_TIMEOUT",
    "RETRY_BASE",
    "Candidate",
    "CheckResult",
    "GitTrack",
    "acquire_background_lock",
    "any_due",
    "check",
    "classify_failure",
    "due",
    "find_tag",
    "load_cache",
    "ls_remote",
    "newest_candidate",
    "registry_rows",
    "release_background_lock",
    "track_for",
]

CACHE_NAME = "git-updates.json"
#: Seconds between unattended checks of one repository that answered.
CHECK_TTL = 6 * 60 * 60
#: Seconds before the first retry of a repository whose check failed; doubles per failure, capped at :data:`CHECK_TTL`.
RETRY_BASE = 60 * 60
#: Seconds one ``git ls-remote`` may take.
LS_REMOTE_TIMEOUT = 30
#: Repositories checked at the same time.
PARALLEL = 4
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
#: A tag: an optional prefix, then a SemVer version (``1.2.0``, ``v1.2.0``, ``my-mod-1.2.0-rc.1``).
_TAG = re.compile(r"^(?P<prefix>.*?)(?P<version>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$")
#: Manifest ``links`` keys that may name the repository a mod was installed from.
_LINK_KEYS = ("source", "repository", "repo", "git")

Runner = Callable[[list[str], int], subprocess.CompletedProcess]


# --- what an installed mod tracks --------------------------------------------------------------------------


@dataclass
class GitTrack:
    """Where an installed git mod's updates come from."""

    mod_id: str
    url: str
    subdirectory: str = ""
    #: ``tag`` | ``branch`` | ``default`` | ``commit``
    mode: str = "tag"
    tag: str | None = None
    branch: str | None = None
    commit: str | None = None
    installed: str = "0.0.0"
    #: The tag prefix (``""``, ``"v"``, ``"<id>-"``); ``None`` while it must be matched to the installed version.
    prefix: str | None = None
    #: ``record`` when source.json had the git block, else what it was rebuilt from (``ref`` / ``audit`` / ``manifest``).
    recovered_from: str = "record"

    def to_dict(self) -> dict[str, Any]:
        return {"url": self.url, "subdirectory": self.subdirectory or None, "mode": self.mode, "tag": self.tag, "branch": self.branch, "commit": self.commit, "installed": self.installed, "prefix": self.prefix, "recoveredFrom": self.recovered_from}

    def reference(self, candidate: "Candidate | None" = None) -> GitRef:
        """The reference the installer clones for ``candidate`` (the tracked point itself when ``None``)."""
        allow = local_git_allowed()
        if self.mode == "tag":
            tag = candidate.tag if candidate is not None and candidate.tag else self.tag
            base = GitRef.parse(f"{self.url}@{tag}", allow_local=allow)
            return GitRef(url=base.url, tag=base.tag, ref=None, subdirectory=self.subdirectory)
        if self.mode == "branch":
            base = GitRef.parse(self.url, ref=self.branch, allow_local=allow)
            return GitRef(url=base.url, tag=None, ref=base.ref, subdirectory=self.subdirectory)
        if self.mode == "commit":
            return GitRef.at_commit(self.url, str(self.commit), self.subdirectory, allow_local=allow)
        return GitRef.default_branch(self.url, self.subdirectory, allow_local=allow)


def _track_from_git_block(mod: InstalledMod, block: dict[str, Any], *, commit: str | None, recovered_from: str) -> GitTrack | None:
    url = str(block.get("url") or "").strip()
    if not url:
        return None
    subdirectory = str(block.get("subdirectory") or "")
    tag = block.get("tag") or None
    ref = block.get("ref") or None
    commit = str(block.get("commit") or commit or "").lower() or None
    if tag:
        match = _TAG.match(str(tag))
        return GitTrack(mod.id, url, subdirectory, "tag", tag=str(tag), commit=commit, installed=mod.version, prefix=match.group("prefix") if match else None, recovered_from=recovered_from)
    if ref and _HEX40.match(str(ref).lower()):
        return GitTrack(mod.id, url, subdirectory, "commit", commit=str(ref).lower(), installed=mod.version, recovered_from=recovered_from)
    if ref:
        return GitTrack(mod.id, url, subdirectory, "branch", branch=str(ref), commit=commit, installed=mod.version, recovered_from=recovered_from)
    return GitTrack(mod.id, url, subdirectory, "default", commit=commit, installed=mod.version, recovered_from=recovered_from)


def _from_ref_text(mod: InstalledMod, text: str, *, commit: str | None) -> GitTrack | None:
    try:
        parsed = GitRef.parse(text, allow_local=local_git_allowed())
    except GitRefError:
        return None
    return _track_from_git_block(mod, parsed.to_dict(), commit=commit, recovered_from="ref")


def _from_audit(mod: InstalledMod, home: DataHome) -> GitTrack | None:
    """The newest successful ``install`` row of this mod that came from a git reference."""
    for row in reversed(read_audit(home.audit, ops=("install",))):
        if row.get("mod") != mod.id or row.get("result") not in ("ok", "partial"):
            continue
        source = row.get("source") if isinstance(row.get("source"), dict) else {}
        if source.get("kind") != "git":
            return None  # the newest install of this mod came from somewhere else: that is where it lives now
        block = source.get("git") if isinstance(source.get("git"), dict) else None
        commit = str(source.get("commit") or row.get("commit") or "") or None
        if block:
            track = _track_from_git_block(mod, block, commit=commit, recovered_from="audit")
        else:
            track = _from_ref_text(mod, str(source.get("ref") or ""), commit=commit)
        if track is not None:
            track.recovered_from = "audit"
            if track.mode == "tag" and str(row.get("version") or "") and str(row.get("version")) != mod.version:
                return None  # that row installed another version than the one on disk: do not guess
        return track
    return None


def _from_manifest(mod: InstalledMod) -> GitTrack | None:
    links = mod.manifest.get("links") if isinstance(mod.manifest.get("links"), dict) else {}
    for key in _LINK_KEYS:
        text = links.get(key)
        if not isinstance(text, str) or not GitRef.looks_like(text):
            continue
        try:
            parsed = GitRef.parse(text, allow_local=local_git_allowed())
        except GitRefError:
            continue
        # the tag is not known: matched to the installed version on the first check (prefix None)
        return GitTrack(mod.id, parsed.url, parsed.subdirectory, "tag", tag=None, installed=mod.version, prefix=None, recovered_from="manifest")
    return None


def track_for(mod: InstalledMod, home: DataHome, *, record: dict[str, Any] | None = None, in_registry: bool = False) -> tuple[GitTrack | None, str]:
    """``(track, status)`` for an installed mod.

    ``status`` is ``git`` (a track, from the record or recovered), ``unknown``
    (no record and no registry entry — reinstall once to enable updates), or
    ``other`` (installed from the registry, a path, an archive or a URL, a dev
    link, or any mod whose id the registry cache lists: not this module's
    business). A git-installed mod whose id is also in the registry keeps the
    registry update path it had before git updates existed.
    """
    if mod.is_link or in_registry:
        return None, "other"
    source = read_source(mod.dir) if record is None else record
    kind = source.get("source")
    if kind == "git":
        commit = str(source.get("commit") or "") or None
        block = source.get("git") if isinstance(source.get("git"), dict) else None
        track = _track_from_git_block(mod, block, commit=commit, recovered_from="record") if block else None
        if track is None:
            track = _from_ref_text(mod, str(source.get("ref") or ""), commit=commit) or _from_audit(mod, home) or _from_manifest(mod)
        return (track, "git") if track is not None else (None, "unknown")
    if kind:
        return None, "other"
    # no record at all (an install that lost .floofy/, or one older than the record)
    track = _from_audit(mod, home)
    if track is not None:
        return track, "git"
    if in_registry:
        return None, "other"
    track = _from_manifest(mod)
    return (track, "git") if track is not None else (None, "unknown")


def migrate_record(mod: InstalledMod, track: GitTrack) -> bool:
    """Write a recovered track back into ``source.json`` once; True when the file changed."""
    if track.recovered_from == "record" or (track.mode == "tag" and not track.tag):
        return False  # nothing to write, or the tag is not known yet (matched to the version on the first check)
    source = read_source(mod.dir)
    if source.get("source") == "git" and isinstance(source.get("git"), dict) and source["git"].get("url") and source.get("recoveredFrom"):
        return False
    block = {"url": track.url, "tag": track.tag, "ref": track.branch if track.mode == "branch" else (track.commit if track.mode == "commit" else None), "subdirectory": track.subdirectory or None, "commit": track.commit}
    text = track.url + (f"@{track.tag}" if track.tag else "") + (f"#{track.subdirectory}" if track.subdirectory else "")
    record = {
        "source": "git",
        "ref": source.get("ref") or text,
        "sha256": source.get("sha256"),
        "installedAt": source.get("installedAt"),
        "version": source.get("version") or mod.version,
        "registryKey": None,
        "tier": source.get("tier") or "unlisted",
        **({"commit": track.commit} if track.commit else {}),
        "git": block,
        "recoveredFrom": track.recovered_from,
        "recoveredAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    runtime = mod.dir / ".floofy"
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        tmp = runtime / "source.json.tmp"
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        tmp.replace(runtime / "source.json")
    except OSError:
        return False
    return True


# --- asking the remote --------------------------------------------------------------------------------------


def _default_runner(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    env = git_env()
    # never wait on a hidden ssh prompt (host key, passphrase): an unattended check fails instead
    env.setdefault("SSH_ASKPASS_REQUIRE", "never")
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)


class LsRemoteError(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def classify_failure(stderr: str) -> str:
    """A short reason code for a failed ``ls-remote``: ``auth`` / ``unreachable`` / ``missing`` / ``error``."""
    text = (stderr or "").lower()
    if any(s in text for s in ("permission denied", "publickey", "authentication failed", "could not read username", "access denied", "certificate", "terminal prompts disabled", "host key verification failed", "403")):
        return "auth"
    if any(s in text for s in ("could not resolve", "timed out", "connection refused", "network is unreachable", "no route to host", "connection reset", "temporary failure")):
        return "unreachable"
    if any(s in text for s in ("not found", "does not appear to be a git repository", "repository not found", "no such")):
        return "missing"
    return "error"


_REASON_TEXT = {
    "auth": "authentication failed (expired or missing git credentials, e.g. an ssh key or certificate)",
    "unreachable": "the remote could not be reached",
    "missing": "the repository was not found",
    "error": "git ls-remote failed",
    "timeout": "git ls-remote timed out",
    "nogit": "git is not installed",
}


def ls_remote(url: str, *, timeout: int = LS_REMOTE_TIMEOUT, runner: Runner | None = None) -> dict[str, str]:
    """``{refname: commit}`` of ``url`` (``HEAD`` included; an annotated tag maps to the commit it points at)."""
    allow = local_git_allowed()
    argv = [*_git_args(allow_local=allow), "ls-remote", "--symref", url]
    try:
        done = (runner or _default_runner)(argv, timeout)
    except subprocess.TimeoutExpired as exc:
        raise LsRemoteError("timeout", f"no answer within {timeout}s") from exc
    except FileNotFoundError as exc:
        raise LsRemoteError("nogit", "git is not on PATH") from exc
    if done.returncode != 0:
        lines = [line.strip() for line in (done.stderr or "").splitlines() if line.strip()]
        detail = " | ".join(lines[-3:])[-300:] or f"exit {done.returncode}"
        raise LsRemoteError(classify_failure(done.stderr or ""), detail)
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in (done.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        left, name = parts[0].strip(), parts[1].strip()
        if left.startswith("ref: "):
            refs[f"symref:{name}"] = left[5:].strip()
            continue
        sha = left.lower()
        if not _HEX40.match(sha):
            continue
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            refs[name] = sha
    refs.update(peeled)
    return refs


@dataclass
class Candidate:
    """What a check found: a newer tag, or a branch head the install is not at."""

    version: str
    tag: str | None
    commit: str | None
    branch: str | None = None

    @property
    def label(self) -> str:
        """What the badge shows: the version for a tag, ``<branch>@<12 hex>`` for a branch head."""
        if self.tag is not None:
            return self.version
        return f"{self.branch or 'HEAD'}@{(self.commit or '')[:12]}"

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version, "tag": self.tag, "commit": self.commit, "branch": self.branch, "label": self.label}

    @classmethod
    def from_dict(cls, raw: Any) -> "Candidate | None":
        if not isinstance(raw, dict) or not raw.get("version"):
            return None
        return cls(str(raw["version"]), raw.get("tag"), raw.get("commit"), raw.get("branch"))


def _tags(refs: dict[str, str]) -> dict[str, str]:
    return {name[len("refs/tags/"):]: sha for name, sha in refs.items() if name.startswith("refs/tags/")}


def _parse(text: str) -> Version | None:
    try:
        return Version.parse(text)
    except (InvalidVersion, ValueError, TypeError):
        return None


def infer_prefix(track: GitTrack, refs: dict[str, str]) -> str | None:
    """The tag prefix: the recorded one, else the one whose tag names the installed version (``1.2.0`` / ``v1.2.0`` / ``<id>-1.2.0``)."""
    if track.prefix is not None:
        return track.prefix
    tags = _tags(refs)
    for prefix in ("", "v", f"{track.mod_id}-", f"{track.mod_id}@", f"{track.mod_id}/v", f"{track.mod_id}/"):
        if f"{prefix}{track.installed}" in tags:
            return prefix
    return None


def find_tag(track: GitTrack, refs: dict[str, str], version: str) -> Candidate | None:
    """The tag for an exact ``version`` (what ``floofy update --to`` installs); ``None`` when the remote has none."""
    prefix = infer_prefix(track, refs)
    tags = _tags(refs)
    for candidate_prefix in ([prefix] if prefix is not None else ["", "v"]):
        name = f"{candidate_prefix}{version}"
        if name in tags:
            return Candidate(version, name, tags[name])
    return None


def newest_candidate(track: GitTrack, refs: dict[str, str]) -> tuple[Candidate | None, str]:
    """``(candidate, why)``: what ``track`` should move to, or ``None`` and why not."""
    if track.mode == "commit":
        return None, f"pinned to commit {str(track.commit)[:12]} on purpose (installed with --ref <commit>)"
    if track.mode in ("branch", "default"):
        if track.mode == "branch":
            name = f"refs/heads/{track.branch}"
            branch = track.branch
        else:
            target = refs.get("symref:HEAD") or ""
            name = target if target.startswith("refs/heads/") else "HEAD"
            branch = target[len("refs/heads/"):] if target.startswith("refs/heads/") else "HEAD"
        head = refs.get(name) or (refs.get("HEAD") if track.mode == "default" else None)
        if not head:
            return None, f"the remote has no branch {branch!r}"
        if track.commit and head == track.commit.lower():
            return None, f"up to date with {branch} ({head[:12]})"
        return Candidate(f"{branch}@{head[:12]}", None, head, branch), ""
    prefix = infer_prefix(track, refs)
    if prefix is None:
        if track.tag is not None:
            return None, f"the installed tag {track.tag!r} is not a version number; updates are not tracked"
        return None, f"no tag of the remote names the installed version {track.installed}; reinstall once from a tag to enable updates"
    installed = _parse(track.installed)
    if track.tag:
        match = _TAG.match(track.tag)
        tagged = _parse(match.group("version")) if match else None
        if tagged is not None and (installed is None or tagged > installed):
            installed = tagged
    if installed is None:
        return None, f"the installed version {track.installed!r} is not SemVer"
    best: tuple[Version, str, str] | None = None
    for name, sha in _tags(refs).items():
        if not name.startswith(prefix):
            continue
        version = _parse(name[len(prefix):])
        if version is None or version <= installed:
            continue
        if version.is_prerelease and not installed.is_prerelease:
            continue  # a stable install is never moved onto a pre-release unasked
        if best is None or version > best[0]:
            best = (version, name, sha)
    if best is None:
        return None, f"no newer tag than {installed}"
    return Candidate(str(best[0]), best[1], best[2]), ""


# --- the cache ---------------------------------------------------------------------------------------------


def cache_path(home: DataHome) -> Path:
    return home.cache / CACHE_NAME


def load_cache(home: DataHome) -> dict[str, Any]:
    try:
        document = json.loads(cache_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": 1, "mods": {}}
    if not isinstance(document, dict) or not isinstance(document.get("mods"), dict):
        return {"schema": 1, "mods": {}}
    return document


def _save_cache(home: DataHome, document: dict[str, Any]) -> None:
    path = cache_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # a cache that cannot be written is checked again next time


def _iso(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def _epoch(text: Any) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def _same_install(entry: dict[str, Any], track: GitTrack) -> bool:
    """Whether a cache entry describes this very install (same repository, version and commit)."""
    cached = entry.get("track") or {}
    return cached.get("url") == track.url and entry.get("installed") == track.installed and cached.get("commit") == track.commit


def due(entry: dict[str, Any] | None, track: GitTrack, *, now: float) -> bool:
    """Whether the unattended check should ask the remote again for this mod."""
    if not entry:
        return True
    if not _same_install(entry, track):
        return True  # the mod was reinstalled or moved since: the cached answer is about another install
    checked = _epoch(entry.get("checkedAt"))
    if checked is None:
        return True
    if entry.get("status") == "failed":
        failures = max(1, int(entry.get("failures") or 1))
        wait = min(CHECK_TTL, RETRY_BASE * (2 ** (failures - 1)))
    else:
        wait = CHECK_TTL
    return now - checked >= wait


@dataclass
class CheckResult:
    mod_id: str
    status: str  # ok | failed | unknown
    track: GitTrack | None = None
    candidate: Candidate | None = None
    why: str = ""
    reason: str | None = None
    error: str | None = None
    checked: bool = False  # the remote was asked in this run (False: the cached answer was kept)
    migrated: bool = False
    entry: dict[str, Any] = field(default_factory=dict)

    @property
    def update(self) -> bool:
        return self.candidate is not None


def _entry_for(result: CheckResult, previous: dict[str, Any] | None, *, now: float) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "status": result.status,
        "installed": result.track.installed if result.track else None,
        "track": result.track.to_dict() if result.track else None,
        "candidate": result.candidate.to_dict() if result.candidate else None,
        "why": result.why,
        "checkedAt": _iso(now),
    }
    if result.status == "failed":
        entry["reason"] = result.reason
        entry["error"] = result.error
        entry["failures"] = int((previous or {}).get("failures") or 0) + 1 if (previous or {}).get("status") == "failed" else 1
        # keep what the last good check found: a flaky network must not hide a known update
        if previous and previous.get("status") == "ok" and (previous.get("track") or {}).get("commit") == entry["track"].get("commit"):
            entry["candidate"] = previous.get("candidate")
            entry["lastOkAt"] = previous.get("checkedAt")
        elif previous and previous.get("lastOkAt"):
            entry["candidate"] = previous.get("candidate")
            entry["lastOkAt"] = previous.get("lastOkAt")
    return entry


def check(
    home: DataHome,
    mods: Iterable[InstalledMod],
    *,
    force: bool = False,
    now: float | None = None,
    runner: Runner | None = None,
    in_registry: Callable[[str], bool] | None = None,
    migrate: bool = True,
    timeout: int = LS_REMOTE_TIMEOUT,
    ask_remote: bool = True,
) -> list[CheckResult]:
    """Check every git-sourced mod in ``mods``; ``force`` asks each remote now, else only those :func:`due`.

    One ``git ls-remote`` per repository (mods of one monorepo share it), at most
    :data:`PARALLEL` at a time, each bounded by ``timeout``. Never raises for a
    remote: a failure becomes a ``failed`` result with a reason. Writes the cache.
    """
    moment = time.time() if now is None else now
    document = load_cache(home)
    cached: dict[str, Any] = document.setdefault("mods", {})
    results: list[CheckResult] = []
    wanted: dict[str, list[CheckResult]] = {}
    _mod_by_id: dict[str, InstalledMod] = {}
    for mod in mods:
        _mod_by_id[mod.id] = mod
        track, status = track_for(mod, home, in_registry=bool(in_registry(mod.id)) if in_registry else False)
        if status == "other":
            cached.pop(mod.id, None)
            continue
        if status == "unknown":
            result = CheckResult(mod.id, "unknown", why="source unknown — reinstall once to enable updates")
            results.append(result)
            continue
        assert track is not None
        result = CheckResult(mod.id, "ok", track=track)
        if migrate:
            result.migrated = migrate_record(mod, track)
        results.append(result)
        previous = cached.get(mod.id)
        if track.mode == "commit":
            result.why = newest_candidate(track, {})[1]
            result.checked = True
            continue
        if ask_remote and (force or due(previous, track, now=moment)):
            wanted.setdefault(track.url, []).append(result)
        elif not previous or not isinstance(previous, dict) or not _same_install(previous, track):
            result.why = "not checked yet" + (" (offline)" if not ask_remote else "")
        else:
            result.status = str(previous.get("status") or "ok")
            result.candidate = Candidate.from_dict(previous.get("candidate"))
            result.why = str(previous.get("why") or "")
            result.reason = previous.get("reason")
            result.error = previous.get("error")
            result.entry = dict(previous)

    def ask(url: str) -> tuple[str, dict[str, str] | LsRemoteError]:
        try:
            return url, ls_remote(url, timeout=timeout, runner=runner)
        except LsRemoteError as exc:
            return url, exc

    if wanted:
        with ThreadPoolExecutor(max_workers=min(PARALLEL, len(wanted))) as pool:
            answers = dict(pool.map(ask, list(wanted)))
        for url, group in wanted.items():
            answer = answers[url]
            for result in group:
                result.checked = True
                assert result.track is not None
                if isinstance(answer, LsRemoteError):
                    result.status = "failed"
                    result.reason = answer.reason
                    result.error = answer.detail
                    result.why = f"update check failed: {_REASON_TEXT.get(answer.reason, answer.reason)} — retried later"
                else:
                    result.candidate, result.why = newest_candidate(result.track, answer)
                    if result.track.mode == "tag" and result.track.tag is None:
                        prefix = infer_prefix(result.track, answer)
                        if prefix is not None:
                            # a track recovered from the manifest: the tag naming the installed version is now known
                            result.track.prefix = prefix
                            result.track.tag = f"{prefix}{result.track.installed}"
                            result.track.commit = _tags(answer).get(result.track.tag)
                            if migrate:
                                result.migrated = migrate_record(_mod_by_id[result.mod_id], result.track)
    for result in results:
        if result.status == "unknown":
            cached[result.mod_id] = {"status": "unknown", "why": result.why, "checkedAt": _iso(moment)}
        elif result.checked:
            result.entry = _entry_for(result, cached.get(result.mod_id), now=moment)
            if result.status == "failed" and result.entry.get("candidate"):
                result.candidate = Candidate.from_dict(result.entry["candidate"])
            cached[result.mod_id] = result.entry
    document["schema"] = 1
    document["updatedAt"] = _iso(moment)
    _save_cache(home, document)
    return results


# --- the trigger's background check --------------------------------------------------------------------------

#: A background check older than this is presumed dead and its lock ignored.
LOCK_STALE = 15 * 60


def _lock_path(home: DataHome) -> Path:
    return home.cache / "git-updates.lock"


def any_due(home: DataHome, mods: Iterable[InstalledMod], *, now: float | None = None, in_registry: Callable[[str], bool] | None = None) -> bool:
    """Whether any git-sourced mod is due for an unattended check (reads records and the cache, never the network)."""
    moment = time.time() if now is None else now
    cached = load_cache(home).get("mods") or {}
    for mod in mods:
        track, status = track_for(mod, home, in_registry=bool(in_registry(mod.id)) if in_registry else False)
        if status == "unknown" and mod.id not in cached:
            return True
        if track is not None and track.mode != "commit" and due(cached.get(mod.id), track, now=moment):
            return True
    return False


def acquire_background_lock(home: DataHome, *, now: float | None = None) -> bool:
    """Take the one-at-a-time lock for a background check; False when a live one holds it."""
    moment = time.time() if now is None else now
    path = _lock_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and moment - path.stat().st_mtime < LOCK_STALE:
            return False
        path.unlink(missing_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    with os.fdopen(fd, "w") as handle:
        handle.write(f"{os.getpid()} {_iso(moment)}\n")
    return True


def release_background_lock(home: DataHome) -> None:
    try:
        _lock_path(home).unlink(missing_ok=True)
    except OSError:
        pass


# --- what the surfaces read ----------------------------------------------------------------------------------


def _track_from_dict(mod: InstalledMod, raw: Any) -> GitTrack | None:
    if not isinstance(raw, dict) or not raw.get("url"):
        return None
    return GitTrack(mod.id, str(raw["url"]), str(raw.get("subdirectory") or ""), str(raw.get("mode") or "tag"), tag=raw.get("tag"), branch=raw.get("branch"), commit=raw.get("commit"), installed=mod.version, prefix=raw.get("prefix"), recovered_from=str(raw.get("recoveredFrom") or "cache"))


def _web_link(url: str) -> str | None:
    """A browsable link for an https remote (``…/repo.git`` → ``…/repo``); ``None`` for ssh (no web form is known)."""
    if not url.startswith("https://"):
        return None
    return url[:-4] if url.endswith(".git") else url


def registry_rows(home: DataHome, mods: Iterable[InstalledMod], *, in_registry: Callable[[str], bool] | None = None) -> dict[str, dict[str, Any]]:
    """The ``GET /registry`` ``updates`` rows of git-sourced mods, from the cache only (no network: the Loader never asks a remote).

    The row has the registry row's shape (``installed``, ``candidate``,
    ``update``, ``why``, ``changelog``, ``repo``, ``key``, ``inRegistry``) plus
    ``source: "git"`` and ``gitCheck`` (``status`` ``ok|failed|unknown|pending``,
    ``checkedAt``, ``reason``, ``error``), so the App's badge, buttons and the
    dashboard reminder work unchanged.
    """
    document = load_cache(home)
    cached = document.get("mods") or {}
    rows: dict[str, dict[str, Any]] = {}
    for mod in mods:
        if mod.is_link or (in_registry is not None and in_registry(mod.id)):
            continue  # a registry-listed id: the registry rows cover it, as they always did
        record = read_source(mod.dir)
        entry = cached.get(mod.id) if isinstance(cached.get(mod.id), dict) else None
        kind = record.get("source")
        block = record.get("git") if isinstance(record.get("git"), dict) else None
        if kind and kind != "git":
            continue  # registry, path, archive, URL: the registry rows cover it (or nothing does)
        if kind == "git" and block and block.get("url"):
            track, status = track_for(mod, home, record=record)
        elif entry is not None:
            # a record the trigger's check had to recover (or could not): its verdict is in the cache —
            # GET /registry never scans audit.jsonl itself
            status = "unknown" if entry.get("status") == "unknown" else "git"
            track = _track_from_dict(mod, entry.get("track")) if status == "git" else None
            if status == "git" and track is None:
                continue
        else:
            continue  # never checked and nothing on record: the first check decides
        if status == "unknown":
            rows[mod.id] = {"installed": mod.version, "candidate": None, "update": False, "verdict": None, "inRegistry": False, "why": "source unknown — reinstall once to enable updates", "source": "unknown", "sourceUnknown": True, "key": mod.id, "changelog": None, "repo": None, "gitCheck": {"status": "unknown"}}
            continue
        assert track is not None
        fresh = entry is not None and _same_install(entry, track)
        candidate = Candidate.from_dict(entry.get("candidate")) if fresh and entry else None
        check_state = {"status": (entry.get("status") if fresh and entry else "pending"), "checkedAt": entry.get("checkedAt") if fresh and entry else None, "reason": entry.get("reason") if fresh and entry else None, "error": entry.get("error") if fresh and entry else None, "lastOkAt": entry.get("lastOkAt") if fresh and entry else None}
        why = str(entry.get("why") or "") if fresh and entry else "not checked yet (the hourly trigger or `floofy update --check` asks the remote)"
        link = _web_link(track.url)
        rows[mod.id] = {
            "installed": mod.version,
            "candidate": candidate.label if candidate else None,
            "update": candidate is not None,
            "verdict": None,
            "inRegistry": False,
            "why": why,
            "installedVerdict": None,
            "tier": "unlisted",
            "candidateTier": "unlisted" if candidate else None,
            "changelog": (f"{link}/releases/tag/{candidate.tag}" if link and candidate and candidate.tag and "github.com" in link else link),
            "repo": link or track.url,
            "key": mod.id,
            "source": "git",
            "git": {**track.to_dict(), "candidate": candidate.to_dict() if candidate else None},
            "gitCheck": check_state,
        }
    return rows
