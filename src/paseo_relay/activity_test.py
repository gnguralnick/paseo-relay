"""``agentActivity`` (node/activity.mjs) on recorded Paseo timelines.

The fixtures are real ``fetchAgentTimeline`` answers (tail, projected), trimmed and with
every text replaced; the boiling-down runs in node exactly as the ``activity`` action
runs it, so what work-list groups by is checked on the shapes the daemon sends.
"""

import json
import subprocess
from pathlib import Path

import paseo_relay

_FIXTURES = Path(paseo_relay.__file__).resolve().parents[2] / "testdata" / "agent_timelines.json"
_RUN = """
import { agentActivity } from %s;
let input = "";
for await (const chunk of process.stdin) input += chunk;
console.log(JSON.stringify(agentActivity(JSON.parse(input))));
"""


def boil(payload: dict | None) -> dict:
    script = _RUN % json.dumps((paseo_relay.NODE_DIR / "activity.mjs").as_uri())
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


def timeline(name: str) -> dict:
    return json.loads(_FIXTURES.read_text())[name]


def test_a_question_put_to_the_user_is_read_from_its_last_entry() -> None:
    out = boil(timeline("asking"))
    assert out["status"] == "running"
    assert out["question"] == "Keep all 14 autofix commits, or revert some?"
    assert out["last_turn"] == "foreground-turn-8"
    assert out["last_at"] == "2026-10-06T22:18:17.200Z"


def test_code_guardian_passes_among_the_last_tool_calls_mean_reviewing() -> None:
    assert boil(timeline("asking"))["reviewing"] is True
    # Its review passes are further back than the last six tool calls: not reviewing now.
    assert boil(timeline("old_session"))["reviewing"] is False


def test_the_last_turn_is_its_turn_id_and_the_text_is_its_final_message() -> None:
    out = boil(timeline("finished"))
    assert out["last_turn"] == "foreground-turn-4" and out["question"] is None
    # Not its earlier messages (10-17), nor foreground-turn-3's before the user's message.
    assert out["last_text"] == "finished assistant message 19. "


def test_a_final_message_streamed_in_chunks_is_read_whole() -> None:
    # foreground-turn-3 ends in three chunks in a row (6, 7, 8) after its last tool call.
    t = timeline("finished")
    t["entries"] = [e for e in t["entries"] if e["turnId"] == "foreground-turn-3"]
    assert boil(t)["last_text"] == "".join(f"finished assistant message {i}. " for i in (6, 7, 8))


def test_a_mid_turn_ask_already_answered_is_not_the_final_message() -> None:
    # The real case: mid-turn the agent said it needed a decision, asked, was answered, went on.
    def item(kind: str, text: str = "", **extra) -> dict:
        return {"turnId": "t3", "timestamp": "2026-10-07T18:00:00Z", "item": {"type": kind, "text": text, **extra}}

    out = boil({"entries": [
        item("assistant_message", "The conversation review needs a decision from you before it can run."),
        item("tool_call", name="AskUserQuestion"),
        item("tool_call", name="Bash"),
        item("assistant_message", "Both review gates are satisfied. "),
        item("assistant_message", "I haven't changed either; tell me if you want me to."),
    ]})
    assert out["last_text"] == "Both review gates are satisfied. I haven't changed either; tell me if you want me to."
    assert out["question"] is None


def _item(kind: str, text: str = "", **extra) -> dict:
    return {"turnId": "t3", "timestamp": "2026-10-07T18:00:00Z", "item": {"type": kind, "text": text, **extra}}


def test_a_turn_ending_on_a_tool_call_reads_its_last_message() -> None:
    # Real case: a turn stopped mid-step had no message after its last tool call, read as
    # nothing, and the row said "still reading its last message" for good.
    out = boil({"entries": [
        _item("assistant_message", "Earlier."), _item("tool_call", name="Bash"),
        _item("assistant_message", "Pushed both PRs; "), _item("assistant_message", "waiting on CI."),
        _item("tool_call", name="Bash"), _item("reasoning", "hmm"), _item("tool_call", name="Agent"),
    ]})
    assert out["last_text"] == "Pushed both PRs; waiting on CI."


def test_a_turn_ending_on_a_question_reads_the_question_after_its_last_message() -> None:
    ask = {"input": {"questions": [{"question": "Profile now or tomorrow?"}]}}
    out = boil({"entries": [
        _item("assistant_message", "Memory profile is ready."), _item("tool_call", name="Bash"),
        _item("tool_call", name="AskUserQuestion", detail=ask),
    ]})
    assert out["last_text"] == "Memory profile is ready.\n\nIt then asked: Profile now or tomorrow?"
    alone = boil({"entries": [_item("tool_call", name="AskUserQuestion", detail=ask)]})
    assert (alone["last_turn"], alone["last_text"]) == (None, "")  # no message at all: no turn to ask about


def test_without_turn_ids_the_turn_is_after_the_last_user_message_named_by_its_time() -> None:
    out = boil(timeline("old_session"))
    assert out["last_turn"] == "at:2026-10-01T17:27:07.487Z"
    assert out["last_text"] == "old_session assistant message 19. "


def test_an_agent_that_has_not_answered_yet_has_no_turn_to_ask_about() -> None:
    out = boil(timeline("no_reply"))
    assert (out["last_turn"], out["last_text"], out["question"]) == (None, "", None)
    assert out["last_at"] == "2026-10-06T01:11:17.888Z"


def test_the_last_entries_ride_along_trimmed() -> None:
    entries = boil(timeline("asking"))["entries"]
    assert len(entries) == 15
    assert entries[-1]["name"] == "AskUserQuestion" and entries[-1]["turnId"] == "foreground-turn-8"
    assert all(len(e["text"]) <= 400 for e in entries)
    long = timeline("finished")
    long["entries"][-1]["item"]["text"] = "x" * 5000
    out = boil(long)
    assert len(out["last_text"]) == 2500 and len(out["entries"][-1]["text"]) == 400


def test_an_empty_answer_is_an_agent_with_nothing_read() -> None:
    assert boil({}) == {
        "version": 3, "status": None, "last_turn": None, "last_text": "", "last_at": None,
        "question": None, "reviewing": False, "entries": [],
    }
