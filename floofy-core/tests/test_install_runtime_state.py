"""``installer.place`` keeps a mod's ``.floofy/`` runtime state across an update without copying it.

The state can be large (kirocrew-ide keeps a 1.8 GB engine in it) and live (agent-orchestrator keeps
its bus socket there). The first version of ``place`` copied it to a scratch dir, deleted the tree
and copied it back: minutes of I/O, a socket that could not be copied (``[Errno 6]``, test box,
2026-10-04), and a hook that kept running through a ``--now`` install re-created ``.floofy/`` under
the tree while the ``rmtree`` walked it, so the install died with ``[Errno 39] Directory not empty``
and the retry a minute later took the husk for the state (2026-11-29, 2026-12-03 twice: the real
state sat in the scratch copy). Now the new tree is assembled under ``work/<id>/`` and moved into
place by renames, the state travels by rename too, a path the running hook re-creates mid-swap is
set aside and dropped, and only a *staged* install (the running mod keeps its state) takes a
snapshot of regular files and directories.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import tempfile
import threading
from pathlib import Path

import pytest

from floofy_core.datahome import DataHome
from floofy_core.installer import ASIDE_SUFFIX, InstallError, ResolvedSource, _move, place
from floofy_core.modstore import installed_mods


def _mod_source(tmp_path: Path, version: str, *, mod_id: str = "sock-mod") -> tuple[Path, dict]:
    root = tmp_path / f"src-{mod_id}-{version}"
    root.mkdir()
    manifest = {"schema": 1, "id": mod_id, "name": "Sock", "version": version, "parts": [], "files": []}
    (root / "floofy.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "README.md").write_text(f"v{version}\n", encoding="utf-8")
    return root, manifest


def _source(root: Path) -> ResolvedSource:
    return ResolvedSource(kind="path", ref=str(root), root=root)


def _install(home: DataHome, tmp_path: Path, version: str, *, stage: bool = False) -> Path:
    root, manifest = _mod_source(tmp_path, version)
    target, _ = place(home, _source(root), manifest, stage=stage)
    return target


def _leave_state(runtime: Path) -> None:
    """What a running hook leaves behind: a config, a runs dir with a row, a log."""
    (runtime / "runs" / "r1").mkdir(parents=True, exist_ok=True)
    (runtime / "config.json").write_text('{"peer_messaging": true}', encoding="utf-8")
    (runtime / "runs" / "r1" / "bus.jsonl").write_text('{"id":"m1"}\n', encoding="utf-8")


def _assert_state_kept(kept: Path) -> None:
    assert json.loads((kept / "config.json").read_text()) == {"peer_messaging": True}
    assert (kept / "runs" / "r1" / "bus.jsonl").read_text() == '{"id":"m1"}\n'
    assert json.loads((kept / "source.json").read_text())["source"] == "path", "the source record is rewritten for the new version"


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="unix sockets only")
def test_direct_update_renames_the_state_across_with_its_live_socket(tmp_path: Path) -> None:
    # the data home needs a SHORT path: AF_UNIX caps a socket path at ~104 bytes and pytest's tmp_path is deeper
    short = Path(tempfile.mkdtemp(prefix="fl-"))
    try:
        _run_live_socket(short, tmp_path)
    finally:
        shutil.rmtree(short, ignore_errors=True)


def _run_live_socket(short: Path, tmp_path: Path) -> None:
    home = DataHome(short / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    assert (installed / "README.md").read_text() == "v1.0.0\n"
    runtime = installed / ".floofy"
    _leave_state(runtime)
    os.mkfifo(runtime / "pipe")
    before = os.stat(runtime).st_ino
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(runtime / "bus.sock"))
    listener.listen(1)
    try:
        installed2 = _install(home, tmp_path, "1.1.0")
        assert installed2 == installed and (installed / "README.md").read_text() == "v1.1.0\n"
        kept = installed / ".floofy"
        _assert_state_kept(kept)
        assert os.stat(kept).st_ino == before, "the state directory was renamed, not copied"
        assert stat.S_ISFIFO(os.lstat(kept / "pipe").st_mode), "special files travel with the directory"
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(kept / "bus.sock"))  # the hook that bound it is still listening at the same path
        finally:
            client.close()
    finally:
        listener.close()
    assert not (home.mods / f"sock-mod{ASIDE_SUFFIX}").exists() and not (home.work / "sock-mod").exists(), "nothing is left aside"


def test_staged_update_snapshots_the_state_and_leaves_the_running_mod_alone(tmp_path: Path) -> None:
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    runtime = installed / ".floofy"
    _leave_state(runtime)
    os.mkfifo(runtime / "pipe")
    before = os.stat(runtime).st_ino

    staged = _install(home, tmp_path, "1.1.0", stage=True)
    assert staged == home.pending / "sock-mod" and (staged / "README.md").read_text() == "v1.1.0\n"
    _assert_state_kept(staged / ".floofy")
    assert not (staged / ".floofy" / "pipe").exists(), "a snapshot carries regular files and directories only"
    # the installed mod is still running from its own state: same files, same inode, the fifo still there
    assert (installed / "README.md").read_text() == "v1.0.0\n" and os.stat(runtime).st_ino == before
    assert (runtime / "pipe").exists() and json.loads((runtime / "source.json").read_text())["ref"].endswith("src-sock-mod-1.0.0")
    assert not (home.work / "sock-mod").exists(), "the stage was assembled in work/ and renamed into pending/"


def test_staging_again_replaces_the_previous_stage(tmp_path: Path) -> None:
    home = DataHome(tmp_path / "h" / "floofy")
    _install(home, tmp_path, "1.0.0", stage=True)
    (home.pending / "sock-mod" / "stray.txt").write_text("x", encoding="utf-8")
    staged = _install(home, tmp_path, "1.1.0", stage=True)
    assert (staged / "README.md").read_text() == "v1.1.0\n" and not (staged / "stray.txt").exists()


def test_a_failed_copy_leaves_the_installed_mod_untouched(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads unreadable files")
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    _leave_state(installed / ".floofy")
    root, manifest = _mod_source(tmp_path, "1.1.0")
    (root / "secret.txt").write_text("x", encoding="utf-8")
    (root / "secret.txt").chmod(0)
    try:
        with pytest.raises(shutil.Error):
            place(home, _source(root), manifest, stage=False)
    finally:
        (root / "secret.txt").chmod(0o644)
    assert (installed / "README.md").read_text() == "v1.0.0\n", "the previous tree was never touched"
    _assert_state_kept(installed / ".floofy")
    # the next install replaces whatever the failed one left under work/
    _install(home, tmp_path, "1.2.0")
    assert (installed / "README.md").read_text() == "v1.2.0\n"
    _assert_state_kept(installed / ".floofy")


def test_an_update_interrupted_after_the_swap_is_finished_by_the_next_one(tmp_path: Path) -> None:
    """The run died after the new tree took ``mods/<id>/`` but before the state moved across: the aside still holds it."""
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    _leave_state(installed / ".floofy")
    aside = home.mods / f"sock-mod{ASIDE_SUFFIX}"
    installed.rename(aside)
    root, manifest = _mod_source(tmp_path, "1.1.0")
    shutil.copytree(root, installed)  # the new tree, no .floofy yet
    assert not (installed / ".floofy").exists()

    _install(home, tmp_path, "1.2.0")
    assert (installed / "README.md").read_text() == "v1.2.0\n"
    _assert_state_kept(installed / ".floofy")
    assert not aside.exists()


def test_an_update_interrupted_between_the_renames_is_finished_by_the_next_one(tmp_path: Path) -> None:
    """The run died with the previous tree aside and nothing at ``mods/<id>/``: the aside stands in for it."""
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    _leave_state(installed / ".floofy")
    aside = home.mods / f"sock-mod{ASIDE_SUFFIX}"
    installed.rename(aside)
    assert not installed.exists()

    _install(home, tmp_path, "1.2.0")
    assert (installed / "README.md").read_text() == "v1.2.0\n"
    _assert_state_kept(installed / ".floofy")
    assert not aside.exists()


def test_the_source_trees_own_runtime_dir_never_wins_over_installed_state(tmp_path: Path) -> None:
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    _leave_state(installed / ".floofy")
    root, manifest = _mod_source(tmp_path, "1.1.0")
    (root / ".floofy").mkdir()
    (root / ".floofy" / "config.json").write_text('{"from": "the checkout"}', encoding="utf-8")
    place(home, _source(root), manifest, stage=False)
    _assert_state_kept(installed / ".floofy")


def test_a_fresh_install_keeps_whatever_runtime_dir_the_source_ships(tmp_path: Path) -> None:
    home = DataHome(tmp_path / "h" / "floofy")
    root, manifest = _mod_source(tmp_path, "1.0.0")
    (root / ".floofy").mkdir()
    (root / ".floofy" / "config.json").write_text('{"from": "the checkout"}', encoding="utf-8")
    installed, _ = place(home, _source(root), manifest, stage=False)
    assert json.loads((installed / ".floofy" / "config.json").read_text()) == {"from": "the checkout"}
    assert (installed / ".floofy" / "source.json").is_file()


def test_a_dev_link_is_replaced_without_touching_the_checkout(tmp_path: Path) -> None:
    home = DataHome(tmp_path / "h" / "floofy").ensure()
    checkout, _ = _mod_source(tmp_path, "0.9.0")
    (checkout / ".floofy").mkdir()
    (checkout / ".floofy" / "config.json").write_text('{"dev": true}', encoding="utf-8")
    home.mod_dir("sock-mod").symlink_to(checkout, target_is_directory=True)

    installed = _install(home, tmp_path, "1.0.0")
    assert installed.is_dir() and not installed.is_symlink() and (installed / "README.md").read_text() == "v1.0.0\n"
    assert not (installed / ".floofy" / "config.json").exists(), "a linked checkout's state is not the install's"
    assert (checkout / "README.md").read_text() == "v0.9.0\n" and (checkout / ".floofy" / "config.json").is_file()
    assert not (home.mods / f"sock-mod{ASIDE_SUFFIX}").exists()


# --- the gateway's hook keeps running through a `--now` install and re-creates its data dir by path ---------


def _hook_touches_data_dir(mod_dir: Path) -> None:
    """What the Loader does for a running hook on every config read and log line: ``mod_data_dir`` is a
    ``mkdir(parents=True)`` of ``mods/<id>/.floofy/`` and the log handler reopens ``mod.log`` by path."""
    (mod_dir / ".floofy").mkdir(parents=True, exist_ok=True)
    with (mod_dir / ".floofy" / "mod.log").open("a", encoding="utf-8") as fh:
        fh.write("a line the hook logged while the tree was away\n")


def _only_the_mod(home: DataHome) -> list[str]:
    return sorted(p.name for p in home.mods.iterdir())


def test_a_hook_re_creating_its_data_dir_mid_swap_does_not_break_the_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 2026-12-03 incident, made deterministic: the hook re-creates ``mods/<id>/.floofy/`` in the instant the
    tree is away (twice in a row) and again after the new tree went in, before the state moved across."""
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    runtime = installed / ".floofy"
    _leave_state(runtime)
    (runtime / "mod.log").write_text("the real log\n", encoding="utf-8")
    before = os.stat(runtime).st_ino
    real_rename = os.rename
    intrusions = {"tree": 2, "state": 1}

    def racing_rename(src, dst, *args, **kwargs):
        target = Path(dst)
        if target == installed and intrusions["tree"] > 0:
            intrusions["tree"] -= 1
            _hook_touches_data_dir(installed)  # mods/<id>/ is away: this creates a husk where the new tree must go
        elif target == runtime and intrusions["state"] > 0:
            intrusions["state"] -= 1
            _hook_touches_data_dir(installed)  # the new tree is in, its .floofy/ is not yet: a husk .floofy/ with a log
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", racing_rename)
    _install(home, tmp_path, "1.1.0")
    monkeypatch.undo()

    assert intrusions == {"tree": 0, "state": 0}, "every planned intrusion happened"
    assert (installed / "README.md").read_text() == "v1.1.0\n"
    _assert_state_kept(runtime)
    assert os.stat(runtime).st_ino == before, "the real state was renamed into the new tree, not a husk kept"
    assert (runtime / "mod.log").read_text() == "the real log\n", "the husk's log fragment is dropped, not merged over the real log"
    assert _only_the_mod(home) == ["sock-mod"], "no aside and no husk is left beside the mod"
    assert not (home.work / "sock-mod").exists()
    assert [(m.id, m.problem) for m in installed_mods(home)] == [("sock-mod", None)]


