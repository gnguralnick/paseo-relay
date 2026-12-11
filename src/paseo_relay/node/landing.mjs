// Landing a new workspace on the branch it was asked for.
//
// Paseo rewrites a branch-off name into a slug (lowercase letters, digits and dashes: its
// `slugify`), so a request for `mngr/test-headless-shell` makes `mngr-test-headless-shell`.
// The workspace's setup then makes the nested checkouts under .external_worktrees/ on that
// slug too, so a template PR's checkout never reaches the PR's branch. These put both back:
// the primary checkout is renamed to the wanted name, and the nested checkout is switched to
// the PR's branch (tracking origin/<branch>) once its setup has left it alone.
//
// Both take the DaemonClient (or a stand-in with the same calls), so they run unchanged in tests.

// Paseo's rule for a branch it will rename to (validateBranchSlug in @getpaseo/protocol).
const RENAMEABLE = /^[a-z0-9/-]+$/;

export function canRename(name) {
  return (
    typeof name === "string" &&
    name.length > 0 &&
    name.length <= 100 &&
    RENAMEABLE.test(name) &&
    !name.startsWith("-") &&
    !name.endsWith("-") &&
    !name.includes("--")
  );
}

// Rename the primary checkout at `cwd` from `current` to `wanted` when Paseo slugged it.
// Answers the branch it is on afterwards; a name Paseo refuses leaves it as it was.
export async function restoreBranch(client, cwd, wanted, current) {
  if (!wanted || current === wanted || !canRename(wanted)) return current;
  const answer = await client.renameBranch({ cwd, branch: wanted });
  return answer?.success ? answer.currentBranch ?? wanted : current;
}

// Wait for the nested checkout at `path` to appear and stand on `branch` tracking
// origin/<branch>, switching it there when it settles on another branch.
// Answers {path} on success, or {last} (its last status, or null if it never appeared).
export async function landNested(client, path, branch, opts = {}) {
  const now = opts.now ?? (() => Date.now());
  const sleep = opts.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
  const deadline = now() + (opts.waitMs ?? 120000);
  const pollMs = opts.pollMs ?? 2000;
  const upstream = `refs/remotes/origin/${branch}`;
  let last = null;
  let previous = null;
  let switches = 0;
  while (now() < deadline) {
    let status = null;
    try {
      status = await client.getCheckoutStatus(path);
    } catch {
      // not there yet
    }
    const root = String(status?.repoRoot ?? "").replace(/\/+$/, "");
    if (status?.isGit && !status.error && root === path) {
      last = status;
      if (status.currentBranch === branch && status.upstreamRef === upstream) return { path };
      // Switch only once setup has left it alone: the same branch on two reads in a row.
      const key = `${status.currentBranch}|${status.upstreamRef}`;
      if (key === previous && switches < 3 && !status.isDirty) {
        switches += 1;
        try {
          await client.checkoutSwitchBranch(path, branch);
        } catch {
          // tried again on a later read
        }
      }
      previous = key;
    }
    await sleep(pollMs);
  }
  return { last };
}
