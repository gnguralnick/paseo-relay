"""Live, read-only Paseo state from the laptop's daemon, shared by every app that needs it.

Paseo (the coding-agent manager on the laptop) answers over its end-to-end-encrypted
relay to anyone holding its pairing link. ``node/snapshot.mjs`` makes one connection
and pulls the daemon's workspace, agent and project records plus the git status of
every nested ``.external_worktrees/<repo>`` checkout; this module runs it, keeps the
result, and turns it into the export shape the pr-review and work-dashboard apps
already read (the shape the laptop's old ``export_paseo.py`` job wrote).

One cache serves every caller. A snapshot younger than :data:`TTL_SECONDS` is
reused, and the cache's file lock means two apps asking at once make one relay
round trip, not two. A failed attempt is remembered too, so an asleep laptop costs
one attempt per TTL rather than one per page load.

The last good snapshot always stays on disk with the daemon's raw payloads inside
it, and its ``exported_at`` is the moment it was fetched -- so a caller that gets an
old one back can say exactly how old it is instead of showing an empty board.

Standard library only. The dashboard's refresh pipeline runs its ``paseo-relay``
command from the work dashboard's venv. The pairing link never passes through Python: the snapshot script is launched
under ``system/scripts/with_secrets.py``, which puts it in that child's
environment alone.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Where the shared cache lives: the last good snapshot, the last attempt's outcome,
# and the lock that serializes fetches across processes.
STATE_DIR = Path(os.environ.get("PASEO_RELAY_STATE_DIR", "data/.state/paseo-relay"))
# The env file holding PASEO_PAIRING_LINK. Read only by with_secrets.py.
SECRETS_FILE = os.environ.get(
    "PASEO_RELAY_SECRETS_FILE", "data/.secrets/paseo-relay.env"
)
# own-process: wrapper -- with_secrets.py hands the pairing link to node without Python reading it
WITH_SECRETS = os.environ.get(
    "PASEO_RELAY_WITH_SECRETS", "system/scripts/with_secrets.py"
)
# Ships inside the package, so it is found the same way from a source checkout and from an install.
NODE_DIR = Path(__file__).resolve().parent / "node"
SCRIPT = NODE_DIR / "snapshot.mjs"

# How long a snapshot (or a failed attempt) is reused before the relay is asked again.
TTL_SECONDS = int(os.environ.get("PASEO_RELAY_TTL_SECONDS", "45"))
# The whole fetch, connect included; a full snapshot normally takes 2-5 seconds.
TIMEOUT_SECONDS = int(os.environ.get("PASEO_RELAY_TIMEOUT_SECONDS", "60"))

SNAPSHOT_FILE = "snapshot.json"
ATTEMPT_FILE = "last_attempt.json"
LOCK_FILE = "fetch.lock"

# The agent status Paseo reports while an agent is mid-turn.
RUNNING = "running"

Runner = Callable[[], dict]


class RelayError(Exception):
    """The snapshot could not be fetched. The message never contains the pairing link."""


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def github_repo(remote_url: object) -> str | None:
    """``owner/repo`` of a GitHub remote URL (ssh, https or ssh:// form), else None."""
    if not isinstance(remote_url, str):
        return None
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", remote_url)
    return match.group(1) if match else None


def _installed_client_matches_pin() -> bool:
    """Whether ``node/node_modules`` holds the client version ``node/package.json`` pins."""
    try:
        pinned = json.loads((NODE_DIR / "package.json").read_text())["dependencies"][
            "@getpaseo/client"
        ]
        installed = json.loads(
            (NODE_DIR / "node_modules" / "@getpaseo" / "client" / "package.json").read_text()
        )["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return installed == pinned


def _ensure_node_modules() -> None:
    """Install the pinned client into ``node/node_modules`` when it is missing or another version.

    A bump of the pin in ``node/package.json`` reaches a machine that already has the
    old client installed, because the installed version is compared with the pin.
    """
    if _installed_client_matches_pin():
        return
    result = subprocess.run(
        ["npm", "ci", "--no-audit", "--no-fund", "--loglevel=error"],
        cwd=NODE_DIR,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise RelayError(
            f"could not install the Paseo client: {result.stderr.strip()[-300:]}"
        )


def run_snapshot_script() -> dict:
    """One relay round trip: the daemon's raw payloads. Raises :class:`RelayError`."""
    if not Path(SECRETS_FILE).exists():
        raise RelayError(f"no pairing link stored at {SECRETS_FILE}")
    _ensure_node_modules()
    command = ["python3", WITH_SECRETS, SECRETS_FILE, "--", "node", str(SCRIPT)]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        raise RelayError(f"the relay did not answer within {TIMEOUT_SECONDS}s") from exc
    if result.returncode != 0:
        # snapshot.mjs scrubs the link from its own one-line reason.
        reason = (result.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise RelayError(reason[:500])
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RelayError(
            "the snapshot script printed something other than JSON"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("workspaces"), list):
        raise RelayError("the snapshot has no workspace list")
    return payload


def normalize(payload: dict) -> dict:
    """The daemon's raw payloads, reshaped into the apps' Paseo export shape.

    Field for field this is what the laptop's ``export_paseo.py`` wrote, so both
    apps' joins keep working; the raw payloads ride along under ``raw`` and each
    workspace's own records under its ``source``.
    """
    agents = [
        e.get("agent") or {} for e in payload.get("agents") or [] if isinstance(e, dict)
    ]
    agents = [
        a
        for a in agents
        if a.get("id") and not a.get("archivedAt") and not a.get("internal")
    ]
    by_workspace: dict[str, list[dict]] = {}
    for agent in agents:
        # An agent with no workspace id belongs to no workspace; keying it under
        # None would join it to any workspace that also lacks an id.
        if agent.get("workspaceId"):
            by_workspace.setdefault(agent["workspaceId"], []).append(agent)
    nested = payload.get("nested") or {}
    project_list = (payload.get("projects") or {}).get("projects") or []
    projects = {
        p["projectId"]: p.get("projectCustomName")
        or p.get("projectDisplayName")
        or p["projectId"]
        for p in project_list
        if p.get("projectId")
    }

    workspaces = []
    for record in payload.get("workspaces") or []:
        if record.get("archivedAt") or record.get("archivingAt"):
            continue
        workspace_id = record.get("id")
        project_id = record.get("projectId")
        if project_id and project_id not in projects:
            projects[project_id] = (
                record.get("projectCustomName")
                or record.get("projectDisplayName")
                or project_id
            )
        git = record.get("gitRuntime") or {}
        members = by_workspace.get(workspace_id, [])
        checkouts = [c for c in nested.get(workspace_id) or [] if isinstance(c, dict)]
        extra = {
            c["name"]: c["status"]["currentBranch"]
            for c in checkouts
            if c.get("name") and (c.get("status") or {}).get("currentBranch")
        }
        repos: list[str] = []
        for url in [
            git.get("remoteUrl"),
            *((c.get("status") or {}).get("remoteUrl") for c in checkouts),
        ]:
            repo = github_repo(url)
            if repo and repo not in repos:
                repos.append(repo)
        # diffStat is the workspace's change against its base, uncommitted work
        # included -- the same count the old exporter took. Paseo leaves it null
        # for a checkout with no changes, so null only means "unknown" when there
        # is no git runtime at all.
        diff = record.get("diffStat")
        if isinstance(diff, dict):
            lines = int(diff.get("additions") or 0) + int(diff.get("deletions") or 0)
            has_changes: bool | None = lines > 0
        elif git:
            lines, has_changes = 0, False
        else:
            lines, has_changes = None, None
        user_times = [
            a["lastUserMessageAt"] for a in members if a.get("lastUserMessageAt")
        ]
        activity = [
            t
            for t in [record.get("activityAt"), *(a.get("updatedAt") for a in members)]
            if t
        ]
        created = sorted(a["createdAt"] for a in members if a.get("createdAt"))
        workspaces.append(
            {
                "object_id": workspace_id,
                "project_id": project_id,
                "description": record.get("title") or record.get("name"),
                "created_at": created[0] if created else record.get("statusEnteredAt"),
                "environment_id": record.get("workspaceDirectory"),
                "current_branch": git.get("currentBranch")
                or ((record.get("project") or {}).get("checkout") or {}).get(
                    "currentBranch"
                ),
                "requested_branch_name": None,
                "source_branch": None,
                "extra_branches": extra,
                "repos": repos,
                "last_commit_at": None,
                "last_user_message_at": max(user_times) if user_times else None,
                "last_message_at": max(activity)
                if activity
                else record.get("statusEnteredAt"),
                "has_changes": has_changes,
                "diff_files": None,
                "diff_lines": lines,
                "diff_status": None,
                "setup_status": None,
                "status": record.get("status"),
                "pull_request": (record.get("githubRuntime") or {}).get("pullRequest"),
                "source": {
                    "via": "paseo relay",
                    "record": record,
                    "agents": [{"record": a} for a in members],
                    "nested_checkouts": checkouts,
                },
            }
        )
    return {
        "source": "paseo",
        "via": "relay",
        "exported_at": payload.get("fetched_at") or _iso(time.time()),
        "server_id": payload.get("server_id")
        or (payload.get("server_info") or {}).get("serverId"),
        "workspaces": workspaces,
        "projects": [
            {"object_id": pid, "name": name} for pid, name in projects.items()
        ],
        "tasks": [
            {
                "object_id": a["id"],
                "ws_id": a.get("workspaceId"),
                "title": a.get("title"),
                "first_prompt": None,
                "created_at": a.get("createdAt"),
                "status": a.get("status"),
                "archived_at": a.get("archivedAt"),
            }
            for a in agents
        ],
        "raw": {
            "server_info": payload.get("server_info"),
            "projects": payload.get("projects"),
            "workspaces": {"records": payload.get("workspaces") or []},
            "agents": [{"record": a} for a in agents],
            "nested_checkouts": nested,
        },
    }


def is_working(agent: dict) -> bool:
    """Whether Paseo says this agent is mid-turn right now, not waiting on the user.

    An agent blocked on a question or a permission prompt still reports
    ``running``, but nothing is changing until someone answers it.
    """
    return (
        agent.get("status") == RUNNING
        and not agent.get("pendingPermissions")
        and not agent.get("requiresAttention")
        and not agent.get("archivedAt")
    )


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def cached(state_dir: Path | None = None) -> dict | None:
    """The last good export on disk, without touching the relay."""
    export = _read_json((state_dir or STATE_DIR) / SNAPSHOT_FILE)
    return export if export and export.get("source") == "paseo" else None


def snapshot(
    max_age_seconds: float | None = None,
    now: float | None = None,
    runner: Runner | None = None,
    state_dir: Path | None = None,
) -> dict:
    """The newest Paseo export, refetched over the relay at most once per TTL.

    Never raises. Returns ``{"export", "ok", "error", "attempted_at"}``: ``export``
    is the last good export (``None`` only if there has never been one), ``ok``
    whether the most recent attempt succeeded, ``error`` its reason if not.
    """
    ttl = TTL_SECONDS if max_age_seconds is None else max_age_seconds
    state = state_dir or STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    with open(state / LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = time.time() if now is None else now
        attempt: dict[str, Any] = _read_json(state / ATTEMPT_FILE) or {}
        last = attempt.get("attempted_at_epoch")
        if not isinstance(last, (int, float)) or not 0 <= current - last < ttl:
            started = time.monotonic()
            try:
                export = normalize((runner or run_snapshot_script)())
                _write_json(state / SNAPSHOT_FILE, export)
            except (
                RelayError,
                OSError,
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                attempt = {"ok": False, "error": str(exc) or type(exc).__name__}
            else:
                attempt = {
                    "ok": True,
                    "error": None,
                    "workspaces": len(export["workspaces"]),
                }
            attempt.update(
                attempted_at_epoch=current,
                attempted_at=_iso(current),
                duration_seconds=round(time.monotonic() - started, 2),
            )
            _write_json(state / ATTEMPT_FILE, attempt)
        return {
            "export": cached(state),
            "ok": bool(attempt.get("ok")),
            "error": attempt.get("error"),
            "attempted_at": attempt.get("attempted_at"),
        }


def age_seconds(export: dict | None, now: float | None = None) -> int | None:
    """How old an export is, by when it was fetched; None if unknown."""
    stamp = _parse_time((export or {}).get("exported_at"))
    if stamp is None:
        return None
    return max(0, int((time.time() if now is None else now) - stamp.timestamp()))


ACTIONS_SCRIPT = NODE_DIR / "actions.mjs"
ACTION_TIMEOUT_SECONDS = 90


def run_action(request: dict, timeout: int = ACTION_TIMEOUT_SECONDS) -> dict:
    """Perform one write on the laptop's Paseo (see ``node/actions.mjs``). Raises :class:`RelayError`.

    The only writes this lib makes, and only on an explicit click: work-list's
    ``{"op": "archive", "workspaceId": ...}``, ``{"op": "rename", "workspaceId": ..., "title": ...}``
    and ``{"op": "start", ...}``, and
    pr-review's ``{"op": "agent", "workspaceId": ..., "cwd": ..., "prompt": ...}``.
    The same script also answers three reads: ``options``, ``activity`` and
    ``recheck`` (re-read checkouts' git state, which the daemon otherwise caches).
    """
    if not Path(SECRETS_FILE).exists():
        raise RelayError(f"no pairing link stored at {SECRETS_FILE}")
    _ensure_node_modules()
    command = ["python3", WITH_SECRETS, SECRETS_FILE, "--", "node", str(ACTIONS_SCRIPT)]
    try:
        result = subprocess.run(
            command,
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RelayError(f"Paseo did not answer within {timeout}s") from exc
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise RelayError(reason[:500])
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RelayError("the action script printed something other than JSON") from exc


# --- where a new workspace for a PR is made ---
#
# Every new workspace is an mngr workspace: a checkout of the tracked project, with the
# other repos it works on (the template) as nested checkouts under ``.external_worktrees/``
# that follow the workspace's branch name. So an mngr PR is checked out as itself, and
# a PR in another repo gets a new mngr branch named after the PR's branch -- its nested
# checkout of that repo then lands on the PR's branch. Used by work-list (Start in Paseo)
# and pr-review (Fix conflicts in a new workspace), so the two always agree.

# The repo every new workspace checks out; PASEO_RELAY_TRACKED_REPO overrides it.
TRACKED_REPO = os.environ.get("PASEO_RELAY_TRACKED_REPO", "imbue-ai/mngr-internal").lower()
TRACKED_PROJECT_KEY = f"remote:github.com/{TRACKED_REPO}"
NESTED_DIR = ".external_worktrees"


def tracked_project(export: dict) -> dict | None:
    """The laptop's tracked (mngr) project as ``{"id", "name", "root"}``, or None."""
    records = ((export.get("raw") or {}).get("projects") or {}).get("projects") or []
    for record in records:
        if record.get("projectKey") == TRACKED_PROJECT_KEY and record.get("projectId"):
            return {"id": record["projectId"], "name": record.get("projectDisplayName"),
                    "root": record.get("projectRootPath")}
    return None


def workspace_start_for_pr(repo: str, number: int, branch: str | None) -> dict | None:
    """How a new workspace for PR ``repo#number`` (head ``branch``) is made.

    ``{"mode": "checkout-pr", "prNumber": n}`` for an mngr PR; for a PR in another repo,
    ``{"mode": "branch-off", "branch": <its branch>, "base": "origin/main", "nested": <repo
    name>}`` -- ``nested`` names the checkout under ``.external_worktrees/`` that holds the
    PR's repo. None for another repo's PR whose branch is unknown.
    """
    if repo.lower() == TRACKED_REPO:
        return {"mode": "checkout-pr", "prNumber": int(number)}
    if not branch:
        return None
    return {"mode": "branch-off", "branch": branch, "base": "origin/main", "nested": repo.split("/", 1)[1]}


def workspace_start_for_prs(prs: list[dict]) -> dict | None:
    """The workspace start for a piece of work with these PRs (``repo``, ``number``,
    ``branch``, ``updated``): its newest mngr PR checked out, else a branch named after
    its newest other PR; None with no PRs."""
    newest = sorted(prs, key=lambda p: p.get("updated") or "", reverse=True)
    own = next((p for p in newest if str(p.get("repo", "")).lower() == TRACKED_REPO), None)
    for pr in ([own] if own else newest):
        start = workspace_start_for_pr(pr["repo"], pr["number"], pr.get("branch"))
        if start:
            return start
    return None


def agent_activity(agent_ids: list[str], limit: int = 40, act: ActionRunner | None = None) -> dict[str, dict]:
    """Each agent's latest timeline, boiled down (``agentActivity`` in ``node/actions.mjs``).

    Per agent: ``version`` (raised when what is read out changes), ``status``, ``last_turn``,
    ``last_text`` (its last turn's final message, tail),
    ``last_at``, ``question`` (set when its newest entry is a question put to the user),
    ``reviewing`` (its last few tool calls are code-guardian review passes) and the last
    ``entries``; or ``{"error": ...}`` when that one agent could not be read.
    Read-only, one relay connection for all of them. Raises :class:`RelayError`.
    """
    if not agent_ids:
        return {}
    answer = (act or run_action)({"op": "activity", "agentIds": list(agent_ids), "limit": limit})
    agents = answer.get("agents") if isinstance(answer, dict) else None
    if not isinstance(agents, dict):
        raise RelayError("the laptop's answer has no agents")
    return agents


def invalidate_cache(state_dir: Path | None = None) -> None:
    """Forget the last attempt so the next :func:`snapshot` fetches fresh (after a write)."""
    path = (state_dir or STATE_DIR) / ATTEMPT_FILE
    path.unlink(missing_ok=True)


# --- the model / effort / permission choices an agent can be started with ---

OPTIONS_FILE = "agent_options.json"
# Its own lock, so a slow options fetch never holds up a snapshot.
OPTIONS_LOCK_FILE = "options.lock"
# The laptop's model and mode lists change only when Paseo or Claude Code updates.
OPTIONS_TTL_SECONDS = int(os.environ.get("PASEO_RELAY_OPTIONS_TTL_SECONDS", str(6 * 3600)))
# What an agent setting may look like: Paseo's ids are short and plain
# (``claude-opus-5-5``, ``opus[1m]``, ``xhigh``, ``bypassPermissions``).
_SETTING_RE = re.compile(r"^[A-Za-z0-9._\[\]-]{1,80}$")
# A choice's keys, in the names actions.mjs takes.
CHOICE_KEYS = ("model", "thinkingOptionId", "modeId")

ActionRunner = Callable[[dict], dict]


def _shape_options(raw: dict) -> dict:
    """The laptop's model and mode lists, trimmed to what a picker shows."""
    models = []
    for m in raw.get("models") or []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        thinking = [
            {"id": t["id"], "label": t.get("label") or t["id"]}
            for t in m.get("thinkingOptions") or []
            if isinstance(t, dict) and t.get("id")
        ]
        models.append(
            {
                "id": m["id"],
                "label": m.get("label") or m["id"],
                "description": m.get("description"),
                "is_default": bool(m.get("isDefault")),
                "thinking": thinking,
                "default_thinking": m.get("defaultThinkingOptionId"),
            }
        )
    modes = [
        {"id": m["id"], "label": m.get("label") or m["id"], "description": m.get("description")}
        for m in raw.get("modes") or []
        if isinstance(m, dict) and m.get("id")
    ]
    return {"models": models, "modes": modes}


def agent_options(
    provider: str = "claude",
    now: float | None = None,
    act: ActionRunner | None = None,
    state_dir: Path | None = None,
) -> dict:
    """The models (each with its effort levels) and permission modes Paseo offers.

    Asked of the laptop at most once per :data:`OPTIONS_TTL_SECONDS`, and kept on
    disk with the laptop's raw answer, so a picker still fills when the laptop is
    asleep. Never raises. Returns ``{"models", "modes", "fetched_at", "relay_ok",
    "relay_error"}`` (named like :func:`snapshot`'s report, and not ``ok`` /
    ``error``, which the apps' pages read as a failed request); the lists are
    empty only if the laptop has never answered.
    """
    state = state_dir or STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    path = state / OPTIONS_FILE
    current = time.time() if now is None else now
    with open(state / OPTIONS_LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = _read_json(path) or {}
        fetched = saved.get("fetched_at_epoch")
        fresh = isinstance(fetched, (int, float)) and 0 <= current - fetched < OPTIONS_TTL_SECONDS
        usable = saved.get("provider") == provider
        failed = saved.get("failed_at_epoch")
        if usable and (fresh or (isinstance(failed, (int, float)) and 0 <= current - failed < TTL_SECONDS)):
            # Fresh, or the laptop failed to answer moments ago: no new round trip.
            return {
                **_shape_options(saved.get("raw") or {}),
                "fetched_at": saved.get("fetched_at"),
                "relay_ok": fresh,
                "relay_error": None if fresh else saved.get("error"),
            }
        try:
            raw = (act or run_action)({"op": "options", "provider": provider})
            if not isinstance(raw, dict) or not isinstance(raw.get("models"), list):
                raise RelayError("the laptop's answer has no model list")
        except (RelayError, OSError) as exc:
            # Keep the last good lists, and note the failure so the next minute of
            # pickers doesn't each wait on an unreachable laptop.
            error = str(exc) or type(exc).__name__
            kept = saved if usable else {"provider": provider}
            _write_json(path, {**kept, "failed_at_epoch": current, "error": error})
            return {
                **_shape_options(kept.get("raw") or {}),
                "fetched_at": kept.get("fetched_at"),
                "relay_ok": False,
                "relay_error": error,
            }
        _write_json(path, {"provider": provider, "fetched_at_epoch": current, "fetched_at": _iso(current), "raw": raw})
        return {**_shape_options(raw), "fetched_at": _iso(current), "relay_ok": True, "relay_error": None}


def clean_choice(choice: object) -> dict:
    """The model / effort / permission settings in ``choice`` that look like Paseo ids.

    Anything else (a missing key, an empty string, junk) is left out, so Paseo's
    own default applies to it.
    """
    if not isinstance(choice, dict):
        return {}
    return {k: choice[k] for k in CHOICE_KEYS if isinstance(choice.get(k), str) and _SETTING_RE.match(choice[k])}


def load_choice(path: Path) -> dict:
    """The settings last picked, as saved by :func:`save_choice` (empty if none)."""
    return clean_choice(_read_json(path))


def save_choice(path: Path, choice: object) -> dict:
    """Remember ``choice`` as the settings to offer next time; returns what was kept.

    A choice with nothing usable in it (a start made while the laptop's lists were
    unknown, so no picker was shown) is no pick, and leaves the last one in place.
    """
    kept = clean_choice(choice)
    if kept:
        _write_json(path, kept)
    return kept