def test_a_live_writer_hammering_the_data_dir_never_breaks_an_update(tmp_path: Path) -> None:
    """A thread does what the gateway did on the owner's desk, as fast as it can, through sixty updates:
    with the copying installer every one of them died (``[Errno 39]``); with renames none may."""
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    runtime = installed / ".floofy"
    _leave_state(runtime)
    for i in range(300):
        (runtime / "runs" / f"blob{i}").write_text("x", encoding="utf-8")
    before = os.stat(runtime).st_ino
    stop = threading.Event()
    touches = [0]

    def hammer() -> None:
        while not stop.is_set():
            try:
                _hook_touches_data_dir(installed)
                touches[0] += 1
            except OSError:
                pass  # the instant the tree is away, a path-based open can fail; the hook's logger swallows that too

    writer = threading.Thread(target=hammer, daemon=True)
    writer.start()
    try:
        for n in range(1, 61):
            _install(home, tmp_path, f"1.0.{n}")
            assert (installed / "README.md").read_text() == f"v1.0.{n}\n"
            _assert_state_kept(runtime)
            assert os.stat(runtime).st_ino == before
    finally:
        stop.set()
        writer.join()
    assert touches[0] > 0
    assert _only_the_mod(home) == ["sock-mod"]
    assert sorted(p.name for p in (runtime / "runs").iterdir()) == sorted(["r1"] + [f"blob{i}" for i in range(300)])


