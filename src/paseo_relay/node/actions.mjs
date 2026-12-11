// Write actions against the laptop's Paseo daemon, over the same E2EE relay as snapshot.mjs.
//
// Used by work-list and pr-review, only on an explicit click. Input: one JSON request on stdin; the
// pairing link in PASEO_PAIRING_LINK (never on the command line, never echoed).
// Output: one JSON result on stdout. On failure: a one-line reason on stderr with the
// link scrubbed, and a non-zero exit.
//
// Requests:
//   {"op": "archive", "workspaceId": "wks_..."}
//   {"op": "rename", "workspaceId": "wks_...", "title": "..."}
//     -> sets the workspace's title (what Paseo's sidebar shows); its branch is left as it is.
//   {"op": "start", "projectId": "prj_...", "path": "<project root on the laptop>",
//    "title": "...", "mode": "branch-off" | "checkout-pr" | "checkout-branch",
//    "branch": "...", "base": "origin/main", "prNumber": 123, "prompt": "...",
//    "provider": "claude", "labels": {"k": "v"}}
//     -> creates a worktree workspace, then an agent in it seeded with the prompt.
//     With "agentNested": "<name>", the agent runs in the workspace's nested checkout
//     .external_worktrees/<name> instead: the script waits (up to NESTED_WAIT_MS) for
//     that checkout to appear, switches it to "branch" tracking origin/<branch> when its
//     setup left it elsewhere, and fails -- naming the workspace it made -- when it can't.
//     A branch-off workspace whose name Paseo slugged (mngr/x -> mngr-x) is renamed back
//     to "branch" first (landing.mjs).
//   {"op": "switch", "cwd": "<checkout dir on the laptop>", "branch": "..."}
//     -> puts that checkout on the branch tracking origin/<branch> (landing.mjs's landNested);
//     fails, changing nothing, when it has uncommitted changes or the branch can't be found.
//   {"op": "agent", "workspaceId": "wks_...", "cwd": "<checkout dir on the laptop>",
//    "title": "...", "prompt": "...", "provider": "claude", "labels": {"k": "v"}}
//     -> starts an agent in an existing workspace, seeded with the prompt.
//   Both "start" and "agent" also take "model", "thinkingOptionId" (effort) and
//   "modeId" (permissions); each left out falls back to Paseo's own default.
//   {"op": "options", "provider": "claude"}
//     -> the provider's models (each with its effort levels) and permission modes.
//   {"op": "activity", "agentIds": ["..."], "limit": 40}
//     -> read-only: each agent's latest timeline, boiled down (see agentActivity in activity.mjs).
//   {"op": "recheck", "cwds": ["<checkout dir on the laptop>", ...]}
//     -> makes the daemon re-read each checkout's git state, then returns it as
//     {"statuses": {cwd: <checkout_status payload>}}. The daemon remembers a checkout's
//     status from the first time anyone asked and only re-reads checkouts a Paseo window
//     watches, so a nested checkout's branch can be long out of date in the snapshot.
//     Writes nothing to the checkouts.

import { DaemonClient } from "@getpaseo/client/internal/daemon-client";
import { parseConnectionOfferFromUrl } from "@getpaseo/protocol/connection-offer";
import {
  buildRelayWebSocketUrl,
  shouldUseTlsForDefaultHostedRelay,
} from "@getpaseo/protocol/daemon-endpoints";
import { WebSocket } from "ws";

import { agentActivity } from "./activity.mjs";
import { landNested, restoreBranch } from "./landing.mjs";

const LINK = process.env.PASEO_PAIRING_LINK ?? "";
const TIMEOUT_MS = Number(process.env.PASEO_RELAY_TIMEOUT_MS ?? "20000");
const NESTED_WAIT_MS = Number(process.env.PASEO_RELAY_NESTED_WAIT_MS ?? "120000");
const NESTED_POLL_MS = 2000;
const NESTED_DIR = ".external_worktrees";

