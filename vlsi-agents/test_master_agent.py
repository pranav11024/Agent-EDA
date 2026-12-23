import os
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agents.registry import REGISTRY
from master_agent.session import MasterSession, PROJECT_ROOT


def _text_response(text):
    message = SimpleNamespace(role="assistant", content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class TestMasterSession(unittest.TestCase):
    def test_system_prompt_contains_every_registered_agent_name(self):
        session = MasterSession()
        system_prompt = session._session.messages[0]["content"]
        for spec in REGISTRY:
            self.assertIn(spec.name, system_prompt)

    def test_system_prompt_forbids_conflating_replies_across_agents(self):
        # Regression guard for a real observed bug: the master delegated to
        # openroad_agent after the user replied "use the default" to
        # synth_agent's library question -- treating an answer to one
        # agent's question as consent to skip ahead to a different agent's
        # stage entirely. This doesn't test LLM compliance (that's not
        # something a unit test can guarantee), just that the guardrail
        # instruction hasn't silently regressed out of the prompt.
        session = MasterSession()
        system_prompt = session._session.messages[0]["content"]
        self.assertIn("NEVER, by itself, authorization to skip ahead", system_prompt)
        self.assertIn("the reply back to the SAME agent that asked the question", system_prompt)

    def test_placeholder_agent_never_calls_build(self):
        from agents.registry import AgentSpec

        def _raise_if_called(_workdir):
            raise AssertionError("placeholder spec's build() must never be called")

        fake_spec = AgentSpec(
            name="fake_placeholder_agent",
            description="A fake placeholder agent for this test.",
            status="placeholder",
            build=_raise_if_called,
        )

        session = MasterSession()
        with patch("master_agent.session.get_agent_spec", return_value=fake_spec):
            # If the placeholder short-circuit were broken, this call would
            # invoke fake_spec.build() and raise instead of returning the
            # canned "not yet implemented" message.
            result = session._delegate_to_agent("fake_placeholder_agent", "run timing analysis")
        self.assertIn("not yet implemented", result)
        self.assertNotIn("fake_placeholder_agent", session._sub_sessions)

    def test_unknown_agent_name_returns_error_without_raising(self):
        session = MasterSession()
        result = session._delegate_to_agent("does_not_exist", "do something")
        self.assertIn("not a registered agent", result)

    @patch("shared.agent_loop.llm_client.chat")
    def test_same_agent_name_reuses_same_sub_session(self, mock_chat):
        mock_chat.side_effect = [
            _text_response("first sub-agent reply"),
            _text_response("second sub-agent reply"),
        ]

        session = MasterSession()

        result1 = session._delegate_to_agent("synth_agent", "synthesize testcases/and_gate.v top and_gate")
        self.assertEqual(result1, "first sub-agent reply")
        self.assertIn("synth_agent", session._sub_sessions)
        sub_session_after_first_call = session._sub_sessions["synth_agent"]

        result2 = session._delegate_to_agent("synth_agent", "how many DFFs does it have?")
        self.assertEqual(result2, "second sub-agent reply")

        # Same underlying AgentSession object reused, not recreated.
        self.assertIs(session._sub_sessions["synth_agent"], sub_session_after_first_call)

        # Its conversation grew across both delegate calls (system, user1,
        # assistant1, user2, assistant2), proving context carried over.
        self.assertEqual(len(sub_session_after_first_call.messages), 5)

    @patch("shared.agent_loop.llm_client.chat")
    def test_file_paths_are_copied_into_sub_agent_workdir(self, mock_chat):
        mock_chat.side_effect = [_text_response("ok, got the file")]

        session = MasterSession()
        session._delegate_to_agent(
            "synth_agent", "synthesize it, top module and_gate",
            file_paths=["testcases/and_gate.v"],
        )

        workdir = os.path.join(PROJECT_ROOT, "sessions", session.conversation_id)
        copied_path = os.path.join(workdir, "and_gate.v")
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)

        self.assertTrue(os.path.exists(copied_path))

        # The augmented task text (what the sub-agent actually saw) should
        # tell it the file is available under that exact filename.
        sub_session = session._sub_sessions["synth_agent"]
        sent_task = sub_session.messages[1]["content"]
        self.assertIn("and_gate.v", sent_task)

    @patch("shared.agent_loop.llm_client.chat")
    def test_missing_file_path_is_reported_not_silently_dropped(self, mock_chat):
        mock_chat.side_effect = [_text_response("couldn't find it")]

        session = MasterSession()
        session._delegate_to_agent(
            "synth_agent", "synthesize it",
            file_paths=["does/not/exist.v"],
        )

        workdir = os.path.join(PROJECT_ROOT, "sessions", session.conversation_id)
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)

        sub_session = session._sub_sessions["synth_agent"]
        sent_task = sub_session.messages[1]["content"]
        self.assertIn("could not be found", sent_task)
        self.assertIn("does/not/exist.v", sent_task)

    @patch("shared.agent_loop.llm_client.chat")
    def test_different_agents_in_same_conversation_share_one_workdir(self, mock_chat):
        # Regression guard for the old behavior: synth_agent and openroad_agent
        # each got their OWN directory (agents/<name>/work/sessions/<id>/),
        # so a netlist synth_agent wrote had to be re-copied before
        # openroad_agent could see it. They must now share a single directory
        # per conversation, keyed only by conversation_id.
        mock_chat.side_effect = [
            _text_response("synth done"),
            _text_response("openroad done"),
        ]

        session = MasterSession()
        session._delegate_to_agent("synth_agent", "synthesize and_gate")
        session._delegate_to_agent("openroad_agent", "load the synthesized design")

        workdir = os.path.join(PROJECT_ROOT, "sessions", session.conversation_id)
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)

        synth_tools = session._sub_sessions["synth_agent"].tools
        openroad_tools = session._sub_sessions["openroad_agent"].tools
        self.assertEqual(synth_tools["read_file"].keywords["workdir"], workdir)
        self.assertEqual(openroad_tools["read_file"].keywords["workdir"], workdir)


if __name__ == "__main__":
    unittest.main()
