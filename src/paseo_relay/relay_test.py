"""Tests for the shared Paseo relay fetcher.

The relay round trip is injected as a fake runner returning the daemon's raw
payloads (the shapes recorded from the real daemon, trimmed), so nothing here asks
the real laptop. The snapshot script itself is exercised for real against a
pairing link whose relay host does not exist: that is the failure path, and it
must come back as a one-line reason that never repeats the link.
"""

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import paseo_relay
from paseo_relay import __main__ as cli

_NOW = datetime(2026, 10, 5, 19, 0, tzinfo=timezone.utc)


def _agent(agent_id: str, workspace: str, **over) -> dict:
    record = {
        "id": agent_id,
        "workspaceId": workspace,
        "title": f"agent {agent_id}",
        "provider": "claude",
        "status": "idle",
        "createdAt": "2026-10-01T00:00:00Z",
        "updatedAt": "2026-10-05T18:00:00Z",
        "lastUserMessageAt": None,
        "pendingPermissions": [],
        "requiresAttention": False,
        "archivedAt": None,
    }
    record.update(over)
    return {"agent": record, "project": None}


def _workspace(wid: str, branch: str | None = "b", **over) -> dict:
    record = {
        "id": wid,
        "projectId": "prj_1",
        "projectDisplayName": "mngr",
        "title": f"ws {wid}",
        "name": wid,
        "workspaceDirectory": f"/Users/me/wt/{wid}",
        "status": "done",
        "statusEnteredAt": "2026-10-02T00:00:00Z",
        "activityAt": None,
        "diffStat": None,
        "gitRuntime": {
            "currentBranch": branch,
            "remoteUrl": "git@github.com:imbue-ai/mngr-internal.git",
        },
        "githubRuntime": {"pullRequest": None},
    }
    record.update(over)
    return record


def _checkout(wid: str, name: str, branch: str | None, remote: str | None) -> dict:
    path = f"/Users/me/wt/{wid}/.external_worktrees/{name}"
    return {
        "name": name,
        "path": path,
        "status": {
            "isGit": True,
            "repoRoot": path,
            "currentBranch": branch,
            "remoteUrl": remote,
        },
    }


def _payload(
    age: timedelta = timedelta(seconds=5),
    workspaces=(),
    agents=(),
    nested=None,
    projects=None,
) -> dict:
    return {
        "server_id": "srv_abc",
        "fetched_at": (_NOW - age).isoformat(),
        "server_info": {"serverId": "srv_abc"},
        "projects": {
            "projects": projects
            if projects is not None
            else [
                {
                    "projectId": "prj_1",
                    "projectDisplayName": "mngr",
                    "projectCustomName": None,
                }
            ]
        },
        "workspaces": list(workspaces),
        "agents": list(agents),
        "nested": nested or {},
    }


class FakeRelay:
    def __init__(self, payload: dict | None = None, error: str | None = None) -> None:
        self.payload, self.error, self.calls = payload, error, 0

    def __call__(self) -> dict:
        self.calls += 1
        if self.error:
            raise paseo_relay.RelayError(self.error)
        assert self.payload is not None, "a FakeRelay without an error needs a payload"
        return self.payload


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own cache dir and cwd, so nothing touches the live one."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paseo_relay, "STATE_DIR", tmp_path / "relay")
    return tmp_path / "relay"


def _snap(relay: FakeRelay, at: datetime = _NOW) -> dict:
    return paseo_relay.snapshot(runner=relay, now=at.timestamp())


# --- normalize: the daemon's payloads in the apps' export shape ---


