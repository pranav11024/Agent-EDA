import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from shared.agent_loop import AgentSession, run_agent


def _text_response(text):
    message = SimpleNamespace(role="assistant", content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _tool_call_response(tool_name, arguments_dict, call_id="call_1"):
    tool_call = SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=tool_name, arguments=json.dumps(arguments_dict)),
    )
    message = SimpleNamespace(role="assistant", content=None, tool_calls=[tool_call])
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class TestAgentSession(unittest.TestCase):
    @patch("shared.agent_loop.llm_client.chat")
    def test_sequential_sends_accumulate_messages(self, mock_chat):
        # self.messages is mutated in place after each call, so call_args_list
        # would only show the final state if inspected after the fact -- record
        # the length at call time instead via side_effect.
        seen_lengths = []
        responses = iter([_text_response("first answer"), _text_response("second answer")])

        def fake_chat(messages, tools=None, model=None):
            seen_lengths.append(len(messages))
            return next(responses)

        mock_chat.side_effect = fake_chat

        session = AgentSession("system prompt", "some-model", tools={}, tool_schemas=[])

        result1 = session.send("first question")
        self.assertEqual(result1["final_text"], "first answer")
        self.assertEqual(len(session.messages), 3)  # system, user, assistant

        result2 = session.send("second question")
        self.assertEqual(result2["final_text"], "second answer")
        # Messages must have grown, not reset: system, user1, assistant1, user2, assistant2
        self.assertEqual(len(session.messages), 5)
        self.assertEqual(session.messages[1]["content"], "first question")
        self.assertEqual(session.messages[3]["content"], "second question")

        # Both calls to llm_client.chat must have seen the growing message list
        # at the time they were made (not reset between sends).
        self.assertEqual(seen_lengths, [2, 4])  # [system+user1], [system+user1+assistant1+user2]

    @patch("shared.agent_loop.llm_client.chat")
    def test_tool_call_turn_appends_assistant_and_tool_messages(self, mock_chat):
        mock_chat.side_effect = [
            _tool_call_response("echo_tool", {"x": 1}, call_id="call_abc"),
            _text_response("done"),
        ]

        calls = []

        def echo_tool(x):
            calls.append(x)
            return {"got": x}

        session = AgentSession(
            "system prompt", "some-model",
            tools={"echo_tool": echo_tool},
            tool_schemas=[{"type": "function", "function": {"name": "echo_tool"}}],
        )

        result = session.send("please echo 1")

        self.assertEqual(result["final_text"], "done")
        self.assertEqual(calls, [1])

        # messages: system, user, assistant(tool_call), tool(result), assistant(final)
        self.assertEqual(len(session.messages), 5)
        tool_msg = session.messages[3]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["tool_call_id"], "call_abc")
        self.assertEqual(tool_msg["name"], "echo_tool")
        self.assertEqual(json.loads(tool_msg["content"]), {"got": 1})

    @patch("shared.agent_loop.llm_client.chat")
    def test_malformed_tool_call_arguments_are_sanitized_in_history(self, mock_chat):
        # Reproduces a real bug: a model can emit a tool_call whose arguments
        # string isn't valid JSON (e.g. a garbled/duplicated call). Our own
        # json.loads correctly catches this and reports it as a tool result,
        # but if the malformed string is left sitting in the stored assistant
        # message, the *next* round-trip request carries it right back to the
        # provider -- which can reject the entire conversation server-side
        # ("tool arguments must be a stringified JSON object"), permanently
        # poisoning the session after one bad tool call. The fix: sanitize
        # the stored tool_call's arguments to valid placeholder JSON so the
        # conversation stays resendable.
        bad_tool_call = SimpleNamespace(
            id="call_bad",
            type="function",
            function=SimpleNamespace(name="echo_tool", arguments='{"x": 1, "y": }malformed'),
        )
        bad_message = SimpleNamespace(role="assistant", content=None, tool_calls=[bad_tool_call])
        mock_chat.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=bad_message)]),
            _text_response("done"),
        ]

        session = AgentSession(
            "system prompt", "some-model",
            tools={"echo_tool": lambda **kw: kw},
            tool_schemas=[{"type": "function", "function": {"name": "echo_tool"}}],
        )

        result = session.send("do something")
        self.assertEqual(result["final_text"], "done")

        # The stored assistant message's tool_call arguments must now be
        # valid JSON -- not the original malformed string -- so a later
        # round-trip resending this same history won't get rejected by the
        # provider for carrying an invalid historical tool_call.
        stored_assistant_msg = session.messages[2]
        stored_args = stored_assistant_msg.tool_calls[0].function.arguments
        json.loads(stored_args)  # must not raise

        # The tool result the model actually saw still explains the failure.
        tool_result_msg = session.messages[3]
        self.assertIn("Error parsing arguments as JSON", tool_result_msg["content"])

    @patch("shared.agent_loop.llm_client.chat")
    def test_run_agent_still_returns_same_shape(self, mock_chat):
        mock_chat.side_effect = [_text_response("a one-shot answer")]

        result = run_agent(
            system_prompt="system prompt",
            model="some-model",
            tools={},
            tool_schemas=[],
            user_message="hello",
            max_turns=5,
        )

        self.assertIn("final_text", result)
        self.assertIn("transcript", result)
        self.assertEqual(result["final_text"], "a one-shot answer")
        self.assertIsInstance(result["transcript"], list)


if __name__ == "__main__":
    unittest.main()
