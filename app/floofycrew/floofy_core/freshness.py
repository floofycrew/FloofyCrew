"""Unattended update freshness for the re-apply trigger (Requirement 7.7).

The App reminds the user about updates — FloofyCrew's own release banner and the
per-mod update rows — from **cached** data: ``cache/self-update.json`` (the daily
release check) and the registry source caches. The Loader deliberately performs
no network I/O, and until 1.3.1 the caches were only written when the user ran
``floofy doctor``/``status``/``self-update`` or refreshed a source by hand — a
user who never opened a terminal was never reminded.

:func:`run` closes that gap from the one place that already runs unattended,
outside the gateway and with the user's own credentials: the re-apply trigger's
``floofy apply --if-changed`` (the hourly user timer on the internal edition,
the PATH wrapper on the public one; design DR-3). It performs, best-effort:

* the **release check** — :func:`floofy_core.cli.cmd_selfupdate.update_check`,
  which is itself cached for 24 h and honours ``updates.check``, so the hourly
  trigger costs at most one GET a day;
* a **registry-source refresh** at most once every :data:`REFRESH_TTL` seconds,
  judged by the newest ``meta.json`` ``fetchedAt`` across the configured
  sources (a source the user added but never fetched does not force one — the
  user has not opted into that registry's traffic until the first explicit
  refresh wrote a cache; missing/broken metadata among fetched sources counts as
  stale);
* the **edition's default source** (Requirement 8.12), before the two above:
  recorded when it is missing from ``registries.json`` (add-only — a row the
  user has keeps its trust settings) and fetched on every tick while its cache
  is not usable (never fetched, refused, errored), because FloofyCrew's own
  registry is the one source the user consented to at ``floofy init``. Once it
  is usable it falls under the daily rule like every other source;
* the **git update check** (:mod:`floofy_core.gitupdates`): every mod installed
  from a git reference has its repository asked with ``git ls-remote`` at most
  every :data:`floofy_core.gitupdates.CHECK_TTL` seconds (a failed check retries
  after an hour, backing off), so the App's update badge covers those mods too.
  On the hourly timer it runs in place (each remote bounded by a timeout); on
  the PATH wrapper — the run right before a gateway starts — it is handed to a
  detached background ``floofy update --check --git-only`` so a slow remote or
  an expired credential can never delay the gateway;
* the **quarantine heal** (Requirement 6.7; :mod:`floofy_core.quarantine_heal`),
  last: a mod the host update parked comes back when the registry cache grades a
  version ``tested``/``expected`` on the current host. It runs after the refresh
  so a matrix row the Forge published this hour acts this hour, and also when
  the refresh was skipped or offline (the cache may already hold the row).

Both steps are silent and never raise: the trigger's job is re-applying patches,
and an expired credential, an offline desk or a broken feed must not fail it —
the caches simply stay at their previous state (the release check grades itself
``unreachable`` and keeps the previous ``latest``). ``updates.check`` false
disables the two update steps (the default source is still recorded, not
fetched); the audit trail comes from the steps themselves
(``registry-refresh`` rows carry ``actor=trigger`` via ``FLOOFY_ACTOR``).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

__all__ = ["REFRESH_TTL", "run"]

#: How old the newest fetched source cache may be before the trigger refreshes (seconds).
REFRESH_TTL = 24 * 60 * 60


def _parse_iso(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _newest_fetch(ctx: Any, sources: list[Any]) -> tuple[float | None, bool]:
    """(newest ``fetchedAt`` across fetched sources, whether any source has been fetched at all)."""
    newest: float | None = None
    any_fetched = False
    for source in sources:
        meta_path = ctx.home.cache_sources / source.key / "meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        any_fetched = True
        stamp = _parse_iso(meta.get("fetchedAt"))
        if stamp is not None and (newest is None or stamp > newest):
            newest = stamp
    return newest, any_fetched


def _default_source_step(ctx: Any, *, fetch: bool) -> str:
    """Requirement 8.12 on the trigger: record the edition's default source when missing, fetch it while its cache is unusable."""
    from .cli.cmd_registry import ensure_default_sources, fetch_default_sources  # noqa: PLC0415
    from .registry_sources import SourceStore  # noqa: PLC0415

    store = SourceStore.load(ctx.home)
    record = ensure_default_sources(ctx, store, why="re-apply trigger")
    if record["status"] in ("none", "error"):
        return record["status"] if record["status"] == "none" else f"error: {record.get('error')}"
    if not record["pending"]:
        return f"{record['status']}, usable"
    if not fetch:
        return f"{record['status']}, not fetched ({'offline' if ctx.offline else 'updates.check false'})"
    outcome = fetch_default_sources(ctx, store, record["pending"], why="re-apply trigger")
    return f"{record['status']}, fetched: usable {len(outcome['usable'])}, refused {len(outcome['refused'])}"


def run(ctx: Any, *, now: float | None = None) -> dict[str, Any]:
    """The trigger's freshness pass; returns a small report for ``--json`` documents. Never raises."""
    report = _updates(ctx, now=now)
    report["git"] = _git_step(ctx, now=now)
    # 3. the quarantine heal (Requirement 6.7), on every path above — offline or with the update steps disabled the
    # cache may already hold the row that frees a parked mod; after the refresh so a row published this hour acts now
    report["quarantine"] = _quarantine_step(ctx)
    return report