def test_a_workspace_carries_every_branch_and_repo_it_has_checked_out() -> None:
    """Nested checkouts add branches and repos; a repo seen twice is listed once."""
    export = paseo_relay.normalize(
        _payload(
            workspaces=[_workspace("w1", "gabriel/x")],
            nested={
                "w1": [
                    _checkout(
                        "w1",
                        "default-workspace-template",
                        "gabriel/x-dwt",
                        "https://github.com/imbue-ai/default-workspace-template",
                    ),
                    _checkout(
                        "w1",
                        "mngr-copy",
                        "gabriel/x",
                        "git@github.com:imbue-ai/mngr-internal.git",
                    ),
                    _checkout("w1", "local-only", "scratch", "/Users/me/bare.git"),
                ]
            },
        )
    )
    (workspace,) = export["workspaces"]
    assert workspace["current_branch"] == "gabriel/x"
    assert workspace["extra_branches"] == {
        "default-workspace-template": "gabriel/x-dwt",
        "mngr-copy": "gabriel/x",
        "local-only": "scratch",
    }
    assert workspace["repos"] == [
        "imbue-ai/mngr-internal",
        "imbue-ai/default-workspace-template",
    ]
    assert workspace["environment_id"] == "/Users/me/wt/w1"
    assert (
        workspace["source"]["nested_checkouts"][0]["name"]
        == "default-workspace-template"
    )


@pytest.mark.parametrize(
    ("diff_stat", "git", "expected"),
    [
        ({"additions": 30, "deletions": 14}, True, (True, 44)),
        (None, True, (False, 0)),
        ({"additions": 0, "deletions": 0}, True, (False, 0)),
        (None, False, (None, None)),
    ],
    ids=["changed", "no-diff", "zero-diff", "no-git"],
)
def test_diff_size_drives_designing_versus_building(
    diff_stat: dict | None, git: bool, expected: tuple
) -> None:
    """Paseo leaves diffStat null for a clean checkout; only no git at all is unknown."""
    record = _workspace(
        "w1", diffStat=diff_stat, gitRuntime={"currentBranch": "b"} if git else None
    )
    (workspace,) = paseo_relay.normalize(_payload(workspaces=[record]))["workspaces"]
    assert (workspace["has_changes"], workspace["diff_lines"]) == expected


def test_recency_and_creation_come_from_the_workspaces_own_agents() -> None:
    export = paseo_relay.normalize(
        _payload(
            workspaces=[_workspace("w1"), _workspace("w2")],
            agents=[
                _agent(
                    "a1",
                    "w1",
                    lastUserMessageAt="2026-10-05T10:00:00Z",
                    createdAt="2026-09-01T00:00:00Z",
                ),
                _agent(
                    "a2",
                    "w1",
                    lastUserMessageAt="2026-10-05T12:00:00Z",
                    updatedAt="2026-10-05T18:30:00Z",
                ),
                _agent("a3", "w2", lastUserMessageAt="2026-10-05T23:00:00Z"),
                _agent(
                    "gone",
                    "w1",
                    lastUserMessageAt="2026-10-06T00:00:00Z",
                    archivedAt="2026-10-05T00:00:00Z",
                ),
            ],
        )
    )
    w1 = export["workspaces"][0]
    assert w1["last_user_message_at"] == "2026-10-05T12:00:00Z"
    assert w1["last_message_at"] == "2026-10-05T18:30:00Z"
    assert w1["created_at"] == "2026-09-01T00:00:00Z"
    assert [a["record"]["id"] for a in w1["source"]["agents"]] == ["a1", "a2"]
    assert {t["object_id"] for t in export["tasks"]} == {"a1", "a2", "a3"}


def test_a_workspace_with_no_agents_falls_back_to_its_status_time() -> None:
    (workspace,) = paseo_relay.normalize(_payload(workspaces=[_workspace("w1")]))[
        "workspaces"
    ]
    assert workspace["last_user_message_at"] is None
    assert (
        workspace["created_at"]
        == workspace["last_message_at"]
        == "2026-10-02T00:00:00Z"
    )


def test_archived_workspaces_are_left_out() -> None:
    export = paseo_relay.normalize(
        _payload(
            workspaces=[
                _workspace("w1"),
                _workspace("w2", archivedAt="2026-10-01T00:00:00Z"),
                _workspace("w3", archivingAt="x"),
            ]
        )
    )
    assert [w["object_id"] for w in export["workspaces"]] == ["w1"]


