// Read-only snapshot of a Paseo daemon, reached over Paseo's end-to-end-encrypted relay.
//
// Input: the daemon's pairing link in the PASEO_PAIRING_LINK environment variable
// (never on the command line, never echoed). Output: one JSON document on stdout,
//   {server_id, fetched_at, server_info, projects, workspaces, agents, nested}
// holding the daemon's payloads exactly as it returned them; paseo_relay (Python)
// normalizes them. On failure: a one-line reason on stderr with the link scrubbed,
// and a non-zero exit.
//
// Only read RPCs are issued: fetch_workspaces, fetch_agents, list_projects,
// list_directory and get_checkout_status. Nothing here creates, archives, starts
// or stops anything on the laptop.

import { DaemonClient } from "@getpaseo/client/internal/daemon-client";
import { parseConnectionOfferFromUrl } from "@getpaseo/protocol/connection-offer";
import {
  buildRelayWebSocketUrl,
  shouldUseTlsForDefaultHostedRelay,
} from "@getpaseo/protocol/daemon-endpoints";
import { WebSocket } from "ws";

const LINK = process.env.PASEO_PAIRING_LINK ?? "";
const TIMEOUT_MS = Number(process.env.PASEO_RELAY_TIMEOUT_MS ?? "20000");
const PAGE = 200;
// The nested checkouts a workspace keeps beside its primary one (mngr's convention).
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

async function paginate(fetchPage) {
  const entries = [];
  let cursor;
  do {
    const page = await fetchPage({ page: { limit: PAGE, ...(cursor ? { cursor } : {}) } });
    entries.push(...page.entries);
    cursor = page.pageInfo?.nextCursor ?? undefined;
  } while (cursor);
  return entries;
}

// The nested checkouts under one workspace: list the directory, then ask the daemon
// for each entry's git status. A workspace with no such directory, or an entry that
// is not its own checkout, is simply absent -- never an error.
async function nestedCheckouts(client, workspaceDirectory) {
  let listing;
  try {
    listing = await client.listDirectory(workspaceDirectory, NESTED_DIR);
  } catch {
    return [];
  }
  if (!Array.isArray(listing?.entries)) return [];
  const dirs = listing.entries.filter((e) => e.kind === "directory");
  const out = [];
  for (const entry of dirs) {
    const path = `${workspaceDirectory}/${NESTED_DIR}/${entry.name}`;
    try {
      const status = await client.getCheckoutStatus(path);
      // Only the entry's OWN checkout counts: a plain subdirectory resolves to the
      // enclosing workspace's repo, which would invent a spurious branch.
      const root = String(status?.repoRoot ?? "").replace(/\/+$/, "");
      if (status?.isGit && !status.error && root === path) out.push({ name: entry.name, path, status });
    } catch {
      // not a git dir, or the daemon could not read it: leave it out
    }
  }
  return out;
}

async function main() {
  if (!LINK) fail("PASEO_PAIRING_LINK is not set");
  let offer;
  try {
    offer = parseConnectionOfferFromUrl(LINK);
  } catch (error) {
    fail(`the pairing link is malformed: ${error?.message ?? error}`);
  }
  if (!offer) fail("the pairing link has no #offer= fragment");

  const url = buildRelayWebSocketUrl({
    endpoint: offer.relay.endpoint,
    serverId: offer.serverId,
    role: "client",
    useTls: offer.relay.useTls ?? shouldUseTlsForDefaultHostedRelay(offer.relay.endpoint),
  });
  const client = new DaemonClient({
    url,
    clientId: "workspace-paseo-relay-snapshot",
    clientType: "cli",
    appVersion: "0.20.3",
    connectTimeoutMs: TIMEOUT_MS,
    webSocketFactory: (target, config) =>
      new WebSocket(target, config?.protocols, { headers: config?.headers }),
    e2ee: { enabled: true, daemonPublicKeyB64: offer.daemonPublicKeyB64 },
    reconnect: { enabled: false },
  });
  let output = "";
  const watchdog = setTimeout(() => fail(`timed out after ${TIMEOUT_MS * 2}ms`), TIMEOUT_MS * 2);
  try {
    try {
      await client.connect();
    } catch (error) {
      const detail = client.lastError ? ` (${client.lastError})` : "";
      fail(`could not reach the daemon through the relay: ${error?.message ?? error}${detail}`);
    }
    const workspaces = await paginate((o) => client.fetchWorkspaces(o));
    const agents = await paginate((o) => client.fetchAgents(o));
    let projects = null;
    try {
      projects = await client.listProjects();
    } catch {
      projects = null;
    }
    const nested = {};
    await Promise.all(
      workspaces.map(async (ws) => {
        if (ws.workspaceDirectory) {
          const found = await nestedCheckouts(client, ws.workspaceDirectory);
          if (found.length) nested[ws.id] = found;
        }
      }),
    );
    const snapshot = {
      server_id: offer.serverId,
      fetched_at: new Date().toISOString(),
      server_info: client.getLastServerInfoMessage?.() ?? null,
      projects,
      workspaces,
      agents,
      nested,
    };
    output = JSON.stringify(snapshot);
  } catch (error) {
    fail(`the daemon request failed: ${error?.message ?? error}`);
  } finally {
    clearTimeout(watchdog);
    await client.close().catch(() => {});
  }
  // process.exit() would cut a piped stdout short; exit once the write has drained.
  process.stdout.write(output, () => process.exit(0));
}

main().catch((error) => fail(String(error?.message ?? error)));
