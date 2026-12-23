import os
import sys
import uuid
from dotenv import load_dotenv

# Add project root (one level up from interface/cli.py) to sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Load environment variables
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from master_agent.session import MasterSession
from shared.llm_client import RateLimitError, LLMTimeoutError

EXIT_COMMANDS = {"exit", "quit", ":q"}

def main():
    session = MasterSession(conversation_id=str(uuid.uuid4()))
    print("VLSI multi-agent assistant. Type 'exit' to quit.")
    print(f"(conversation id: {session.conversation_id})")
    print("-" * 60)

    while True:
        try:
            user_text = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break

        if not user_text:
            continue
        if user_text.lower() in EXIT_COMMANDS:
            print("Exiting.")
            break

        # Input is not read again (the loop is blocked on session.send()) until
        # a response comes back, so the user can't submit another prompt while
        # the agent is busy.
        try:
            result = session.send(user_text)
        except RateLimitError:
            print("\nAgent: OpenRouter free-tier rate limit hit, try again in a moment.")
            continue
        except LLMTimeoutError as e:
            print(f"\nAgent: {e}")
            continue
        except Exception as e:
            print(f"\nAgent: Something went wrong: {e}")
            continue

        print(f"\nAgent: {result['final_text']}")

if __name__ == "__main__":
    main()
