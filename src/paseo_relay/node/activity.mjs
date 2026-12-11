// Boiling one agent's timeline down to what work-list groups by. Pure (no imports), so the
// tests can run it on recorded timelines without the Paseo client installed.

const GUARDIAN = "imbue-code-guardian";
// Raised when what is boiled out changes, so a reader re-reads what it saved before.
// 2: last_text is the turn's final message, no longer all of its messages.
// 3: a turn ending on a tool call reads its last message (and the question it ended on).
const ACTIVITY_VERSION = 3;

// One agent's recent timeline, boiled down to what work-list groups by: the text of
// its last turn's final message, whether its newest entry is a question put to the user,
// and whether its last few tool calls are code-guardian review passes. The trimmed
// entries ride along so the reading can be checked against what the agent did.
export function agentActivity(payload) {
  const entries = payload?.entries ?? [];
  const items = entries.map((e) => ({ ...e.item, turnId: e.turnId, timestamp: e.timestamp }));
  const tools = items.filter((i) => i.type === "tool_call");
  const last = items[items.length - 1];
  // The last turn: its id when the timeline has turn ids (older sessions do not), else
  // everything after the last user message, named by the time of its last message.
  const lastMsg = [...items].reverse().find((i) => i.type === "assistant_message");
  let turnItems = [];
  if (lastMsg?.turnId) {
    turnItems = items.filter((i) => i.turnId === lastMsg.turnId);
  } else if (lastMsg) {
    const lastUser = items.map((i) => i.type).lastIndexOf("user_message");
    turnItems = items.slice(lastUser + 1);
  }
  const lastTurn = lastMsg ? (lastMsg.turnId ?? `at:${lastMsg.timestamp}`) : null;
  // Its final message: the run of message chunks last in the turn. Earlier messages in the
  // turn are where it was, not where it ended: a mid-turn "this needs a decision from you"
  // was answered before the turn went on, and must not read as waiting on the user. A turn
  // can end on a tool call (stopped mid-step, or a question put to the user): its last
  // message is still the one read, followed by the question when it ended asking one.
  const breaks = (i) => i.type === "tool_call" || i.type === "user_message";
  let end = turnItems.length;
  while (end > 0 && turnItems[end - 1].type !== "assistant_message") end--;
  let start = end;
  while (start > 0 && !breaks(turnItems[start - 1])) start--;
  let text = turnItems.slice(start, end).filter((i) => i.type === "assistant_message").map((i) => i.text ?? "").join("");
  const ended = turnItems[turnItems.length - 1];
  if (end < turnItems.length && ended?.type === "tool_call" && ended.name === "AskUserQuestion") {
    const asked = (ended.detail?.input?.questions ?? []).map((q) => q.question).filter(Boolean).join(" / ");
    if (asked) text += `${text ? "\n\n" : ""}It then asked: ${asked}`;
  }
  const detail = (i) => JSON.stringify(i.detail ?? {}).slice(0, 4000);
  let question = null;
  if (last?.type === "tool_call" && last.name === "AskUserQuestion") {
    const qs = last.detail?.input?.questions ?? [];
    question = qs.map((q) => q.question).filter(Boolean).join(" / ") || "asked you a question";
  }
  return {
    version: ACTIVITY_VERSION,
    status: payload?.agent?.status ?? null,
    last_turn: lastTurn,
    last_text: text.slice(-2500),
    last_at: last?.timestamp ?? null,
    question,
    reviewing: tools.slice(-6).some((t) => detail(t).includes(GUARDIAN)),
    entries: items.slice(-15).map((i) => ({
      type: i.type, name: i.name ?? null, turnId: i.turnId ?? null, timestamp: i.timestamp ?? null,
      text: (i.text ?? (i.type === "tool_call" ? detail(i) : "")).slice(0, 400),
    })),
  };
}
