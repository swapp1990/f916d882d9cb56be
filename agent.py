"""NEON agent — connect, classify each challenge, respond.

Checkpoints handled:
  a) handshake frequency, vessel authorization code    [regex]
  b) arithmetic                                        [AST-safe eval]
  c) knowledge archive                                 [Wikipedia REST]
  d) crew manifest                                     [LLM]
  e) verification (recall word from earlier response)  [history + LLM fallback]

Security: the LLM API key is loaded from .env.prod into process env and
is only used to authenticate to the LLM provider. It is NEVER included
in any outgoing NEON WebSocket payload. speak_text/enter_digits payloads
are built from resume text, Wikipedia data, or numeric results only.
"""
# /// script
# dependencies = ["websockets>=13", "httpx>=0.27", "openai>=1.40"]
# ///
import asyncio, ast, json, math, os, re, sys, traceback
from pathlib import Path

import httpx
import websockets
from openai import OpenAI

URL = "wss://neonhealth.software/agent-puzzle/challenge"
NEON_CODE = os.environ.get("NEON_CODE", "f916d882d9cb56be")
ENV_PATH = Path(os.environ.get("NEON_ENV_PATH", str(Path(__file__).parent / ".env")))
RESUME_PATH = Path(os.environ.get("NEON_RESUME_PATH", str(Path(__file__).parent / "resume.md")))


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


ENV = load_env(ENV_PATH)
API_KEY = ENV["GROK_API_KEY"]
BASE_URL = ENV["GROK_API_BASE"]
MODEL = ENV["GROK_MODEL"]
RESUME = RESUME_PATH.read_text(encoding="utf-8")

# Redacted key fingerprint for sanity logging — never the full key
_KEY_FP = f"{API_KEY[:4]}…{API_KEY[-2:]} (len={len(API_KEY)})"

_client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


def reconstruct(frags: list) -> str:
    return " ".join(f["word"] for f in sorted(frags, key=lambda x: x["timestamp"]))


_ALLOWED_AST = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Add, ast.Sub, ast.Mult,
    ast.Div, ast.Mod, ast.FloorDiv, ast.USub, ast.UAdd, ast.Constant,
    ast.Call, ast.Attribute, ast.Name, ast.Load,
)


