import io
import json

import pytest

from agent_brain import slack_mcp
from agent_brain.slack_mcp import Poster, PostError, handle, serve


def poster(agent="Mila", answer=None, sent=None):
    def send(token, body):
        assert token == "xoxb-test"
        (sent if sent is not None else []).append(body)
        return answer or {"ok": True, "ts": "1765300001.000200"}
    return Poster("C0TEAM00", agent, lambda: "xoxb-test", send)


def call(p, name, **arguments):
    return handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, p)["result"]


def test_a_reply_goes_to_the_fixed_channel_signed_and_named_as_the_agent():
    sent = []
    result = call(poster(sent=sent), "reply", thread_ts="1765300000.123456", text="Done: the email sequence is on LIR-299. john")
    assert result["isError"] is False and json.loads(result["content"][0]["text"])["thread_ts"] == "1765300000.123456"
    assert sent == [{"channel": "C0TEAM00", "thread_ts": "1765300000.123456", "username": "Mila", "unfurl_links": False,
                     "text": "Done: the email sequence is on LIR-299. john\n— Mila"}]


def test_a_post_has_no_thread_and_returns_its_ts_to_reply_to():
    sent = []
    result = call(poster(sent=sent), "post", text="Starting LIR-299.", channel="C0OTHER0")
    assert json.loads(result["content"][0]["text"]) == {"posted": True, "channel": "C0TEAM00", "ts": "1765300001.000200", "thread_ts": "1765300001.000200"}
    assert sent[0]["channel"] == "C0TEAM00" and "thread_ts" not in sent[0]


@pytest.mark.parametrize("agent,arguments,said", [
    ("", {"thread_ts": "1765300000.1", "text": "hi"}, "BRAIN_AGENT is not set"),
    ("Mila", {"thread_ts": "C0OTHER0", "text": "hi"}, "is not a Slack ts"),
    ("Mila", {"thread_ts": "1765300000.1", "text": "  "}, "The text is empty"),
    ("Mila", {"thread_ts": "1765300000.1", "text": "x" * 4000}, "the most is 3500"),
])
def test_a_post_that_cannot_be_the_agents_in_its_channel_is_refused_and_nothing_is_sent(agent, arguments, said):
    sent = []
    result = call(poster(agent, sent=sent), "reply", **arguments)
    assert result["isError"] is True and said in result["content"][0]["text"] and sent == []


def test_a_slack_refusal_says_the_fix_and_never_the_token():
    result = call(poster(answer={"ok": False, "error": "not_in_channel"}), "post", text="hi")
    text = result["content"][0]["text"]
    assert result["isError"] is True and "not_in_channel" in text and "Invite the app" in text and "xoxb" not in text


def test_a_missing_keychain_token_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(slack_mcp.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 44, "stdout": ""})())
    with pytest.raises(PostError, match="No Slack bot token in the keychain under the service brain-slack"):
        slack_mcp.keychain_token("brain-slack")


def test_the_server_speaks_mcp_over_stdio():
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
             {"jsonrpc": "2.0", "id": 3, "method": "resources/list"}]
    out = io.StringIO()
    serve(poster(), io.StringIO("".join(json.dumps(m) + "\n" for m in lines)), out)
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [a["id"] for a in answers] == [1, 2, 3]
    assert answers[0]["result"]["protocolVersion"] == "2025-03-26" and answers[0]["result"]["capabilities"] == {"tools": {}}
    assert [t["name"] for t in answers[1]["result"]["tools"]] == ["post", "reply"]
    assert all("channel" not in t["inputSchema"]["properties"] for t in answers[1]["result"]["tools"])
    assert answers[2]["error"]["code"] == -32601


def test_the_channel_must_be_a_channel_id():
    with pytest.raises(SystemExit):
        slack_mcp.main(["--channel", "#marketing-agents"])
