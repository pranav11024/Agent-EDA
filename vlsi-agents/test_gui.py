import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import interface.gui as gui
from interface.gui import _respond
from master_agent.session import MasterSession


def _text_response(text):
    message = SimpleNamespace(role="assistant", content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _final(message, history, session):
    # _respond is a generator (it can yield "still working" heartbeats before
    # the real answer -- see HEARTBEAT_SECONDS/GIVE_UP_SECONDS in gui.py) --
    # tests only care about the last yielded (text, session) pair, regardless
    # of whether any heartbeats fired before it (a mocked instant response
    # normally finishes before the first heartbeat, but that timing isn't
    # guaranteed, so always take the last value rather than assuming exactly
    # one yield).
    *_, last = _respond(message, history, session)
    return last


class TestGuiRespond(unittest.TestCase):
    @patch("shared.agent_loop.llm_client.chat")
    def test_creates_a_session_when_state_is_none(self, mock_chat):
        # gr.State starts a fresh browser session at None (see build_demo) --
        # _respond must build a real MasterSession on first use rather than
        # crashing on session.send().
        mock_chat.side_effect = [_text_response("hello")]

        text, session = _final("hi", [], None)

        self.assertEqual(text, "hello")
        self.assertIsInstance(session, MasterSession)

    @patch("shared.agent_loop.llm_client.chat")
    def test_returned_session_is_the_same_object_passed_in(self, mock_chat):
        # This is the actual bug this test guards against: Gradio must be
        # able to feed the exact object _respond returns back in as the next
        # call's `session` argument and have it still be a real MasterSession
        # (not silently reverted to something else, e.g. the raw factory
        # function that used to live in gr.State's initial value).
        mock_chat.side_effect = [
            _text_response("first reply"),
            _text_response("second reply"),
        ]

        _, session = _final("first message", [], None)
        text2, session2 = _final("second message", [], session)

        self.assertIs(session2, session)
        self.assertEqual(text2, "second reply")
        # Conversation actually accumulated on the SAME session (system,
        # user1, assistant1, user2, assistant2) rather than starting fresh.
        self.assertEqual(len(session._session.messages), 5)

    @patch("shared.agent_loop.llm_client.chat")
    def test_rate_limit_error_still_returns_the_session(self, mock_chat):
        from shared.llm_client import RateLimitError
        mock_chat.side_effect = RateLimitError("rate limited")

        text, session = _final("hi", [], None)

        self.assertIn("rate limit", text.lower())
        self.assertIsInstance(session, MasterSession)

    def test_slow_response_yields_heartbeat_before_final_answer(self):
        # Reproduces the actual bug report: a slow-but-working multi-step
        # delegation looked identical to a hang because the GUI showed
        # nothing at all until the very end. With HEARTBEAT_SECONDS patched
        # tiny, a session.send() that takes a bit longer than one heartbeat
        # interval must yield at least one "still working" update before the
        # real answer, not go silent the whole time.
        session = MasterSession.__new__(MasterSession)  # bypass __init__, we only need .send

        def slow_send(message):
            time.sleep(0.15)
            return {"final_text": "the real answer"}

        session.send = slow_send

        with patch.object(gui, "HEARTBEAT_SECONDS", 0.05), patch.object(gui, "GIVE_UP_SECONDS", 10):
            yields = list(_respond("hi", [], session))

        texts = [t for t, _ in yields]
        self.assertEqual(texts[-1], "the real answer")
        self.assertTrue(len(texts) > 1, "expected at least one heartbeat before the final answer")
        self.assertTrue(any("Still working" in t for t in texts[:-1]))

    def test_gives_up_after_threshold_with_clear_message_not_a_silent_hang(self):
        # A request that never returns within GIVE_UP_SECONDS must produce a
        # clear "this may be stuck" message rather than yielding heartbeats
        # forever with no way for the user to tell it apart from a real hang.
        session = MasterSession.__new__(MasterSession)

        def never_returns(message):
            time.sleep(0.5)  # much longer than the patched GIVE_UP_SECONDS below
            return {"final_text": "too late"}

        session.send = never_returns

        with patch.object(gui, "HEARTBEAT_SECONDS", 0.05), patch.object(gui, "GIVE_UP_SECONDS", 0.1):
            yields = list(_respond("hi", [], session))

        last_text, _ = yields[-1]
        self.assertIn("stuck", last_text.lower())


if __name__ == "__main__":
    unittest.main()
