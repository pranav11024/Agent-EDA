import unittest
from unittest.mock import patch, MagicMock

import openai

from shared.llm_client import chat, LLMTimeoutError, RateLimitError, REQUEST_TIMEOUT_SECONDS


class TestLLMClient(unittest.TestCase):
    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    @patch("shared.llm_client.openai.OpenAI")
    def test_client_configured_with_bounded_timeout(self, mock_openai_cls):
        mock_client = MagicMock()
        mock_openai_cls.return_value = mock_client
        mock_client.chat.completions.create.return_value = "ok"

        chat(messages=[{"role": "user", "content": "hi"}])

        _, kwargs = mock_openai_cls.call_args
        self.assertEqual(kwargs.get("timeout"), REQUEST_TIMEOUT_SECONDS)
        self.assertLess(REQUEST_TIMEOUT_SECONDS, 600)  # must be well under the SDK's silent 600s default

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    @patch("shared.llm_client.openai.OpenAI")
    def test_api_timeout_converted_to_llm_timeout_error(self, mock_openai_cls):
        mock_client = MagicMock()
        mock_openai_cls.return_value = mock_client
        mock_client.chat.completions.create.side_effect = openai.APITimeoutError(request=MagicMock())

        with self.assertRaises(LLMTimeoutError) as ctx:
            chat(messages=[{"role": "user", "content": "hi"}])
        self.assertIn("timed out", str(ctx.exception))

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    @patch("shared.llm_client.openai.OpenAI")
    def test_rate_limit_still_converted_to_rate_limit_error(self, mock_openai_cls):
        mock_client = MagicMock()
        mock_openai_cls.return_value = mock_client
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_client.chat.completions.create.side_effect = openai.RateLimitError(
            message="rate limited", response=mock_response, body=None
        )

        with self.assertRaises(RateLimitError):
            chat(messages=[{"role": "user", "content": "hi"}])


if __name__ == "__main__":
    unittest.main()
