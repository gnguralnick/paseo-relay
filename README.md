# paseo-relay

Live, read-only Paseo state from the laptop's daemon, shared by the `pr-review`,
`work-list` and `work-dashboard` apps of an Imbue Studio workspace.

It is a library for those apps, not an app of its own. An app depends on it by tag:

```toml
[project]
dependencies = ["paseo-relay"]

[tool.uv.sources]
paseo-relay = { git = "https://github.com/gnguralnick/paseo-relay", tag = "v0.1.0" }
```

It expects to run from an Imbue Studio workspace's repo root: it reads the pairing
link through `system/scripts/with_secrets.py` and keeps its cache under `data/`.
It needs `node` and `npm` on the PATH.

Paseo (the coding-agent manager on the laptop) answers over its end-to-end-encrypted
relay to anyone holding its pairing link. `src/paseo_relay/node/snapshot.mjs` connects once and pulls:

- every workspace (`fetchWorkspaces`): branch, remote, ahead/behind, `diffStat`,
  Paseo's own `status` (`running` / `needs_input` / `attention` / `done`) and the
  GitHub PR it sees;
- every agent (`fetchAgents`): workspace, `status`, `pendingPermissions`,
  `requiresAttention`, `lastUserMessageAt`, title, labels;
- the project list (`listProjects`) and the daemon's `server_info`;
- each workspace's nested `.external_worktrees/<repo>` checkouts (`listDirectory`,
  then `getCheckoutStatus` per entry). The workspace record only describes the
  primary checkout, and a PR can be opened from a nested one. An entry counts only
  when the daemon reports it as its own repo root, so a plain subdirectory never
  invents a branch.

The snapshot issues only read RPCs. The one write path is `run_action`
(`src/paseo_relay/node/actions.mjs`), called only on an explicit click: work-list archives a
workspace or starts a new one with an agent in it, and pr-review starts an agent in
an existing workspace (its "Fix conflicts in Paseo" action).

## Using it

```python
import paseo_relay

result = paseo_relay.snapshot()  # never raises
result["export"]        # the last good export (None only if there never was one)
result["ok"]            # did the most recent relay attempt succeed?
result["error"]         # its one-line reason if not
paseo_relay.age_seconds(result["export"])  # how old the export is
paseo_relay.is_working(agent_record)       # Paseo says mid-turn and not waiting on the user
paseo_relay.agent_activity(agent_ids)      # each agent's latest timeline, boiled down (raises RelayError)
```

From the shell (the dashboard's refresh pipeline, from the work dashboard's venv,
which declares this package):

```bash
system/apps/work_dashboard/.venv/bin/paseo-relay export <path>
```

writes the export to `<path>` whenever the shared cache has one newer than what is
there, and exits 0 only if the latest relay attempt succeeded.

The export keeps the shape the laptop's old `export_paseo.py` job wrote (`source`,
`exported_at`, `server_id`, `workspaces[]` with `current_branch`, `extra_branches`,
`repos`, `has_changes`, `diff_lines`, `last_user_message_at`, ..., `projects`,
`tasks`), so both apps' joins carried over unchanged. Differences from the old
export: `diff_files`, `last_commit_at`, `source_branch` and `requested_branch_name`
are null (the daemon does not report them and nothing on either board reads them);
`created_at` is the workspace's earliest agent; `raw` holds the daemon's own payloads
(`agents[].record` is the daemon's agent snapshot, whose status field is `status`,
not the on-disk `lastStatus`); each workspace also carries Paseo's `status` and
`pull_request`.

## Starting agents: model, effort and permissions

`run_action` starts agents (`op: start` for a new workspace, `op: agent` in an
existing one). Both take `model`, `thinkingOptionId` (effort) and `modeId`
(permissions); a setting left out gets Paseo's own default.

```python
paseo_relay.agent_options()       # models (each with its effort levels) and modes; never raises
paseo_relay.load_choice(path)     # the settings last picked, saved by an app in its own data dir
paseo_relay.save_choice(path, c)  # keep only well-formed settings, return them
```

`agent_options` asks the laptop (`op: options`) at most every six hours and keeps
its raw answer in `agent_options.json` in the cache dir below, so a picker still
fills while the laptop is asleep.

## Cache and raw data

Everything lives in `data/.state/paseo-relay/` (`PASEO_RELAY_STATE_DIR`):

- `snapshot.json` -- the last good export, with the daemon's raw payloads under
  `raw` and each workspace's own records under its `source`. Its `exported_at` is
  when it was fetched, so a stale copy reports its true age.
- `last_attempt.json` -- when the relay was last asked and whether it answered.
- `fetch.lock` -- a file lock, so two apps asking at once make one round trip.

A snapshot (or a failed attempt) is reused for `PASEO_RELAY_TTL_SECONDS` (45s), so
pr-review's once-a-minute polling and the dashboard's refresh share one fetch, and an
asleep laptop costs one attempt per TTL. A failed attempt never replaces the last
good snapshot. A full fetch takes about 4 seconds (34 workspaces, 89 agents).

## The pairing link

`data/.secrets/paseo-relay.env` holds `PASEO_PAIRING_LINK`
(`PASEO_RELAY_SECRETS_FILE` overrides the path). Python never reads it: the snapshot
script runs under `system/scripts/with_secrets.py`, which puts the variable in that
child's environment alone, and the script scrubs the link from any error it prints.
Paths are relative to the repo root, which is every caller's working directory.

## The Paseo client

`src/paseo_relay/node/package.json` pins `@getpaseo/client` and `@getpaseo/protocol` to `0.20.3`
(exact, with `package-lock.json`). The first fetch on a machine without
`src/paseo_relay/node/node_modules` runs `npm ci` there (never packaged; an install or upgrade of this package drops it, and the next fetch installs it again). The script
uses the client's `internal/daemon-client` export: the package's public
`createPaseoClient` cannot reach `getCheckoutStatus` or `listDirectory`, which the
nested-checkout probe needs. That export is unsupported upstream, hence the exact pin;
bump it deliberately and rerun the tests and a live fetch.