def _updates(ctx: Any, *, now: float | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {"selfUpdate": "skipped", "registry": "skipped", "defaultSource": "skipped"}
    try:
        enabled = bool(ctx.settings().get("updates.check"))
    except Exception:  # noqa: BLE001 - unreadable settings never fail the trigger
        enabled = True

    # 0. the edition's default source: recorded when missing (no network), fetched while unusable (Requirement 8.12)
    try:
        report["defaultSource"] = _default_source_step(ctx, fetch=enabled and not ctx.offline)
    except Exception as exc:  # noqa: BLE001
        report["defaultSource"] = f"error: {exc}"

    if ctx.offline:
        report["selfUpdate"] = report["registry"] = "offline"
        return report
    if not enabled:
        report["selfUpdate"] = report["registry"] = "disabled (updates.check false)"
        return report

    # 1. the daily release check (its own 24 h cache makes the hourly trigger cheap)
    try:
        from .cli.cmd_selfupdate import update_check  # noqa: PLC0415

        outcome = update_check(ctx)
        report["selfUpdate"] = outcome.status
    except Exception as exc:  # noqa: BLE001
        report["selfUpdate"] = f"error: {exc}"

    # 2. the registry refresh, at most once per REFRESH_TTL
    try:
        from .registry_sources import SourceStore, refresh  # noqa: PLC0415

        store = SourceStore.load(ctx.home)
        if not store.sources:
            report["registry"] = "no sources"
            return report
        newest, any_fetched = _newest_fetch(ctx, store.sources)
        if not any_fetched:
            report["registry"] = "never fetched (waiting for the user's first explicit refresh)"
            return report
        moment = time.time() if now is None else now
        if newest is not None and moment - newest < REFRESH_TTL:
            report["registry"] = f"fresh (fetched {datetime.fromtimestamp(newest, tz=timezone.utc).isoformat()})"
            return report
        outcome = refresh(ctx.home, store, opener_for=ctx.url_opener)
        report["registry"] = f"refreshed: {outcome.merged_mods} mod(s) from {len(outcome.usable)} usable source(s), refused {len(outcome.refused)}"
        ctx.audit.record(
            "registry-refresh",
            result="ok" if not outcome.refused else ("partial" if outcome.usable else "refused"),
            detail=f"unattended (re-apply trigger): usable {len(outcome.usable)}, refused {len(outcome.refused)}; merged {outcome.merged_mods} mod(s)",
            files=[str(ctx.home.index_cache), str(ctx.home.compat_cache)],
            sources=outcome.decisions(),
        )
    except Exception as exc:  # noqa: BLE001
        report["registry"] = f"error: {exc}"
    return report


#: How the background check is started (a seam for the tests).
_popen = subprocess.Popen

#: Set by the PATH wrapper around ``floofy apply --if-changed`` (:func:`floofy_core.triggers.path_wrapper_script`): a gateway is about to start.
WRAPPER_ENV = "FLOOFY_WRAPPER_ACTIVE"


def _git_step(ctx: Any, *, now: float | None = None) -> str:
    """The unattended git update check; never raises, never blocks a gateway start."""
    try:
        if ctx.offline:
            return "offline"
        try:
            enabled = bool(ctx.settings().get("updates.check"))
        except Exception:  # noqa: BLE001
            enabled = True
        if not enabled:
            return "disabled (updates.check false)"
        from .gitupdates import acquire_background_lock, any_due, check  # noqa: PLC0415
        from .modstore import installed_mods  # noqa: PLC0415
        from .registry import IndexCache  # noqa: PLC0415

        mods = installed_mods(ctx.home, include_broken=False)
        cache = IndexCache.load(ctx.home)
        in_registry = lambda mod_id: cache.find(mod_id) is not None  # noqa: E731
        if not any_due(ctx.home, mods, now=now, in_registry=in_registry):
            return "fresh"
        if os.environ.get(WRAPPER_ENV):
            if not acquire_background_lock(ctx.home, now=now):
                return "a background check is already running"
            return _spawn_background_check(ctx)
        results = check(ctx.home, mods, force=False, now=now, in_registry=in_registry)
    except Exception as exc:  # noqa: BLE001 - the trigger's job is re-applying patches
        return f"error: {exc}"
    asked = [r for r in results if r.checked]
    updates = sum(1 for r in results if r.candidate is not None)
    failed = sum(1 for r in asked if r.status == "failed")
    unknown = sum(1 for r in results if r.status == "unknown")
    return f"checked {len(asked)} git mod(s): {updates} update(s) known, {failed} check(s) failed, {unknown} with an unknown source"


def _spawn_background_check(ctx: Any) -> str:
    from .gitupdates import release_background_lock  # noqa: PLC0415
    from .triggers import self_command  # noqa: PLC0415

    argv = [*self_command(ctx.host_home), "--quiet", "update", "--check", "--git-only", "--due-only"]
    env = {k: v for k, v in os.environ.items() if k != WRAPPER_ENV}
    env["FLOOFY_ACTOR"] = "trigger"
    try:
        _popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)  # noqa: S603
    except OSError as exc:
        release_background_lock(ctx.home)
        return f"error: cannot start the background check: {exc}"
    return "started in the background"


def _quarantine_step(ctx: Any) -> str:
    """Requirement 6.7: hand a populated quarantine to :func:`floofy_core.quarantine_heal.heal`; an empty one costs a listdir."""
    try:
        if not ctx.home.quarantine.is_dir() or not any(p.is_dir() and p.name != "requests" for p in ctx.home.quarantine.iterdir()):
            return "empty"
        from .quarantine_heal import heal  # noqa: PLC0415

        outcome = heal(ctx)
    except Exception as exc:  # noqa: BLE001 - never fails the trigger
        return f"error: {exc}"
    if outcome.get("error"):
        return f"error: {outcome['error']}"
    return f"restored {len(outcome['restored'])}, waiting {len(outcome['waiting'])}, manual {len(outcome['manual'])}, failed {len(outcome['failed'])}"
