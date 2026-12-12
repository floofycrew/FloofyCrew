"""Updates for mods installed from a git reference (:mod:`floofy_core.gitupdates`).

Discovery with ``git ls-remote`` only (newer SemVer tags with the installed
tag's prefix, stable vs pre-release, branch heads, commit pins), the cache and
its retry rule, the update through the normal installer (fresh clone, commit
held to the check, the unlisted-source consent carried from the install), the
``--to`` rollback, back-compat for records written by an older FloofyCrew
(``ref`` text only, no record at all, the manifest's ``links``), the failure
path (an unreachable remote is a ``failed`` check, never an error), the
unattended trigger step (in place on the timer, detached on the PATH wrapper)
and the rows ``GET /registry`` serves. A local bare repository stands in for
the forge over ``file://`` under ``FLOOFY_ALLOW_LOCAL_GIT=1``.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from floofy_core import freshness, gitupdates
from floofy_core.audit import read_audit
from floofy_core.cli.console import Console
from floofy_core.cli.main import execute, run
from floofy_core.consent import write_consent
from floofy_core.datahome import DataHome
from floofy_core.gitupdates import Candidate, GitTrack, newest_candidate
from floofy_core.modstore import installed_mods, read_source

from floofy_testing import EXAMPLES_DIR, fake_payload

MOD = "example-theme"
_ENV = {"GIT_AUTHOR_NAME": "tests", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "tests", "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin:/usr/local/bin"}


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, env={**_ENV, "HOME": str(cwd)})
    return done.stdout.strip()


class Forge:
    """A work tree + bare repository holding the example theme; ``release(version)`` commits, tags and pushes."""

    def __init__(self, root: Path, *, prefix: str = ""):
        self.root = root
        self.work = root / "work"
        self.bare = root / "forge.git"
        self.prefix = prefix
        shutil.copytree(EXAMPLES_DIR / "theme", self.work)
        _git("init", "-q", "-b", "main", cwd=self.work)
        self.commit("1.0.0", tag=True)
        _git("clone", "-q", "--bare", str(self.work), str(self.bare), cwd=root)
        _git("remote", "add", "origin", str(self.bare), cwd=self.work)

    @property
    def url(self) -> str:
        return self.bare.as_uri()

    def commit(self, version: str, *, tag: bool, annotated: bool = False) -> str:
        manifest = json.loads((self.work / "floofy.json").read_text(encoding="utf-8"))
        manifest["version"] = version
        (self.work / "floofy.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        _git("add", "-A", cwd=self.work)
        _git("commit", "-q", "--allow-empty", "-m", f"release {version}", cwd=self.work)
        if tag:
            if annotated:
                _git("tag", "-a", "-m", version, f"{self.prefix}{version}", cwd=self.work)
            else:
                _git("tag", f"{self.prefix}{version}", cwd=self.work)
        return _git("rev-parse", "HEAD", cwd=self.work)

    def release(self, version: str, *, tag: bool = True, annotated: bool = False) -> str:
        sha = self.commit(version, tag=tag, annotated=annotated)
        _git("push", "-q", "origin", "main", "--tags", cwd=self.work)
        return sha


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FLOOFY_NO_ADAPTERS", "1")
    monkeypatch.setenv("FLOOFY_ALLOW_LOCAL_GIT", "1")
    monkeypatch.delenv("KIROCREW_HOME", raising=False)
    monkeypatch.delenv(freshness.WRAPPER_ENV, raising=False)
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "kiro"))
    payload_root = tmp_path / "payload"
    fake_payload(payload_root, "0.7.0", build="0.7.0.5")
    home = tmp_path / "home"
    data = DataHome.for_host_home(home).ensure()
    write_consent(data.consent, by="tests", how="test")

    class Env:
        root = payload_root
        host_home = home
        paths = data
        scratch = tmp_path

        def argv(self, *args: str) -> list[str]:
            return ["--home", str(home), "--root", str(payload_root), *args]

        def run(self, *args: str, **kw):
            return run(self.argv(*args), non_interactive=True, actor="test", **kw)

        def forge(self, name: str = "forge", **kw) -> Forge:
            (tmp_path / name).mkdir()
            return Forge(tmp_path / name, **kw)

        def mod(self):
            return next(m for m in installed_mods(data, include_broken=False) if m.id == MOD)

    return Env()


def _install(env, ref: str, *extra: str) -> None:
    done = env.run("install", ref, "--accept-unlisted-source", "--now", *extra)
    assert done.exit == 0, done.stderr


def _plan(env, *args: str) -> dict:
    done = env.run("update", "--check", *args)
    assert done.exit == 0, done.stderr
    return {row["id"]: row for row in done.json["plan"]}


# --- discovery -----------------------------------------------------------------------------------------------


def test_newest_tag_with_the_installed_prefix_stable_only_for_a_stable_install():
    refs = {f"refs/tags/{name}": f"{i:040x}" for i, name in enumerate(["v1.0.0", "v1.1.0", "v1.2.0-rc.1", "v0.9.0", "2.0.0", "other-3.0.0", "vbogus"], start=1)}
    track = GitTrack(MOD, "ssh://forge.example/pkg/R", mode="tag", tag="v1.0.0", installed="1.0.0", prefix="v")
    candidate, why = newest_candidate(track, refs)
    assert candidate is not None and (candidate.version, candidate.tag) == ("1.1.0", "v1.1.0") and why == "", "same prefix only; the pre-release is not offered to a stable install; 2.0.0 has another prefix"
    pre = GitTrack(MOD, "ssh://forge.example/pkg/R", mode="tag", tag="v1.1.0-rc.1", installed="1.1.0-rc.1", prefix="v")
    candidate, _ = newest_candidate(pre, refs)
    assert candidate is not None and candidate.version == "1.2.0-rc.1", "a pre-release install is offered newer pre-releases"
    latest = GitTrack(MOD, "ssh://forge.example/pkg/R", mode="tag", tag="v1.1.0", installed="1.1.0", prefix="v")
    assert newest_candidate(latest, refs) == (None, "no newer tag than 1.1.0")
    pinned = GitTrack(MOD, "ssh://forge.example/pkg/R", mode="commit", commit="a" * 40, installed="1.0.0")
    assert newest_candidate(pinned, refs)[0] is None and "pinned to commit" in newest_candidate(pinned, refs)[1]


def test_branch_and_default_branch_follow_the_head_commit():
    refs = {"symref:HEAD": "refs/heads/main", "HEAD": "b" * 40, "refs/heads/main": "b" * 40, "refs/heads/dev": "c" * 40}
    default = GitTrack(MOD, "ssh://f/pkg/R", mode="default", commit="a" * 40, installed="1.0.0")
    candidate, _ = newest_candidate(default, refs)
    assert candidate == Candidate("main@bbbbbbbbbbbb", None, "b" * 40, "main") and candidate.label == "main@bbbbbbbbbbbb"
    at_head = GitTrack(MOD, "ssh://f/pkg/R", mode="branch", branch="dev", commit="c" * 40, installed="1.0.0")
    assert newest_candidate(at_head, refs) == (None, "up to date with dev (cccccccccccc)")
    gone = GitTrack(MOD, "ssh://f/pkg/R", mode="branch", branch="gone", commit="c" * 40, installed="1.0.0")
    assert newest_candidate(gone, refs)[1] == "the remote has no branch 'gone'"


def test_check_reports_a_newer_tag_and_writes_the_cache(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    newer = forge.release("1.1.0", annotated=True)
    forge.release("1.2.0-rc.1")
    row = _plan(env)[MOD]
    assert row["source"] == "git" and row["update"] is True and row["candidate"] == "1.1.0"
    assert row["git"]["candidateTag"] == "1.1.0" and row["git"]["candidateCommit"] == newer, "an annotated tag maps to the commit it points at"
    cached = gitupdates.load_cache(env.paths)["mods"][MOD]
    assert cached["status"] == "ok" and cached["candidate"]["tag"] == "1.1.0" and cached["track"]["url"] == forge.url
    rows = gitupdates.registry_rows(env.paths, installed_mods(env.paths, include_broken=False))
    assert rows[MOD]["update"] is True and rows[MOD]["candidate"] == "1.1.0" and rows[MOD]["source"] == "git" and rows[MOD]["gitCheck"]["status"] == "ok"


def test_v_prefixed_tags_keep_their_prefix(env):
    forge = env.forge(prefix="v")
    _install(env, f"{forge.url}@v1.0.0")
    forge.release("1.0.1")
    forge.release("2.0.0", tag=False)  # an untagged commit on main is no release
    row = _plan(env)[MOD]
    assert (row["candidate"], row["git"]["candidateTag"]) == ("1.0.1", "v1.0.1")


# --- applying ------------------------------------------------------------------------------------------------


def test_update_reinstalls_from_the_new_tag_carrying_the_unlisted_consent(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    newer = forge.release("1.1.0")
    asked: list[str] = []
    console = Console(input_fn=lambda prompt: asked.append(prompt) or "y", non_interactive=False)
    code, result = execute(env.argv("update", MOD, "--now"), console)
    assert code == 0, console.transcript
    assert not any("UNLISTED SOURCE" in prompt for prompt in asked), "the same repository was accepted at the install"
    assert env.mod().version == "1.1.0"
    record = read_source(env.mod().dir)
    assert record["source"] == "git" and record["git"]["tag"] == "1.1.0" and record["commit"] == newer and record["tier"] == "unlisted"
    install_row = [r for r in read_audit(env.paths.audit) if r["op"] == "install"][-1]
    assert install_row["result"] == "ok" and install_row["unlistedSource"]["how"] == "carried" and install_row["commit"] == newer
    assert [r for r in read_audit(env.paths.audit) if r["op"] == "update"][-1]["detail"] == f"{MOD} -> 1.1.0"
    after = gitupdates.load_cache(env.paths)["mods"][MOD]
    assert after["installed"] == "1.1.0" and after["candidate"] is None, "the cache was re-checked for the new install"
    assert _plan(env)[MOD]["update"] is False


def test_update_all_covers_git_mods_and_an_empty_registry_is_not_fatal(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    forge.release("1.0.5")
    done = env.run("update", "--now")
    assert done.exit == 0, done.stderr
    assert env.mod().version == "1.0.5"


def test_rollback_with_to_and_the_update_shows_again(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    forge.release("1.1.0")
    assert env.run("update", MOD, "--now").exit == 0
    back = env.run("update", MOD, "--to", "1.0.0", "--now")
    assert back.exit == 0, back.stderr
    assert env.mod().version == "1.0.0" and read_source(env.mod().dir)["git"]["tag"] == "1.0.0"
    assert _plan(env)[MOD]["candidate"] == "1.1.0", "after a rollback the newer tag is offered again"
    missing = env.run("update", MOD, "--to", "9.9.9")
    assert missing.exit == 0 and "the remote has no tag for version 9.9.9" in missing.stdout


def test_a_tag_moved_between_check_and_clone_is_refused(env, monkeypatch: pytest.MonkeyPatch):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    forge.release("1.1.0")
    real = gitupdates.ls_remote

    def stale(url, **kw):
        refs = real(url, **kw)
        refs["refs/tags/1.1.0"] = "f" * 40
        return refs

    monkeypatch.setattr(gitupdates, "ls_remote", stale)
    done = env.run("update", MOD, "--now")
    assert done.exit == 1 and "the tag moved since" in done.stderr
    assert env.mod().version == "1.0.0", "the installed tree is untouched"


def test_default_branch_install_follows_the_branch_head(env):
    forge = env.forge()
    _install(env, forge.url)
    head = forge.release("1.0.1", tag=False)
    row = _plan(env)[MOD]
    assert row["update"] and row["candidate"] == f"main@{head[:12]}"
    assert env.run("update", MOD, "--now").exit == 0
    assert env.mod().version == "1.0.1" and read_source(env.mod().dir)["commit"] == head
    assert _plan(env)[MOD]["update"] is False


def test_a_checkout_holding_another_mod_id_is_refused(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    manifest = json.loads((forge.work / "floofy.json").read_text(encoding="utf-8"))
    manifest["id"] = "someone-else"
    (forge.work / "floofy.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    forge.release("1.1.0")  # release() rewrites the version only; the id change rides along
    done = env.run("update", MOD, "--now")
    assert done.exit == 1 and "not 'example-theme'" in done.stderr


# --- back-compat: records written by an older FloofyCrew ----------------------------------------------------


def _rewrite_record(env, record: dict | None) -> None:
    path = env.mod().dir / ".floofy" / "source.json"
    if record is None:
        path.unlink()
    else:
        path.write_text(json.dumps(record), encoding="utf-8")


def test_a_record_with_ref_text_only_is_recovered_and_migrated(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    old = read_source(env.mod().dir)
    _rewrite_record(env, {"source": "git", "ref": f"{forge.url}@1.0.0", "sha256": old["sha256"], "installedAt": old["installedAt"]})
    forge.release("1.1.0")
    row = _plan(env)[MOD]
    assert row["update"] and row["candidate"] == "1.1.0" and row["gitCheck"]["migrated"] is True
    record = read_source(env.mod().dir)
    assert record["git"]["url"] == forge.url and record["git"]["tag"] == "1.0.0" and record["recoveredFrom"] == "ref" and record["sha256"] == old["sha256"]


def test_a_lost_record_is_recovered_from_the_audit_log(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    _rewrite_record(env, None)
    forge.release("1.1.0")
    row = _plan(env)[MOD]
    assert row["update"] and row["candidate"] == "1.1.0"
    assert read_source(env.mod().dir)["recoveredFrom"] == "audit"
    assert env.run("update", MOD, "--now").exit == 0 and env.mod().version == "1.1.0"


def test_a_lost_record_is_recovered_from_the_manifest_links(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    mod_dir = env.mod().dir
    manifest = json.loads((mod_dir / "floofy.json").read_text(encoding="utf-8"))
    manifest["links"] = {"source": forge.url + "/"}  # a git reference; the tag is matched to the version at the first check
    (mod_dir / "floofy.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _rewrite_record(env, None)
    env.paths.audit.unlink()
    forge.release("1.1.0")
    row = _plan(env)[MOD]
    assert row["update"] and row["candidate"] == "1.1.0"
    record = read_source(mod_dir)
    assert record["recoveredFrom"] == "manifest" and record["git"]["tag"] == "1.0.0" and record["commit"]


def test_nothing_to_recover_is_source_unknown_not_an_error(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    _rewrite_record(env, None)
    env.paths.audit.unlink()
    row = _plan(env)[MOD]
    assert row["source"] == "unknown" and row["sourceUnknown"] and row["update"] is False and "reinstall once" in row["why"]
    rows = gitupdates.registry_rows(env.paths, installed_mods(env.paths, include_broken=False))
    assert rows[MOD]["sourceUnknown"] is True and rows[MOD]["update"] is False
    assert gitupdates.registry_rows(env.paths, installed_mods(env.paths, include_broken=False), in_registry=lambda mod_id: True) == {}, "a registry entry is the registry rows' business"


# --- failures ------------------------------------------------------------------------------------------------


def test_an_unreachable_remote_is_a_failed_check_retried_later(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    forge.release("1.1.0")
    assert _plan(env)[MOD]["update"]
    moved = forge.bare.with_name("moved.git")
    forge.bare.rename(moved)
    row = _plan(env)[MOD]
    assert row["gitCheck"]["status"] == "failed" and row["update"] is False and "update check failed" in row["why"] and row["gitCheck"]["error"]
    cached = gitupdates.load_cache(env.paths)["mods"][MOD]
    assert cached["status"] == "failed" and cached["failures"] == 1 and cached["candidate"]["version"] == "1.1.0", "the last good answer is kept"
    rows = gitupdates.registry_rows(env.paths, installed_mods(env.paths, include_broken=False))
    assert rows[MOD]["gitCheck"]["status"] == "failed" and rows[MOD]["candidate"] == "1.1.0"
    track, _ = gitupdates.track_for(env.mod(), env.paths)
    checked = gitupdates._epoch(cached["checkedAt"])
    assert not gitupdates.due(cached, track, now=checked + gitupdates.RETRY_BASE - 1)
    assert gitupdates.due(cached, track, now=checked + gitupdates.RETRY_BASE)
    second = {**cached, "failures": 2}
    assert not gitupdates.due(second, track, now=checked + gitupdates.RETRY_BASE * 2 - 1), "the retry backs off"
    failed_update = env.run("update", MOD, "--now")
    assert failed_update.exit == 0 and env.mod().version == "1.0.0", "a remote that does not answer applies nothing and is no error"


def test_classify_failure_names_expired_credentials():
    assert gitupdates.classify_failure("git@git.example: Permission denied (publickey).\nfatal: Could not read from remote repository.") == "auth"
    assert gitupdates.classify_failure("ssh: Could not resolve hostname git.example: Name or service not known") == "unreachable"
    assert gitupdates.classify_failure("fatal: '/srv/x.git' does not appear to be a git repository") == "missing"


def test_a_hung_remote_is_bounded_by_the_timeout(env):
    def hang(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    results = gitupdates.check(env.paths, installed_mods(env.paths, include_broken=False), force=True, runner=hang)
    assert results[0].status == "failed" and results[0].reason == "timeout"


# --- the unattended trigger -----------------------------------------------------------------------------------


class _Ctx:
    def __init__(self, env, *, offline: bool = False, check: bool = True):
        self.home = env.paths
        self.host_home = env.host_home
        self.offline = offline
        self._check = check

    def settings(self):
        check = self._check

        class S:
            def get(self, key):
                return check

        return S()


def test_trigger_checks_in_place_on_the_timer_and_only_when_due(env):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    forge.release("1.1.0")
    assert freshness._git_step(_Ctx(env, offline=True)) == "offline"
    assert freshness._git_step(_Ctx(env, check=False)) == "disabled (updates.check false)"
    first = freshness._git_step(_Ctx(env))
    assert first.startswith("checked 1 git mod(s): 1 update(s) known")
    assert freshness._git_step(_Ctx(env)) == "fresh", "checked at most every CHECK_TTL"


def test_trigger_on_the_path_wrapper_hands_the_check_to_a_detached_process(env, monkeypatch: pytest.MonkeyPatch):
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    started: list[dict] = []

    class FakePopen:
        def __init__(self, argv, **kw):
            started.append({"argv": argv, **kw})

    monkeypatch.setattr(freshness, "_popen", FakePopen)
    monkeypatch.setenv(freshness.WRAPPER_ENV, "1")
    assert freshness._git_step(_Ctx(env)) == "started in the background"
    assert started and started[0]["start_new_session"] is True and started[0]["argv"][-4:] == ["update", "--check", "--git-only", "--due-only"]
    assert freshness.WRAPPER_ENV not in started[0]["env"] and started[0]["env"]["FLOOFY_ACTOR"] == "trigger"
    assert freshness._git_step(_Ctx(env)) == "a background check is already running", "one at a time"
    assert gitupdates.load_cache(env.paths)["mods"] == {}, "the wrapper path itself asked no remote"
    # what the detached process runs: the due-only check, which releases the lock
    done = env.run("update", "--check", "--git-only", "--due-only")
    assert done.exit == 0 and not (env.paths.cache / "git-updates.lock").exists()
    assert gitupdates.load_cache(env.paths)["mods"][MOD]["status"] == "ok"


# --- a git-installed mod whose id the registry also lists: 1.3.19's behaviour ----------------------------------


def _registry_lists(env, forge: Forge, version: str) -> None:
    """A merged registry cache listing ``example-theme`` at ``version`` (a link record on the scratch forge)."""
    import hashlib  # noqa: PLC0415

    from floofy_core.gitsource import manifest_sha256  # noqa: PLC0415

    files = []
    for path in sorted(p for p in forge.work.rglob("*") if p.is_file() and ".git" not in p.parts and p.name != "floofy.json"):
        data = path.read_bytes()
        files.append({"path": path.relative_to(forge.work).as_posix(), "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
    commit = _git("rev-parse", "HEAD", cwd=forge.work)
    entry = {"version": version, "kirocrew": ">=0.7.0 <0.9.0", "editions": ["internal", "external"], "compat": {}, "dependencies": {}, "channel": "stable", "publishedAt": "2026-12-12T00:00:00Z", "link": {"repo": forge.url, "commit": commit, "manifestSha256": manifest_sha256(forge.work)}, "files": files}
    document = {"schema": 1, "source": "test:forge", "generatedAt": "2026-12-12T00:00:00Z", "mods": [{"id": MOD, "name": "Example theme", "description": "", "authors": ["tests"], "tags": [], "repo": forge.url, "versions": [entry]}]}
    env.paths.index_cache.write_text(json.dumps({"schema": 1, "merged": True, "generatedAt": "2026-12-12T00:00:00Z", "documents": [{"source": "forge", "key": "forge", "url": "https://forge.example/registry/", "trust": "index", "signature": "verified", "document": document}]}), encoding="utf-8")


def test_a_git_mod_whose_id_the_registry_lists_keeps_the_registry_path(env):
    """Unchanged from 1.3.19: the registry answers for that id; its repository is never asked and no git row is served."""
    forge = env.forge()
    _install(env, f"{forge.url}@1.0.0")
    forge.release("1.0.5")
    _registry_lists(env, forge, "1.0.5")
    forge.release("1.2.0")  # a newer tag the git check would offer; the registry path must not see it
    assert MOD not in _plan(env), "a plain `floofy update --check` skips a non-registry install, as 1.3.19 did"
    row = _plan(env, "--all")[MOD]
    assert row["source"] == "registry" and row["inRegistry"] is True and row["candidate"] == "1.0.5" and row["update"] is True
    assert "git" not in row and "gitCheck" not in row
    assert MOD not in gitupdates.load_cache(env.paths)["mods"], "no ls-remote for it"
    cache = __import__("floofy_core.registry", fromlist=["IndexCache"]).IndexCache.load(env.paths)
    mods = installed_mods(env.paths, include_broken=False)
    assert gitupdates.registry_rows(env.paths, mods, in_registry=lambda mod_id: cache.find(mod_id) is not None) == {}
    assert not gitupdates.any_due(env.paths, mods, in_registry=lambda mod_id: cache.find(mod_id) is not None), "the trigger asks no remote for it"
    done = env.run("update", MOD, "--now")
    assert done.exit == 0, done.stderr
    assert env.mod().version == "1.0.5" and read_source(env.mod().dir)["source"] == "registry", "the update came from the registry, as in 1.3.19"