def test_the_export_names_its_server_projects_and_keeps_the_raw_payloads() -> None:
    payload = _payload(
        workspaces=[
            _workspace("w1"),
            _workspace("w2", projectId="prj_2", projectDisplayName="offload"),
        ],
        agents=[_agent("a1", "w1")],
        projects=[
            {
                "projectId": "prj_1",
                "projectDisplayName": "mngr",
                "projectCustomName": "mngr (mine)",
            }
        ],
    )
    export = paseo_relay.normalize(payload)
    assert export["source"] == "paseo" and export["server_id"] == "srv_abc"
    assert export["exported_at"] == payload["fetched_at"]
    assert export["projects"] == [
        {"object_id": "prj_1", "name": "mngr (mine)"},
        {"object_id": "prj_2", "name": "offload"},
    ]
    assert export["raw"]["workspaces"]["records"] == payload["workspaces"]
    assert export["raw"]["agents"] == [{"record": payload["agents"][0]["agent"]}]


@pytest.mark.parametrize(
    ("over", "working"),
    [
        ({"status": "running"}, True),
        ({"status": "idle"}, False),
        (
            {
                "status": "running",
                "pendingPermissions": [{"id": "p", "kind": "question"}],
            },
            False,
        ),
        ({"status": "running", "requiresAttention": True}, False),
        ({"status": "running", "archivedAt": "2026-10-05T00:00:00Z"}, False),
    ],
    ids=["running", "idle", "blocked-on-a-question", "needs-attention", "archived"],
)
def test_working_means_mid_turn_and_not_waiting_on_the_user(
    over: dict, working: bool
) -> None:
    assert paseo_relay.is_working(_agent("a", "w", **over)["agent"]) is working


# --- the shared cache ---


def test_a_snapshot_is_reused_within_the_ttl_and_refetched_after() -> None:
    relay = FakeRelay(_payload(workspaces=[_workspace("w1")]))
    first = _snap(relay)
    _snap(relay, _NOW + timedelta(seconds=paseo_relay.TTL_SECONDS - 1))
    assert relay.calls == 1
    assert first["ok"] is True and first["export"]["workspaces"][0]["object_id"] == "w1"
    _snap(relay, _NOW + timedelta(seconds=paseo_relay.TTL_SECONDS))
    assert relay.calls == 2


def test_a_failed_attempt_keeps_the_last_good_snapshot_and_says_why(
    state: Path,
) -> None:
    _snap(FakeRelay(_payload(workspaces=[_workspace("w1")])))
    later = _NOW + timedelta(minutes=10)
    result = _snap(
        FakeRelay(error="could not reach the daemon through the relay"), later
    )
    assert result["ok"] is False and "relay" in result["error"]
    assert [w["object_id"] for w in result["export"]["workspaces"]] == ["w1"], (
        "never an empty board"
    )
    assert paseo_relay.age_seconds(result["export"], later.timestamp()) == 10 * 60 + 5
    assert json.loads((state / paseo_relay.ATTEMPT_FILE).read_text())["ok"] is False


def test_a_failed_attempt_is_not_retried_within_the_ttl() -> None:
    """An asleep laptop costs one attempt per TTL, not one per page load."""
    relay = FakeRelay(error="asleep")
    _snap(relay)
    second = _snap(relay, _NOW + timedelta(seconds=1))
    assert relay.calls == 1 and second["ok"] is False and second["error"] == "asleep"
    assert second["export"] is None


def test_a_malformed_payload_is_a_failed_attempt_not_a_crash() -> None:
    result = _snap(
        FakeRelay({"workspaces": [{"id": "w1", "gitRuntime": "not a dict"}]})
    )
    assert result["ok"] is False and result["export"] is None


def test_callers_asking_at_once_share_one_round_trip() -> None:
    """The file lock serializes fetches; whoever waits finds the fresh snapshot."""
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow() -> dict:
        calls.append(1)
        started.set()
        release.wait(5)
        return _payload(workspaces=[_workspace("w1")])

    results: list[dict] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(paseo_relay.snapshot(runner=slow))
        )
        for _ in range(3)
    ]
    threads[0].start()
    started.wait(5)
    for thread in threads[1:]:
        thread.start()
    release.set()
    for thread in threads:
        thread.join(10)
    assert len(calls) == 1
    assert [r["ok"] for r in results] == [True, True, True]


