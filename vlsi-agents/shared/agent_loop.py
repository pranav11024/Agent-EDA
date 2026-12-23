import json

try:
    from . import llm_client
except ImportError:
    import llm_client

class AgentSession:
    """
    Resumable tool-use session against llm_client.chat. Unlike a one-shot call,
    self.messages persists across multiple .send() calls, so a conversation
    (including the agent asking a clarifying question and the caller answering
    it later via another .send()) continues with full prior context.
    """

    def __init__(self, system_prompt: str, model: str,
                 tools: dict[str, callable], tool_schemas: list,
                 max_turns: int = 25):
        """
        Args:
            system_prompt: The developer system prompt.
            model: The model name to use on OpenRouter.
            tools: A dictionary of callable Python functions mapped by their tool names.
            tool_schemas: The list of OpenAI-style tool schemas.
            max_turns: Maximum number of LLM/tool-call round trips allowed per .send() call.
        """
        self.messages = [{"role": "system", "content": system_prompt}]
        self.model = model
        self.tools = tools
        self.tool_schemas = tool_schemas
        self.max_turns = max_turns

    def send(self, user_message: str) -> dict:
        """
        Append a user message to this session's conversation and run the
        tool-use loop until the model responds with no further tool calls (or
        max_turns is exhausted).

        Returns:
            A dictionary containing "final_text" and "transcript" (the latter
            reflects the full conversation so far, not just this turn).
        """
        self.messages.append({"role": "user", "content": user_message})

        final_text = ""

        for turn in range(self.max_turns):
            # Call the LLM
            response = llm_client.chat(messages=self.messages, tools=self.tool_schemas, model=self.model)
            if not getattr(response, "choices", None):
                raise RuntimeError(
                    "OpenRouter returned an empty response (no choices) - this is usually a "
                    "transient free-tier provider hiccup. Try running again."
                )
            choice = response.choices[0]
            message = choice.message

            # Append assistant response to message history (API needs this before we append tool responses)
            self.messages.append(message)

            # Check for tool calls
            tool_calls = getattr(message, "tool_calls", None)
            if not tool_calls:
                final_text = message.content or ""
                break

            # Execute tool calls
            for tool_call in tool_calls:
                name = tool_call.function.name
                args_str = tool_call.function.arguments

                print(f"\n[Tool Call] {name}({args_str})")

                # Parse arguments
                try:
                    args = json.loads(args_str) if args_str else {}
                except Exception as e:
                    tool_result = f"Error parsing arguments as JSON: {str(e)}"
                    print(f"[Tool Result] Error: {tool_result}")
                    # The malformed args_str is still sitting in the assistant
                    # message we just appended to self.messages (same object,
                    # by reference) -- left as-is, some providers (confirmed
                    # via OpenRouter: Cohere/Nvidia backends) reject the
                    # ENTIRE conversation on the *next* round-trip with
                    # "tool arguments must be a stringified JSON object",
                    # since they validate historical tool_calls too, not just
                    # our own client-side parse. That would permanently
                    # poison this session after a single bad tool call from
                    # the model. Overwrite it with valid placeholder JSON so
                    # the conversation stays resendable -- the tool result
                    # below still tells the model its JSON was invalid, so it
                    # can retry with corrected arguments on its own.
                    try:
                        tool_call.function.arguments = "{}"
                    except Exception:
                        pass
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": name,
                        "content": tool_result
                    })
                    continue

                # Execute the tool
                if name not in self.tools:
                    tool_result = f"Error: Tool '{name}' not found."
                else:
                    try:
                        result = self.tools[name](**args)
                        if isinstance(result, (dict, list)):
                            tool_result = json.dumps(result)
                        else:
                            tool_result = str(result)
                    except Exception as e:
                        tool_result = f"Error executing tool: {str(e)}"

                # Print the tool result (truncate if too long for cleaner output)
                print(f"[Tool Result] {tool_result[:500]}..." if len(tool_result) > 500 else f"[Tool Result] {tool_result}")

                # Append tool result
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": name,
                    "content": tool_result
                })
        else:
            # If we exited the loop naturally without breaking (i.e. hit max_turns)
            for msg in reversed(self.messages):
                # Try to grab the last assistant text content
                if getattr(msg, "role", None) == "assistant" and getattr(msg, "content", None):
                    final_text = msg.content
                    break
                elif isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("content"):
                    final_text = msg["content"]
                    break

        return {
            "final_text": final_text,
            "transcript": self._serialize_transcript()
        }

    def _serialize_transcript(self) -> list:
        # Convert messages to serializable transcript of dicts
        transcript = []
        for msg in self.messages:
            if isinstance(msg, dict):
                transcript.append(msg)
            else:
                d = {"role": msg.role, "content": msg.content}
                if getattr(msg, "tool_calls", None):
                    d["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": tc.type,
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments
                            }
                        } for tc in msg.tool_calls
                    ]
                transcript.append(d)
        return transcript

def run_agent(system_prompt: str, model: str,
              tools: dict[str, callable], tool_schemas: list, user_message: str,
              max_turns: int = 25) -> dict:
    """
    One-shot tool-use loop against llm_client.chat. Thin wrapper around
    AgentSession for callers that only need a single request/response and
    don't need to hold the session open for follow-up turns.

    Args:
        system_prompt: The developer system prompt.
        model: The model name to use on OpenRouter.
        tools: A dictionary of callable Python functions mapped by their tool names.
        tool_schemas: The list of OpenAI-style tool schemas.
        user_message: The initial user prompt.
        max_turns: Maximum number of turns allowed in the interaction.

    Returns:
        A dictionary containing "final_text" and "transcript".
    """
    session = AgentSession(system_prompt, model, tools, tool_schemas, max_turns=max_turns)
    return session.send(user_message)