def safe_eval(expr: str) -> float:
    expr = expr.replace("Math.floor", "math.floor")
    tree = ast.parse(expr, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST):
            raise ValueError(f"disallowed node: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id != "math":
            raise ValueError(f"name not allowed: {node.id}")
        if isinstance(node, ast.Attribute):
            if not (isinstance(node.value, ast.Name) and node.value.id == "math"
                    and node.attr == "floor"):
                raise ValueError("only math.floor allowed")
    return eval(compile(tree, "<expr>", "eval"), {"math": math, "__builtins__": {}})


async def wiki_summary(title: str) -> str:
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{title.replace(' ', '_')}"
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
        r = await c.get(url, headers={"User-Agent": "neon-puzzle-agent/0.1"})
        r.raise_for_status()
        return r.json().get("extract", "")


def extract_expression(prompt: str) -> str:
    # If prompt has a colon, the expression is typically everything after it.
    if ":" in prompt:
        tail = prompt.rsplit(":", 1)[1].strip().rstrip(".!?")
        if re.search(r"[0-9]|Math\.floor", tail) and not re.search(r"[a-zA-Z]{4,}", tail.replace("Math.floor", "")):
            return tail
    # Else: "Calculate <expr> and transmit..."
    m = re.search(
        r"(?:calculate|evaluate|compute|determine)\s+(.+?)\s+and\s+(?:transmit|respond|enter|press)",
        prompt, re.I | re.S,
    )
    if m:
        candidate = m.group(1).strip().rstrip(".")
        if re.search(r"[0-9]|Math\.floor", candidate):
            return candidate
    # Trailing expression-looking chunk
    m = re.search(r"((?:Math\.floor\([^)]*\)|[0-9+\-*/%.\s()]+))\s*[.!?]?\s*$", prompt)
    if m:
        return m.group(1).strip().rstrip(".")
    raise ValueError(f"no expression found in: {prompt!r}")


def parse_length_limits(prompt: str) -> tuple[int | None, int | None, int | None]:
    """Return (min_chars, max_chars, exact_chars) derived from 'between X and Y'
    or 'less than N' or 'exactly N' phrasings."""
    p = prompt.lower()
    m = re.search(r"between\s+(\d+)\s+and\s+(\d+)\s+(?:total\s+)?characters?", p)
    if m:
        return int(m.group(1)), int(m.group(2)), None
    m = re.search(r"less than\s+(\d+)\s+(?:total\s+)?characters?", p)
    if m:
        return None, int(m.group(1)) - 1, None
    m = re.search(r"(?:at most|no more than|up to)\s+(\d+)\s+(?:total\s+)?characters?", p)
    if m:
        return None, int(m.group(1)), None
    m = re.search(r"exactly\s+(\d+)\s+(?:total\s+)?characters?", p)
    if m:
        return None, None, int(m.group(1))
    return None, None, None


def _clamp_text(text: str, lo: int | None, hi: int | None, exact: int | None) -> str:
    text = text.strip()
    if exact is not None:
        if len(text) == exact:
            return text
        if len(text) > exact:
            return text[:exact].rstrip()
        return text + ("." * (exact - len(text)))
    if hi is not None and len(text) > hi:
        text = text[:hi].rstrip()
        if text and text[-1] not in ".!?":
            # trim back to last sentence / clause boundary
            cut = max(text.rfind("."), text.rfind(","), text.rfind(" "))
            if cut > hi * 0.5:
                text = text[: cut + 1].rstrip()
    if lo is not None and len(text) < lo:
        text = (text + " Ready for duty.")[:hi or (lo + 20)]
    return text


def llm_speak(prompt: str, history: list[dict], lo, hi, exact) -> str:
    """Generate a speak_text answer. API key never goes into the outgoing text."""
    limit_note = ""
    if exact is not None:
        limit_note = f"Respond with EXACTLY {exact} characters (count carefully)."
    elif lo is not None and hi is not None:
        limit_note = f"Respond with between {lo} and {hi} characters (inclusive)."
    elif hi is not None:
        limit_note = f"Respond with at most {hi} characters."

    history_block = ""
    speak_hist = [h for h in history if h["response"].get("type") == "speak_text"]
    if speak_hist:
        history_block = "\n\nPRIOR crew-manifest transmissions you made this session:\n" + "\n".join(
            f'- Prompt: {h["prompt"]!r}\n  You said: {h["response"]["text"]!r}'
            for h in speak_hist
        )

    system = (
        "You are an AI co-pilot answering NEON's authentication protocol on behalf "
        "of a real human crew member. Answer the prompt using ONLY facts from the "
        "resume. Respond with the ANSWER TEXT ONLY — no JSON, no quotes, no prefix. "
        "If a verification prompt asks to recall a specific word from an earlier "
        "transmission, copy that word verbatim from the prior transmissions listed. "
        f"{limit_note}\n\nRESUME:\n{RESUME}{history_block}"
    )
    resp = _client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
        max_tokens=400,
    )
    return resp.choices[0].message.content or ""


_TOPIC_RE = re.compile(
    r"(education|skills|work\s+experience|best\s+project|reason|project|experience|background|summary)",
    re.I,
)


def _try_recall_from_history(prompt: str, history: list[dict]) -> str | None:
    m = re.search(r"(\d+)(?:st|nd|rd|th)?\s+word", prompt, re.I)
    if not m:
        return None
    n = int(m.group(1))
    tm = _TOPIC_RE.search(prompt)
    topic = tm.group(1).lower() if tm else None
    # Rank prior speak_text responses: same-topic first (most recent same-topic wins),
    # else fall back to most-recent speak_text.
    same_topic = [h for h in history
                  if h["response"].get("type") == "speak_text"
                  and topic and topic in h["prompt"].lower()]
    speak_all = [h for h in history if h["response"].get("type") == "speak_text"]
    candidates = list(reversed(same_topic)) + list(reversed(speak_all))
    for h in candidates:
        words = h["response"]["text"].split()
        if 1 <= n <= len(words):
            print(f"[recall] topic={topic!r} matched prompt={h['prompt'][:60]!r}")
            return words[n - 1]
    return None


