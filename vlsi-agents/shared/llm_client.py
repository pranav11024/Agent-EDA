import os
import openai
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

class RateLimitError(Exception):
    """Custom exception raised on OpenRouter HTTP 429 Rate Limit."""
    pass

class LLMTimeoutError(Exception):
    """
    Raised when the LLM request exceeds REQUEST_TIMEOUT_SECONDS without
    responding. Free-tier router models (e.g. openrouter/free) can fall back
    through many backend providers internally on a single request; without a
    bounded client-side timeout, a slow/stuck fallback chain hangs silently
    for up to the SDK's default of 600s with zero feedback. This surfaces
    that as a clear, retryable error instead.
    """
    pass

REQUEST_TIMEOUT_SECONDS = 120.0

def chat(messages: list, tools: list = None, model: str = None) -> any:
    """
    Thin wrapper around the OpenAI python client pointed at OpenRouter.

    Args:
        messages: List of chat messages in OpenAI format.
        tools: List of tool schemas in OpenAI format.
        model: Model name string.

    Returns:
        The raw response from the client.chat.completions.create call.
    """
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY environment variable is not set in the environment or .env file.")

    client = openai.OpenAI(
        api_key=api_key,
        base_url="https://openrouter.ai/api/v1",
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    kwargs = {
        "model": model or "google/gemini-2.5-pro",
        "messages": messages
    }

    # Only include tools if they are provided and non-empty
    if tools:
        kwargs["tools"] = tools

    try:
        response = client.chat.completions.create(**kwargs)
        return response
    except openai.APITimeoutError as e:
        raise LLMTimeoutError(
            f"LLM request timed out after {REQUEST_TIMEOUT_SECONDS:.0f}s with no response "
            f"(the model/provider may be overloaded or stuck) - try again."
        ) from e
    except openai.RateLimitError as e:
        raise RateLimitError("Rate limit exceeded (HTTP 429) on OpenRouter free tier.") from e
    except openai.APIStatusError as e:
        if e.status_code == 429:
            raise RateLimitError("Rate limit exceeded (HTTP 429) on OpenRouter free tier.") from e
        raise e