function scrub(text) {
  let out = String(text);
  if (LINK) out = out.replaceAll(LINK, "<pairing link>");
  return out.replace(/#offer=[A-Za-z0-9_\-=]+/g, "#offer=<redacted>");
}
function fail(message) {
  process.stderr.write(scrub(message).split("\n")[0].slice(0, 500) + "\n");
  process.exit(1);
}
async function readStdin() {
  let text = "";
  for await (const chunk of process.stdin) text += chunk;
  return JSON.parse(text);
}

function workspaceSource(req) {
  const base = { kind: "worktree", cwd: req.path, projectId: req.projectId };
  if (req.mode === "checkout-pr") {
    return { ...base, action: "checkout", checkoutSource: { kind: "change_request", number: Number(req.prNumber) } };
  }
  if (req.mode === "checkout-branch") return { ...base, action: "checkout", refName: req.branch };
  return { ...base, action: "branch-off", branchName: req.branch, baseBranch: req.base || "origin/main" };
}

// Wait for a new workspace's nested checkout of another repo to land on ``branch`` (see
// landNested). Answers its path; fails (naming the workspace, which does exist by now) when
// it never shows up, or never gets onto origin/<branch>.
async function waitForNested(client, ws, name, branch) {
  const path = `${ws.workspaceDirectory}/${NESTED_DIR}/${name}`;
  const landed = await landNested(client, path, branch, { waitMs: NESTED_WAIT_MS, pollMs: NESTED_POLL_MS });
  if (landed.path) return landed.path;
  const where = `workspace ${ws.id} was made, but its ${name} checkout`;
  const last = landed.last;
  if (!last) fail(`${where} never appeared at ${path}`);
  fail(`${where} is on ${last.currentBranch ?? "no branch"} tracking ${last.upstreamRef ?? "nothing"}, not origin/${branch}`);
}

// The model / effort / permission settings a request carries, in createAgent's names.
function agentSettings(req) {
  const out = {};
  for (const key of ["model", "thinkingOptionId", "modeId"]) if (req[key]) out[key] = String(req[key]);
  return out;
}

async function main() {
  if (!LINK) fail("PASEO_PAIRING_LINK is not set");
  let req;
  try {
    req = await readStdin();
  } catch (error) {
    fail(`bad request: ${error?.message ?? error}`);
  }
  const offer = parseConnectionOfferFromUrl(LINK);
  if (!offer) fail("the pairing link has no #offer= fragment");
  const url = buildRelayWebSocketUrl({
    endpoint: offer.relay.endpoint,
    serverId: offer.serverId,
    role: "client",
    useTls: offer.relay.useTls ?? shouldUseTlsForDefaultHostedRelay(offer.relay.endpoint),
  });
  const client = new DaemonClient({
    url,
    clientId: "workspace-work-list-actions",
    clientType: "cli",
    appVersion: "0.20.3",
    connectTimeoutMs: TIMEOUT_MS,
    webSocketFactory: (target, config) =>
      new WebSocket(target, config?.protocols, { headers: config?.headers }),
    e2ee: { enabled: true, daemonPublicKeyB64: offer.daemonPublicKeyB64 },
    reconnect: { enabled: false },
  });
  const budget = TIMEOUT_MS * 3 + (req.agentNested ? NESTED_WAIT_MS : 0);
  const watchdog = setTimeout(() => fail(`timed out after ${budget}ms`), budget);
  let result;
  try {
    try {
      await client.connect();
    } catch (error) {
      fail(`could not reach the daemon through the relay: ${error?.message ?? error}`);
    }
    if (req.op === "archive") {
      const payload = await client.archiveWorkspace(req.workspaceId);
      if (payload?.error) fail(`archive failed: ${payload.error}`);
      result = { ok: true, workspaceId: req.workspaceId };
    } else if (req.op === "rename") {
      const title = String(req.title ?? "").trim();
      if (!req.workspaceId || !title) fail("rename needs a workspaceId and a title");
      const payload = await client.setWorkspaceTitle(req.workspaceId, title);
      result = { ok: true, workspaceId: req.workspaceId, title: payload?.title ?? title };
    } else if (req.op === "start") {
      const created = await client.createWorkspace({ source: workspaceSource(req), ...(req.title ? { title: req.title } : {}) });
      if (!created?.workspace) fail(`workspace create failed: ${created?.error ?? "no workspace returned"}`);
      const ws = created.workspace;
      // Paseo slugs a branch-off name (mngr/x becomes mngr-x); put the asked-for name back.
      const branch = req.mode === "branch-off"
        ? await restoreBranch(client, ws.workspaceDirectory, req.branch, ws.gitRuntime?.currentBranch ?? null)
        : ws.gitRuntime?.currentBranch ?? null;
      const cwd = req.agentNested ? await waitForNested(client, ws, req.agentNested, req.branch) : ws.workspaceDirectory;
      const agent = await client.createAgent({
        provider: req.provider || "claude",
        cwd,
        workspaceId: ws.id,
        title: req.title,
        initialPrompt: req.prompt,
        labels: req.labels && Object.keys(req.labels).length ? req.labels : undefined,
        ...agentSettings(req),
      });
      result = {
        ok: true,
        serverId: offer.serverId,
        workspaceId: ws.id,
        workspaceDirectory: ws.workspaceDirectory,
        agentCwd: cwd,
        branch,
        agentId: agent?.id ?? null,
      };
    } else if (req.op === "switch") {
      // Put an existing checkout on a branch (tracking origin/<branch>), as a new workspace's
      // nested checkout is landed: never with uncommitted work in it.
      if (!req.cwd || !req.branch) fail("switch needs a cwd and a branch");
      const landed = await landNested(client, req.cwd, req.branch, { waitMs: TIMEOUT_MS, pollMs: 1000 });
      if (!landed.path) {
        const last = landed.last;
        fail(last ? `${req.cwd} is on ${last.currentBranch ?? "no branch"}${last.isDirty ? " with uncommitted changes" : ""}, not ${req.branch}` : `${req.cwd} is not a checkout`);
      }
      result = { ok: true, cwd: req.cwd, branch: req.branch };
    } else if (req.op === "agent") {
      if (!req.workspaceId || !req.cwd || !req.prompt) fail("agent needs workspaceId, cwd and prompt");
      const agent = await client.createAgent({
        provider: req.provider || "claude",
        cwd: req.cwd,
        workspaceId: req.workspaceId,
        title: req.title,
        initialPrompt: req.prompt,
        labels: req.labels && Object.keys(req.labels).length ? req.labels : undefined,
        ...agentSettings(req),
      });
      if (!agent?.id) fail(`agent create failed: ${agent?.error ?? "no agent returned"}`);
      result = { ok: true, serverId: offer.serverId, workspaceId: req.workspaceId, agentId: agent.id };
    } else if (req.op === "options") {
      const provider = req.provider || "claude";
      const models = await client.listProviderModels(provider);
      const modes = await client.listProviderModes(provider);
      if (models?.error) fail(`listing models failed: ${models.error}`);
      if (modes?.error) fail(`listing modes failed: ${modes.error}`);
      result = { ok: true, provider, models: models?.models ?? [], modes: modes?.modes ?? [] };
    } else if (req.op === "activity") {
      const agents = {};
      for (const id of req.agentIds ?? []) {
        try {
          const payload = await client.fetchAgentTimeline(id, { direction: "tail", limit: Number(req.limit) || 40, projection: "projected" });
          agents[id] = payload?.error ? { error: String(payload.error) } : agentActivity(payload);
        } catch (error) {
          agents[id] = { error: String(error?.message ?? error) };
        }
      }
      result = { ok: true, agents };
    } else if (req.op === "recheck") {
      const statuses = {};
      for (const cwd of req.cwds ?? []) {
        try {
          await client.checkoutRefresh(cwd);
          statuses[cwd] = await client.getCheckoutStatus(cwd);
        } catch (error) {
          statuses[cwd] = { error: String(error?.message ?? error) };
        }
      }
      result = { ok: true, statuses };
    } else {
      fail(`unknown op: ${req.op}`);
    }
  } catch (error) {
    fail(`the daemon request failed: ${error?.message ?? error}`);
  } finally {
    clearTimeout(watchdog);
    await client.close().catch(() => {});
  }
  process.stdout.write(JSON.stringify(result), () => process.exit(0));
}

main().catch((error) => fail(String(error?.message ?? error)));