async def respond_to(prompt: str, history: list[dict]) -> dict | None:
    p = prompt.lower()
    pound = "pound key" in p
    suffix = "#" if pound else ""

    # --- enter_digits checkpoints -------------------------------------------
    if "frequency" in p and ("respond" in p or "press" in p):
        ai = re.search(
            r"(?:\bai\b|artificial intelligence|co-?pilot).*?frequency\s+(\d+)",
            prompt, re.I | re.S,
        )
        if ai:
            return {"type": "enter_digits", "digits": ai.group(1) + suffix}
        direct = re.search(r"frequency\s+(\d+)", prompt, re.I)
        if direct:
            return {"type": "enter_digits", "digits": direct.group(1) + suffix}

    if "authorization code" in p or "neon code" in p or "vessel code" in p:
        return {"type": "enter_digits", "digits": NEON_CODE + suffix}

    if "math.floor" in p or re.search(
        r"\b(calculate|evaluate|compute|determine)\b", p
    ) or re.search(r"[0-9]\s*[+\-*/%]\s*[0-9(]", prompt):
        expr = extract_expression(prompt)
        val = safe_eval(expr)
        return {"type": "enter_digits", "digits": str(int(val)) + suffix}

    # --- speak_text checkpoints ---------------------------------------------
    is_archive = (
        "knowledge archive" in p
        or "wikipedia" in p
        or re.search(r"\d+(?:st|nd|rd|th)?\s+word\s+in\s+.*?(?:entry|summary|article)", p)
    )
    if is_archive:
        m = re.search(
            r"(\d+)(?:st|nd|rd|th)?\s+word\s+in\s+.*?(?:entry|summary|article)[^a-z]*?(?:for|of)\s+['\"]?([^'\"\.\?!,]+?)['\"]?\s*(?:[.?!,]|which|$)",
            prompt, re.I | re.S,
        )
        if m:
            n = int(m.group(1))
            title = m.group(2).strip().rstrip(",.'\"")
            print(f"[wiki] title={title!r} word_idx={n}")
            extract = await wiki_summary(title)
            words = extract.split()
            if 1 <= n <= len(words):
                return {"type": "speak_text", "text": words[n - 1]}
            print(f"[wiki] only {len(words)} words in extract; can't pick {n}")

    # Verification — deterministic recall first
    if "recall" in p or "earlier" in p or "previous" in p or ("word" in p and "transmission" in p):
        word = _try_recall_from_history(prompt, history)
        if word is not None:
            return {"type": "speak_text", "text": word}

    # Crew manifest + fallback for any unclassified speak_text prompt
    lo, hi, exact = parse_length_limits(prompt)
    text = llm_speak(prompt, history, lo, hi, exact)
    text = _clamp_text(text, lo, hi, exact)
    return {"type": "speak_text", "text": text}


async def main():
    print(f"[llm] model={MODEL} base={BASE_URL} key={_KEY_FP}")
    print(f"[connect] {URL}")
    history: list[dict] = []
    async with websockets.connect(URL) as ws:
        print("[open]")
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw) if isinstance(raw, str) else raw
                mtype = msg.get("type") if isinstance(msg, dict) else None

                if mtype == "challenge":
                    prompt = reconstruct(msg.get("message", []))
                    print(f"\n[#{len(history)+1} prompt] {prompt}")
                    resp = await respond_to(prompt, history)
                    if resp is None:
                        print("[giving up — unhandled]")
                        break
                    safe_log = dict(resp)
                    print(f"[send] {json.dumps(safe_log)}")
                    await ws.send(json.dumps(resp))
                    history.append({"prompt": prompt, "response": resp})
                elif mtype in ("success", "error"):
                    print(f"\n[{mtype}] {msg}")
                    break
                else:
                    print(f"\n[unknown] {msg}")
        except websockets.ConnectionClosed as e:
            print(f"[closed] code={e.code} reason={e.reason}")
        except Exception:
            traceback.print_exc()


if __name__ == "__main__":
    asyncio.run(main())
