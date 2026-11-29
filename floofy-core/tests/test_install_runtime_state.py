"""``installer.place`` keeps a mod's ``.floofy/`` runtime state across an update without copying it.

The state can be large (kirocrew-ide keeps a 1.8 GB engine in it) and live (agent-orchestrator keeps
its bus socket there). The first version of ``place`` copied it to a scratch dir, deleted the tree
and copied it back: minutes of I/O, a socket that could not be copied (``[Errno 6]``, test box,
2026-10-04) and, when the process was killed between the copies (2026-11-29), a mod that came back
with an empty data dir. Now the new tree is assembled under ``work/<id>/`` and moved into place by
renames, and the state travels by rename too; only a *staged* install (the running mod keeps its
state) takes a snapshot of regular files and directories.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from floofy_core.datahome import DataHome
from floofy_core.installer import ASIDE_SUFFIX, ResolvedSource, place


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
