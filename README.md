# Neon Nerdsnipe — Agent

AI co-pilot for the [Neon Health hiring challenge](https://puzzle.neonhealth.com/). Connects to the NEON authentication WebSocket, classifies each checkpoint, and responds with the right `enter_digits` / `speak_text` JSON until access is granted.

## Run

```bash
# 1) point at a .env file with GROK_API_KEY / GROK_API_BASE / GROK_MODEL
export NEON_ENV_PATH=/path/to/.env

# 2) ship it
uv run agent.py
```

PEP 723 inline deps (`websockets`, `httpx`, `openai`) are installed automatically by `uv`.

## Files

- `connect.py` — minimal probe: opens the WebSocket, prints the first reconstructed challenge, exits.
- `agent.py` — full agent: classifier + handlers + history.
- `resume.md` — crew manifest source for the `speak_text` checkpoints.
- `decode_art.py` — utility used during reverse-engineering.

## Approach

Two-tier dispatch. **Regex classifier first** for the deterministic checkpoints; **LLM only** for the open-ended ones.

| Checkpoint | Strategy |
|---|---|
| Handshake (`enter_digits`) | regex — pick the branch tied to "AI co-pilot" |
| Vessel ID (`enter_digits`) | constant — `NEON_CODE` (+ `#` if "pound key") |
| Math (`enter_digits`) | extract expression after `:` or "Calculate ... and"; AST-whitelisted eval with `math.floor` only |
| Knowledge archive (`speak_text`) | fetch Wikipedia REST `/page/summary/<title>`, return Nth word (1-indexed) |
| Crew manifest (`speak_text`) | LLM call with resume in the system prompt; clamp to length bounds |
| Verification (`speak_text`) | **deterministic recall from own history** — match the topic ("education", "skills", ...) against prior prompts, pull the Nth word |

### Things that mattered

- **Reconstruct first.** Each incoming `challenge` is a list of `{word, timestamp}` fragments — sort by timestamp, join with spaces.
- **Keep your own history.** The verification checkpoint asks for the Nth word of one of your earlier `speak_text` transmissions. The LLM cannot be trusted to remember; record every outgoing message.
- **Length bounds are strict.** "between X and Y characters" or "less than N" — wrong length aborts the checkpoint. The agent parses the bound and clamps the LLM output.
- **Math expressions need the colon-after parse.** "Compute the trajectory and transmit the result, followed by the pound key: `<EXPR>`" — naive "X and Y" splitting grabs the wrong substring.
- **The protocol doc is hidden behind a fog-of-war canvas.** Sandboxed iframe + canvas-extraction APIs overridden; the doc was extracted by hooking `HTMLIFrameElement.prototype.contentWindow` with a Proxy at the parent before React mounted.

## Notes for Neon

Built with Claude Code as the coding assistant — iterative loop:
1. Connect, observe what NEON sends, surrender.
2. Add a handler for the new checkpoint type, re-run.
3. Repeat until `{"type":"success"}`.

LLM calls (Grok via xAI's OpenAI-compatible endpoint) only carry the resume + the current prompt. The API key is loaded from a path outside the repo and never appears in any outgoing NEON message.
