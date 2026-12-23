# Surviving host updates

KiroCrew updates itself: the internal edition drops a fresh version directory
every hour if one is available, the public edition promotes a shadow venv or a
new desktop bundle. Either way a new **payload** appears on disk and the old one
may keep serving until the gateway restarts. FloofyCrew's job is that an update
never silently strips your mods and never leaves a broken dashboard — on either
edition, without holding the update back.

## Re-apply triggers

`floofy init` installs the triggers that run `floofy apply --if-changed` after a
new payload lands; `floofy deinit` removes them; `floofy doctor` shows their
state.

| Trigger | Where | Both editions? |
|---|---|---|
| hourly user timer | a systemd user timer at minute 55 on Linux (after the internal edition's hourly auto-update at :50), a launchd agent on macOS | yes |
| Loader `on_startup` | the Loader app re-applies the enabled patch set on every gateway start (a re-apply trigger by itself once the Loader is installed) | yes |
| `kirocrew` PATH wrapper | `~/.local/bin/kirocrew` runs `floofy apply --if-changed` and then executes the real launcher — for venv installs whose launcher moves with the version | public edition |

`apply --if-changed` compares discovery with `host-state.json` and returns in a
few milliseconds when nothing changed; a quiet hour costs one payload scan.

The timer runs the `floofy` launcher that `install.sh` wrote (`~/.local/bin/floofy`),
which picks the interpreter again on every run, so a host update that deletes
the bundled Python of an older payload does not break it. `floofy doctor` lists
an installed timer whose program is missing, or whose last run failed, as a
problem; `floofy init` rewrites the unit.

The same run also keeps the App's **update reminders** fresh — it is the one
FloofyCrew command that runs unattended, outside the gateway, with your own
credentials, so it carries the freshness work the Loader is not allowed to do
(the Loader performs no network I/O): the daily FloofyCrew release check (its
own 24 h cache, so the hourly trigger costs at most one request a day) and a
refresh of your registry sources at most once a day. Both are best-effort — an
offline desk or an expired credential never fails the trigger, the caches just
keep their previous state — a registry you have never fetched yourself is not
fetched (your first explicit `floofy registry refresh` opts in), and
`floofy config set updates.check false` switches both off together with the
release check. The App's banner ("FloofyCrew X is available…") and its mod
update rows read those caches, so they stay current even if you never open a
terminal. Mods installed from a git reference are checked the same way, with
`git ls-remote` against their repository at most every six hours
([below](#mods-installed-from-a-git-reference)); on the PATH wrapper, the run
right before a gateway starts, that check is started as a detached background
process so the gateway never waits for a remote.

## What happens when a new host version is detected

In the order the requirement lists:

1. **Reporter and anchors.** The SPA fingerprints are checked offline against
   the new payload's bundle and the Python anchors against its package — the
   compatibility-matrix shape (`spaFingerprints`, `pythonAnchors`), recorded for
   the manager page and for the Forge ([patching.md](patching.md)).
2. **Matrix.** The cached `compat.json` row for `edition × channel × hostVersion`
   is consulted: does the framework report `loader: ok` here, and what does each
   installed `mod@version` grade as — `tested`, `expected`, `broken`?
3. **Re-apply.** Revert-then-patch every payload with the enabled set:
   fingerprints that still match land; the others are reported as skips, never
   half-applied.
4. **Yeet.** Mods whose manifest (`kirocrew.version` with `strict: true`), matrix
   cell (`broken`) or own fingerprints (a miss on their own patch) do not cover
   the new version — plus anything the Loader asked to quarantine — move to
   `<host home>/floofy/quarantine/<hostver>/<id>/`, where `<hostver>` is the
   version they last worked on. Their seam parts are uninstalled, their enabled
   flag is preserved with them, and they carry the reason `Quarantined`. A
   **non-strict** mod whose range excludes the new version is *not* yeeted — its
   manifest says "load anyway with a warning", so it is loaded with the warning.
5. **Record.** The outcome is written to `hostchange-<hostver>.json` for the
   manager page and `host-state.json` is updated. The Loader publishes
   `host.version_changed` on its event bus.

The word *yeet* is borrowed from BSIPA, the Beat Saber mod loader, whose
per-version `Old <ver> Plugins/` directory solved the same problem years ago.

## Rollback

When the host is rolled back (the internal edition's rollback, an older venv
promoted again) the new current version names a quarantine directory: that set
is restored first — files back, seam parts reinstalled, flags restored — before
the ordinary re-apply. By hand: `floofy yeet --list`, `floofy yeet --restore
<hostver>`, `floofy yeet <id> --reason "…"` to park a mod yourself.

## Healing: the quarantine empties itself when the mod is fixed

A parked mod does not wait for a rollback. Every hour, right after the trigger
refreshes the registry caches, and again inside the host-change handler after
yeeting, FloofyCrew asks the registry the question `floofy update` asks for an
installed mod: is there a version of this mod graded `tested` or `expected` on
the **current** host? When the Forge has repaired the mod and published the
row, the answer is yes, and that version is installed from the registry through
the ordinary install path — enabled as it was parked, seam parts reinstalled,
patches re-applied — and the parked copy is removed. The `yeet-heal` audit row
names what came back.

What stays parked, with the reason in `floofy yeet --heal --plan`: a mod the
registry does not know (a git or path install — `floofy yeet --restore` is your
way back), one with no verdict for this host yet (the Forge has not caught up),
and one whose repaired version needs an answer the unattended path must not
give. The only consent carried forward is the yes you gave for the code kinds the
parked copy already had (the host parked it without asking, so the same kinds
coming back ask nothing again); a kind the new version grew, a
governance-altering target, a network/unlisted-file flag or an unlisted source
stop the heal and `floofy install <id>` is the way to say yes yourself.

## Every payload, not just the current one

The running gateway may serve an older payload for hours after a new one was
installed. FloofyCrew therefore patches **every** payload present, marks the
ones not serving as *dormant* in `floofy status` and `floofy verify`, and
garbage-collects the manifests and backups of payloads that no longer exist.

## Updating mods

`floofy update --check` lists what would change; `floofy update --all` moves
every registry-installed mod to the newest version the matrix knows to work on
this exact host version (`tested` beats a newer `expected`; `broken` and
out-of-range versions are never picked). While a gateway runs, installs are
staged into `pending/` and applied at the next gateway start — the manager page
says "restart to apply" — unless you pass `--now`, which installs immediately
and reloads the running Loader.

Either way the mod's `.floofy/` runtime state (its config, log and whatever the
mod keeps there — an embedded engine, checkpoints) survives the update. The new
tree is assembled under `work/<id>/` and renamed into place, so `mods/<id>/` is
never a half copy; a `--now` install moves the state across by rename as well,
whatever its size, and a hook's live socket in it keeps working. The hook keeps
running while its tree is swapped, and the Loader re-creates `mods/<id>/.floofy/`
for it by path on every config read and log line; if that lands in the instant
a rename finds the path, the bare directory it made is set aside as
`<id>.husk<N>.floofy-old` and deleted once the swap is done (a log line written
into it in that instant is dropped — it also went to the gateway log). Should an
install die mid-swap, the previous tree waits as `<id>.floofy-old` with the real
state inside, every listing skips it, and the next install of the mod finishes
the update from it. A staged install leaves the running mod and its state alone
and gives the stage a snapshot of the regular files, which the Loader moves over
`mods/<id>/` at the next boot.

### Mods installed from a git reference

A mod installed with `floofy install ssh://…[@<tag>]` or
`https://….git[@<tag>]` whose id no registry lists gets its updates from its
repository. (When a registry does list that id, the mod keeps the registry
update path it always had: `floofy update <id>` / `--all` and the App offer the
registry's version.) FloofyCrew asks the repository with **`git ls-remote` only** — no
clone for the check, your own git credentials (ssh agent, `GIT_SSH_COMMAND`,
the ssh certificate your forge issues, a credential helper), never a prompt —
and finds:

| Installed from | Offered |
|---|---|
| a tag (`@1.2.0`, `@v1.2.0`, `@<mod-id>-1.2.0`) | the newest tag with the **same prefix** whose rest is a SemVer version above the installed one. A stable install is offered stable tags only; an install that is itself a pre-release (`1.3.0-rc.1`) is offered newer pre-releases too |
| a branch (`--ref main`) or the default branch (no `@tag`) | the branch head, when its commit differs from the installed one (shown as `main@<12 hex>`) |
| a commit (`--ref <40 hex>`) | nothing: you pinned it |

The answer is cached in `floofy/cache/git-updates.json` and served to the App
like a registry update: the `↑ 1.3.0` badge, **Update** / **Update now**, the
Registry page's *Update all*, the dashboard reminder. `floofy update --check`
(or the App's *Check for updates*) asks every repository now; the hourly trigger
asks each one at most every six hours while `updates.check` is on. One
repository is asked once for all the mods it holds.

The update itself is an install: a fresh shallow clone at the new tag (or
branch head), held to the commit the check saw (a tag that moved in between is
refused), the mod id checked, `floofy validate`, the `files[]` hashes, the
disclosure, the code-part yes, the swap that keeps the old tree until the new
one is in place, the audit row. The unlisted-source line you typed for that
repository at the install is carried (`unlistedSource.how: "carried"` in the
audit row); a different repository is a new install and asks again. To go back,
`floofy update <id> --to <version>` installs that version's tag (the same works
for a registry mod, with a registry version).

A repository that does not answer — offline, an expired ssh certificate, a
renamed repository — is an **update check failed** badge with git's reason, not
an error: nothing is logged as a fault, the last good answer is kept, and the
trigger retries after an hour, then two, up to six. Nothing about the check runs
inside the gateway or delays its start.

**Installs made by an older FloofyCrew.** A git install has always recorded
its repository and tag in `mods/<id>/.floofy/source.json`, so updating
FloofyCrew is all such a host needs. A record that lacks the repository
block is rebuilt, in this order, from its `ref` text, from the newest `install`
row of `floofy/audit.jsonl` for that mod, or from a git URL in the manifest's
`links` (the tag is then matched to the installed version on the first check),
and written back once (`recoveredFrom` names the source). A mod with no record
and no registry entry shows **source unknown — reinstall once to enable
updates**; reinstalling it from its git reference records the source.

## Updating FloofyCrew itself

FloofyCrew checks for its own updates **at most once a day**: `floofy doctor`,
`floofy status`, the interactive `floofy` and the App compare the running
`floofy_core.__version__` with the newest release for your edition and channel —
the public edition reads the GitHub releases of the FloofyCrew repository, the
internal edition the `FloofyCrew` package's `RELEASE.md` on `mainline` — and show
one line only when that release's *supports* list names your running host
version:

```
update: FloofyCrew 1.2.0 is available and supports your host 0.7.0.5 (internal/beta); you run 1.1.0: `floofy self-update` — release notes: …
```

The check is a single HTTPS `GET` that sends nothing identifying beyond itself
(no query parameters, no host facts, a generic `User-Agent`; an edition adapter
with a network identity adds the same session cookie its registry uses). Its
result is cached under
`floofy/cache/self-update.json` — `{checkedAt, edition, channel, latest{version,
supports, url, sha256}, notice}` — so no command waits for it twice a day; an
unreachable endpoint is cached as `unreachable` and stays silent until the next
day, and the check never blocks a command for more than a few seconds. It is
skipped with `--offline` (a cached notice may still show) and switched off with
`floofy config set updates.check false` (`floofy config get` shows the setting;
`self-update --check` asks anyway, because then you are asking).

`floofy self-update` installs that release through the edition's installer path
with the same verification as a fresh install: it downloads the release's
`SHA256SUMS`, then `floofy.pyz` and the Loader app archive (the GitHub release
assets; the package's `dist/` blobs at the tag `v<version>` on the internal
edition), refuses anything whose digest does not match — the release notes'
own table must agree with `SHA256SUMS` too — and then **swaps the installed
zipapp atomically**: the new file is written beside the old one as
`floofy.pyz.new` and renamed over it, so the `~/.local/bin/floofy` wrapper runs
the new release from its next invocation. The CLI is not the gateway, so this
never disturbs a running one. The Loader app archive is **staged** under
`floofy/pending/self-update/` (with a marker `pending/self-update.json`) and
installed through the host App Kit — the same `kirocrew app install` path
`floofy init` uses — the next time `floofy apply` runs without a gateway (the
re-apply trigger runs it before a gateway starts and hourly), or right away with
`floofy self-update --now`. `doctor` and `status` say when a Loader app update is
staged; every step writes an `op: self-update` audit row. A release that does
not list your host is refused unless you pass `--force`; a `floofy` running from a
checkout or a package install is told to update the way it was installed
(`--target PYZ` names an installed zipapp explicitly).

In the manager App the same notice carries an **Update & restart** button
(1.1.6): it runs `self-update --now` through the App's typed route — the CLI's
own "Install FloofyCrew X over Y?" question appears in the App's modal — and,
once the Loader app is installed, asks once more and restarts the gateway
through `POST /host/restart`, which hands the restart to the host's own
`kirocrew restart` (service-aware: a systemd/launchd unit is restarted by its
service manager, a foreground gateway is stopped and a detached replacement
started and verified). The dashboard reloads when the new gateway answers. The
same red **Restart KiroCrew** button sits in the App's header, on the "staged"
line of the Mods page and in Settings, for staged installs and vanilla requests;
every restart is an `op: host-restart` audit row. The CLI keeps its stance: a
`floofy` command never restarts a live gateway by itself.

## Holding the host back — explicitly

FloofyCrew never pauses host updates on its own. `floofy hold [--duration 7d]`
exposes the host's **own** pause mechanism as an explicit, logged action (an
audit row with the duration), and `floofy hold --release` resumes. Use it when a
release breaks a mod you rely on and the Forge has not shipped the repair yet;
the matrix row for the new version tells you when it has.

## Getting back to vanilla

`floofy --vanilla` boots the host once with every mod disabled (the marker is
consumed by the next gateway start). `floofy restore --all` returns every
payload to vanilla by manifest and by sweep, even when a manifest is lost.
`floofy deinit` removes the triggers, the early shim and the Loader app and
restores every payload; `--purge` also deletes the data home.

---
Covers Requirements 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 7.6, 7.7, 9.2, 11.6.
