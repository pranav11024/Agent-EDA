import os
import sys
import time
import threading
from dotenv import load_dotenv

# Add project root (one level up from interface/gui.py) to sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Load environment variables
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

import gradio as gr

from master_agent.session import MasterSession
from shared.llm_client import RateLimitError, LLMTimeoutError

# A single .send() can involve many LLM round-trips (the master's own
# reasoning, plus a delegated agent's own internal tool loop) -- each
# individual API call is bounded by llm_client's REQUEST_TIMEOUT_SECONDS
# (120s), but that does not bound the CUMULATIVE wall time across a whole
# chain of them, especially with a free-tier model that can internally retry
# through several backend providers per call. Without any visible feedback
# during that stretch, a legitimately slow (but working) multi-minute
# delegation looks identical to a truly hung request. HEARTBEAT_SECONDS
# controls how often the chat bubble is updated with a "still working"
# status so the two are distinguishable; GIVE_UP_SECONDS is how long to keep
# waiting before reporting a likely-stuck request instead of waiting forever
# (the worker thread is left running as a daemon either way -- there is no
# safe way to forcibly cancel a call mid-flight, so if it does eventually
# finish after this, the answer is simply not shown for this turn).
HEARTBEAT_SECONDS = 5
GIVE_UP_SECONDS = 600

def _respond(message: str, history: list, session: MasterSession):
    # `history` is Gradio's own display history and is intentionally ignored:
    # session.messages (system/tool-call/tool-result messages Gradio never
    # renders) is the sole source of truth for the LLM's conversation context.
    #
    # session is returned alongside the response text (wired to session_state
    # via additional_outputs below) so Gradio writes the exact same object
    # back into state for the next turn -- relying on gr.State's callable-
    # value-factory to silently persist a mutated object across turns was
    # unreliable in practice (it surfaced as the state reverting to the bare
    # factory function on a later turn, raising AttributeError on .send()).
    # Building explicitly here on first use (session is None) and always
    # returning it is the same fix either way: never assume identity carried
    # over implicitly.
    if session is None:
        session = MasterSession()

    outcome = {}

    def worker():
        try:
            outcome["result"] = session.send(message)
        except RateLimitError:
            outcome["error"] = "OpenRouter free-tier rate limit hit, try again in a moment."
        except LLMTimeoutError as e:
            outcome["error"] = str(e)
        except Exception as e:
            outcome["error"] = f"Something went wrong: {e}"

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    elapsed = 0
    while thread.is_alive():
        thread.join(timeout=HEARTBEAT_SECONDS)
        if not thread.is_alive():
            break
        elapsed += HEARTBEAT_SECONDS
        if elapsed >= GIVE_UP_SECONDS:
            yield (
                f"_Still no response after {elapsed // 60} minutes — this request may be stuck "
                f"(the free-tier model can be slow, but this is unusually long). It's still running "
                f"in the background; you can keep waiting, or send a new message to try again._"
            ), session
            return
        yield f"_Still working... ({elapsed}s elapsed — delegated agents can take a while on the free tier)_", session

    if "error" in outcome:
        yield outcome["error"], session
    else:
        yield outcome["result"]["final_text"], session

def build_demo() -> gr.Blocks:
    # fill_height makes the whole page use the browser viewport's height, and
    # the chatbot's own height is set tall (with resizable=True so it can be
    # dragged further) so the message history is much more visible than the
    # cramped default -- this was the specific ask, not a general layout redo.
    with gr.Blocks(title="VLSI Multi-Agent Assistant", fill_height=True) as demo:
        gr.Markdown("# VLSI Multi-Agent Assistant")
        session_state = gr.State(None)
        gr.ChatInterface(
            fn=_respond,
            additional_inputs=[session_state],
            additional_outputs=[session_state],
            chatbot=gr.Chatbot(height="75vh", resizable=True),
        )
    return demo

if __name__ == "__main__":
    demo = build_demo()
    demo.launch()