# --- paseo-relay export ---


def test_export_writes_a_newer_snapshot_and_reports_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        paseo_relay,
        "run_snapshot_script",
        FakeRelay(_payload(workspaces=[_workspace("w1")])),
    )
    out = tmp_path / "raw" / "paseo_export.json"
    assert cli.main(["export", str(out)]) == 0
    assert json.loads(out.read_text())["workspaces"][0]["object_id"] == "w1"


def test_export_fails_but_keeps_a_newer_copy_already_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed relay never overwrites a fresher export with an older cached one."""
    monkeypatch.setattr(
        paseo_relay, "run_snapshot_script", FakeRelay(_payload(age=timedelta(days=1)))
    )
    paseo_relay.snapshot()
    monkeypatch.setattr(paseo_relay, "TTL_SECONDS", 0)
    monkeypatch.setattr(paseo_relay, "run_snapshot_script", FakeRelay(error="asleep"))
    out = tmp_path / "paseo_export.json"
    newer = {
        "source": "paseo",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "workspaces": [],
    }
    out.write_text(json.dumps(newer))
    assert cli.main(["export", str(out)]) == 1
    assert json.loads(out.read_text()) == newer


def test_export_rejects_a_bad_invocation() -> None:
    assert cli.main(["dump"]) == 2


# --- the snapshot script, against a relay that is not there ---


def test_a_missing_pairing_link_fails_before_installing_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(paseo_relay, "SECRETS_FILE", "no/such/paseo-relay.env")
    with pytest.raises(paseo_relay.RelayError, match="no pairing link stored"):
        paseo_relay.run_snapshot_script()


_FAKE_WITH_SECRETS = """
import base64, json, os, sys
offer = {"v": 2, "serverId": "srv_fake", "daemonPublicKeyB64": base64.b64encode(b"k" * 32).decode(),
         "relay": {"endpoint": "relay.no-such-host.invalid:443", "useTls": True}}
link = "https://app.paseo.sh/#offer=" + base64.urlsafe_b64encode(json.dumps(offer).encode()).decode().rstrip("=")
open(os.environ["FAKE_LINK_OUT"], "w").write(link)
cmd = sys.argv[sys.argv.index("--") + 1:]
os.execvpe(cmd[0], cmd, {**os.environ, "PASEO_PAIRING_LINK": link})
"""


@pytest.mark.skipif(
    not (paseo_relay.NODE_DIR / "node_modules").is_dir(),
    reason="the pinned Paseo client is not installed",
)
def test_an_unreachable_relay_is_a_one_line_reason_that_never_repeats_the_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real script, a link to a host that does not exist: it fails, and scrubs."""
    wrapper = tmp_path / "with_secrets.py"
    wrapper.write_text(_FAKE_WITH_SECRETS)
    link_file = tmp_path / "link.txt"
    monkeypatch.setenv("FAKE_LINK_OUT", str(link_file))
    monkeypatch.setattr(paseo_relay, "WITH_SECRETS", str(wrapper))
    monkeypatch.setattr(paseo_relay, "SECRETS_FILE", str(wrapper))
    with pytest.raises(paseo_relay.RelayError) as raised:
        paseo_relay.run_snapshot_script()
    message = str(raised.value)
    assert "could not reach the daemon through the relay" in message
    link = link_file.read_text()
    assert link not in message and link.split("#offer=")[1] not in message


