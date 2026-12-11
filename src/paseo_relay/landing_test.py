"""``restoreBranch`` / ``landNested`` (node/landing.mjs) against a stand-in daemon.

The stand-in answers ``renameBranch`` / ``getCheckoutStatus`` / ``checkoutSwitchBranch``
as Paseo's daemon does: a rename takes only names Paseo's own rule allows, and a switch
puts the checkout on the branch tracking ``origin/<branch>``. The real case these cover:
a template PR on ``mngr/test-headless-shell`` got a workspace on ``mngr-test-headless-shell``
whose template checkout followed it there and never reached the PR.
"""

import json
import subprocess

import paseo_relay

PATH = "/wt/mngr-test-headless-shell/.external_worktrees/default-workspace-template"

_RUN = """
import { canRename, landNested, restoreBranch } from %s;
let input = "";
for await (const chunk of process.stdin) input += chunk;
const req = JSON.parse(input);
const calls = [];
let reads = 0;
let nested = null;
const client = {
  async renameBranch({ cwd, branch }) {
    calls.push(["rename", cwd, branch]);
    return canRename(branch) ? { success: true, currentBranch: branch } : { success: false };
  },
  async getCheckoutStatus(path) {
    reads += 1;
    // The checkout appears on the read the request names, on the slugged branch.
    if (nested === null && reads >= req.appearsOnRead) nested = req.nestedStart;
    if (nested === null) throw new Error("no such directory");
    return { isGit: true, repoRoot: path, error: null, isDirty: req.dirty ?? false, ...nested };
  },
  async checkoutSwitchBranch(path, branch) {
    calls.push(["switch", path, branch]);
    if (req.switchWorks) nested = { currentBranch: branch, upstreamRef: `refs/remotes/origin/${branch}` };
    return { success: !!req.switchWorks };
  },
};
let t = 0;
const opts = { now: () => t, sleep: async (ms) => { t += ms; }, waitMs: 20000, pollMs: 2000 };
let out;
if (req.op === "restore") out = await restoreBranch(client, "/wt/x", req.wanted, req.current);
else out = await landNested(client, req.path, req.branch, opts);
console.log(JSON.stringify({ out, calls }));
"""


def run(req: dict) -> dict:
    script = _RUN % json.dumps((paseo_relay.NODE_DIR / "landing.mjs").as_uri())
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps(req),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


SLUGGED = {
    "currentBranch": "mngr-test-headless-shell",
    "upstreamRef": "refs/remotes/origin/mngr-test-headless-shell",
}


def test_a_slugged_branch_off_is_renamed_back_to_the_asked_for_name() -> None:
    r = run(
        {
            "op": "restore",
            "wanted": "mngr/test-headless-shell",
            "current": "mngr-test-headless-shell",
        }
    )
    assert r["out"] == "mngr/test-headless-shell"
    assert r["calls"] == [["rename", "/wt/x", "mngr/test-headless-shell"]]


def test_a_name_paseo_would_refuse_or_already_right_is_left_alone() -> None:
    assert run(
        {"op": "restore", "wanted": "Gabriel/Fix_It", "current": "gabriel-fix-it"}
    ) == {
        "out": "gabriel-fix-it",
        "calls": [],
    }
    assert (
        run({"op": "restore", "wanted": "main-fix", "current": "main-fix"})["calls"]
        == []
    )


def test_the_template_checkout_is_switched_to_the_prs_branch_once_setup_leaves_it() -> (
    None
):
    r = run(
        {
            "op": "land",
            "path": PATH,
            "branch": "mngr/test-headless-shell",
            "appearsOnRead": 2,
            "nestedStart": SLUGGED,
            "switchWorks": True,
        }
    )
    assert r["out"] == {"path": PATH}
    # Not on the read it first appears (setup may still be at it), but on the next, unchanged.
    assert r["calls"] == [["switch", PATH, "mngr/test-headless-shell"]]


def test_a_checkout_already_on_the_branch_is_not_touched() -> None:
    on = {"currentBranch": "gabriel/x", "upstreamRef": "refs/remotes/origin/gabriel/x"}
    r = run(
        {
            "op": "land",
            "path": PATH,
            "branch": "gabriel/x",
            "appearsOnRead": 1,
            "nestedStart": on,
        }
    )
    assert r == {"out": {"path": PATH}, "calls": []}


def test_a_checkout_that_cannot_be_switched_gives_up_with_its_last_state() -> None:
    r = run(
        {
            "op": "land",
            "path": PATH,
            "branch": "mngr/test-headless-shell",
            "appearsOnRead": 1,
            "nestedStart": SLUGGED,
            "switchWorks": False,
        }
    )
    assert r["out"]["last"]["currentBranch"] == "mngr-test-headless-shell"
    assert len(r["calls"]) == 3  # a few tries, not one per read


def test_uncommitted_work_in_the_checkout_is_never_switched_away_from() -> None:
    r = run(
        {
            "op": "land",
            "path": PATH,
            "branch": "mngr/test-headless-shell",
            "appearsOnRead": 1,
            "nestedStart": SLUGGED,
            "switchWorks": True,
            "dirty": True,
        }
    )
    assert r["calls"] == [] and r["out"]["last"] is not None


def test_a_checkout_that_never_appears_says_so() -> None:
    r = run(
        {
            "op": "land",
            "path": PATH,
            "branch": "x/y",
            "appearsOnRead": 999,
            "nestedStart": SLUGGED,
        }
    )
    assert r == {"out": {"last": None}, "calls": []}
