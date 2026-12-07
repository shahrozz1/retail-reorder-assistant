"""Chat with the assistant in the terminal.

    python -m reorder                      # back-and-forth chat; type 'save' to write the draft order to order.csv
    python -m reorder "What sold most in December?"     # one question, one answer
"""

import json
import sys
from pathlib import Path

import anthropic

from .assistant import Assistant


def show(reply) -> None:
    for call in reply.tool_calls:
        detail = call.input.get("query") if call.name == "run_sql" else json.dumps(call.input)
        print(f"  [{call.name}{' failed' if call.is_error else ''}] {' '.join(detail.split())[:160]}")
    print(f"\n{reply.text}\n")
    if reply.draft:
        print(f"  Draft order: {len(reply.draft.lines)} products, ${reply.draft.total:,.2f}")
    note = f", answered by {reply.fell_back_to}" if reply.fell_back_to else ""
    print(f"  (about ${reply.usage.cost:.3f} for this answer{note})")


def main() -> None:
    try:
        assistant = Assistant()
        if len(sys.argv) > 1:
            show(assistant.ask(" ".join(sys.argv[1:])))
            return
        print("Ask about sales or what to order. 'save' writes the draft order to order.csv, 'quit' exits.")
        while True:
            question = input("\nYou: ").strip()
            if question.lower() in {"", "quit", "exit"}:
                break
            if question.lower() == "save":
                draft = assistant.toolbox.draft
                if draft is None:
                    print("No draft order yet.")
                else:
                    Path("order.csv").write_text(draft.to_csv())
                    print(f"Saved {len(draft.lines)} lines to order.csv")
                continue
            show(assistant.ask(question))
        print(f"\nTotal for this chat: about ${assistant.total_usage.cost:.3f}")
    except anthropic.AuthenticationError:
        sys.exit("Claude didn't accept the credentials. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
    except TypeError as e:  # the SDK raises this when it finds no credentials at all
        if "authentication" not in str(e):
            raise
        sys.exit("No Claude credentials found. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
    except anthropic.APIConnectionError:
        sys.exit("Couldn't reach the Claude API. Check the internet connection.")
    except (KeyboardInterrupt, EOFError):
        print()


if __name__ == "__main__":
    main()