def test_the_console_script_exits_with_the_cli_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``paseo-relay``, which refresh.sh runs, exits with what ``main`` returns."""
    monkeypatch.setattr("sys.argv", ["paseo-relay", "dump"])
    with pytest.raises(SystemExit) as exited:
        cli.run()
    assert exited.value.code == 2


# --- the model / effort / permission choices ---

_OPTIONS = {
    "ok": True,
    "provider": "claude",
    "models": [
        {"id": "claude-opus-5-5", "label": "Opus 5.5", "description": "latest", "isDefault": True,
         "thinkingOptions": [{"id": "low", "label": "Low"}, {"id": "medium", "label": "Medium", "isDefault": True}],
         "defaultThinkingOptionId": "medium"},
        {"id": "claude-haiku-4-5", "label": "Haiku 4.5", "thinkingOptions": []},
        {"label": "no id, dropped"},
    ],
    "modes": [{"id": "default", "label": "Always Ask", "description": "asks", "icon": "Shield"},
              {"id": "bypassPermissions", "label": "Bypass"}],
}


class FakeActions:
    """Answers an ``options`` request with ``answer`` (or raises ``error``), counting calls."""

    def __init__(self, answer: dict | None = None, error: str | None = None) -> None:
        self.answer, self.error, self.requests = answer, error, []

    def __call__(self, request: dict) -> dict:
        self.requests.append(request)
        if self.error:
            raise paseo_relay.RelayError(self.error)
        assert self.answer is not None, "a FakeActions without an error needs an answer"
        return self.answer


def _options(act: FakeActions, tmp_path: Path, at: datetime) -> dict:
    return paseo_relay.agent_options(now=at.timestamp(), act=act, state_dir=tmp_path)


def test_agent_options_are_trimmed_for_a_picker_and_cached_with_the_raw_answer(tmp_path: Path) -> None:
    act = FakeActions(_OPTIONS)
    out = _options(act, tmp_path, _NOW)
    assert act.requests == [{"op": "options", "provider": "claude"}]
    assert out["relay_ok"] is True and out["relay_error"] is None
    assert out["models"] == [
        {"id": "claude-opus-5-5", "label": "Opus 5.5", "description": "latest", "is_default": True,
         "thinking": [{"id": "low", "label": "Low"}, {"id": "medium", "label": "Medium"}], "default_thinking": "medium"},
        {"id": "claude-haiku-4-5", "label": "Haiku 4.5", "description": None, "is_default": False,
         "thinking": [], "default_thinking": None},
    ]
    assert out["modes"] == [{"id": "default", "label": "Always Ask", "description": "asks"},
                            {"id": "bypassPermissions", "label": "Bypass", "description": None}]
    assert json.loads((tmp_path / paseo_relay.OPTIONS_FILE).read_text())["raw"] == _OPTIONS
    # Within the TTL the laptop is not asked again.
    assert _options(act, tmp_path, _NOW + timedelta(hours=5)) == out
    assert len(act.requests) == 1


def test_an_asleep_laptop_keeps_the_last_lists_and_is_not_asked_again_for_a_while(tmp_path: Path) -> None:
    _options(FakeActions(_OPTIONS), tmp_path, _NOW)
    asleep = FakeActions(error="laptop asleep")
    later = _NOW + timedelta(hours=7)
    out = _options(asleep, tmp_path, later)
    assert (out["relay_ok"], out["relay_error"], [m["id"] for m in out["models"]]) == (
        False, "laptop asleep", ["claude-opus-5-5", "claude-haiku-4-5"])
    again = _options(asleep, tmp_path, later + timedelta(seconds=10))
    assert again["relay_error"] == "laptop asleep" and len(asleep.requests) == 1
    # Once the backoff passes it tries again, and a good answer clears the failure.
    fresh = _options(FakeActions(_OPTIONS), tmp_path, later + timedelta(minutes=5))
    assert fresh["relay_ok"] is True and fresh["relay_error"] is None


def test_with_no_answer_ever_the_lists_are_empty(tmp_path: Path) -> None:
    out = _options(FakeActions(error="no pairing link"), tmp_path, _NOW)
    assert (out["models"], out["modes"], out["fetched_at"], out["relay_ok"]) == ([], [], None, False)
    bad = _options(FakeActions({"ok": True}), tmp_path / "other", _NOW)
    assert bad["relay_error"] == "the laptop's answer has no model list"


def test_a_choice_keeps_only_well_formed_settings(tmp_path: Path) -> None:
    path = tmp_path / "app" / "agent_choice.json"
    assert paseo_relay.load_choice(path) == {}
    kept = paseo_relay.save_choice(path, {"model": "opus[1m]", "thinkingOptionId": "xhigh",
                                          "modeId": "rm -rf /", "extra": "x"})
    assert kept == {"model": "opus[1m]", "thinkingOptionId": "xhigh"}
    assert paseo_relay.load_choice(path) == kept
    # Junk, or an empty pick (no picker was shown), keeps the last real pick.
    assert paseo_relay.save_choice(path, "junk") == {} and paseo_relay.load_choice(path) == kept
    assert paseo_relay.save_choice(path, {}) == {} and paseo_relay.load_choice(path) == kept
    assert not paseo_relay.save_choice(tmp_path / "never.json", {}) and not (tmp_path / "never.json").exists()


def test_an_mngr_pr_gets_a_workspace_checked_out_on_itself() -> None:
    assert paseo_relay.workspace_start_for_pr("Imbue-AI/mngr-internal", 1577, "minds/x") == {
        "mode": "checkout-pr", "prNumber": 1577}


def test_a_template_pr_gets_a_new_mngr_branch_named_after_its_own() -> None:
    assert paseo_relay.workspace_start_for_pr("imbue-ai/default-workspace-template", 844, "gabriel/launch") == {
        "mode": "branch-off", "branch": "gabriel/launch", "base": "origin/main", "nested": "default-workspace-template"}
    assert paseo_relay.workspace_start_for_pr("imbue-ai/default-workspace-template", 844, None) is None


def test_a_ticket_starts_on_its_newest_mngr_pr_else_its_newest_other_pr() -> None:
    mngr_old = {"repo": "imbue-ai/mngr-internal", "number": 1, "branch": "a", "updated": "2026-10-01"}
    tmpl_new = {"repo": "imbue-ai/default-workspace-template", "number": 2, "branch": "b", "updated": "2026-10-09"}
    tmpl_old = {"repo": "imbue-ai/default-workspace-template", "number": 3, "branch": "c", "updated": "2026-10-02"}
    newest_mngr = paseo_relay.workspace_start_for_prs([tmpl_new, mngr_old])
    newest_other = paseo_relay.workspace_start_for_prs([tmpl_old, tmpl_new])
    assert newest_mngr is not None and newest_mngr["prNumber"] == 1
    assert newest_other is not None and newest_other["branch"] == "b"
    assert paseo_relay.workspace_start_for_prs([]) is None


def test_the_tracked_project_is_the_mngr_one() -> None:
    export = {"raw": {"projects": {"projects": [
        {"projectId": "prj_t", "projectKey": "remote:github.com/imbue-ai/default-workspace-template", "projectRootPath": "/t"},
        {"projectId": "prj_m", "projectKey": paseo_relay.TRACKED_PROJECT_KEY, "projectRootPath": "/m",
         "projectDisplayName": "mngr"},
    ]}}}
    assert paseo_relay.tracked_project(export) == {"id": "prj_m", "name": "mngr", "root": "/m"}
    assert paseo_relay.tracked_project({"raw": {}}) is None


def _node_dir(tmp_path: Path, pinned: str, installed: str | None) -> Path:
    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text(
        json.dumps({"dependencies": {"@getpaseo/client": pinned}})
    )
    if installed is not None:
        client = node / "node_modules" / "@getpaseo" / "client"
        client.mkdir(parents=True)
        (client / "package.json").write_text(json.dumps({"version": installed}))
    return node


@pytest.mark.parametrize(
    ("installed", "expect_install"),
    [("0.20.3", False), ("0.10.3", True), (None, True)],
)
def test_the_client_is_reinstalled_unless_the_installed_version_is_the_pin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    installed: str | None,
    expect_install: bool,
) -> None:
    """A bumped pin reaches a machine that already has an older client installed."""
    node = _node_dir(tmp_path, pinned="0.20.3", installed=installed)
    monkeypatch.setattr(paseo_relay, "NODE_DIR", node)
    calls: list[list[str]] = []

    class _Done:
        returncode = 0
        stderr = ""

    def fake_run(command: list[str], **kwargs: object) -> _Done:
        calls.append(command)
        assert kwargs.get("cwd") == node
        return _Done()

    monkeypatch.setattr(paseo_relay.subprocess, "run", fake_run)
    paseo_relay._ensure_node_modules()
    assert [c[:2] for c in calls] == ([["npm", "ci"]] if expect_install else [])