def test_a_real_tree_appearing_mid_swap_is_not_taken_for_a_husk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a bare ``.floofy/`` is set aside; a tree with a ``floofy.json`` is someone else's install and stays."""
    home = DataHome(tmp_path / "h" / "floofy")
    installed = _install(home, tmp_path, "1.0.0")
    _leave_state(installed / ".floofy")
    other, _ = _mod_source(tmp_path, "9.9.9")
    real_rename = os.rename
    planted = []

    def racing_rename(src, dst, *args, **kwargs):
        if Path(dst) == installed and not planted:
            shutil.copytree(other, installed)
            planted.append(installed)
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", racing_rename)
    root, manifest = _mod_source(tmp_path, "1.1.0")
    with pytest.raises(InstallError, match="not a husk"):
        place(home, _source(root), manifest, stage=False)
    monkeypatch.undo()

    assert (installed / "README.md").read_text() == "v9.9.9\n", "the tree that appeared is left untouched"
    aside = home.mods / f"sock-mod{ASIDE_SUFFIX}"
    assert json.loads((aside / ".floofy" / "config.json").read_text()) == {"peer_messaging": True}, "the real state waits in the aside"
    # once the stranger is gone, the next install finishes the update from the aside
    shutil.rmtree(installed)
    _install(home, tmp_path, "1.2.0")
    assert (installed / "README.md").read_text() == "v1.2.0\n"
    _assert_state_kept(installed / ".floofy")
    assert _only_the_mod(home) == ["sock-mod"]


def test_a_rename_that_finds_its_target_taken_never_nests_the_tree_inside_it(tmp_path: Path) -> None:
    """``shutil.move`` onto an existing directory moves the source *into* it; the copy fallback is for another filesystem only."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "floofy.json").write_text("{}", encoding="utf-8")
    taken = tmp_path / "taken"
    (taken / ".floofy").mkdir(parents=True)
    with pytest.raises(OSError):
        _move(source, taken)
    assert not (taken / "src").exists() and (source / "floofy.json").exists()
