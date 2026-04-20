"""Minimal connect test — open the NEON WebSocket, print every frame, no responses."""
# /// script
# dependencies = ["websockets>=13"]
# ///
import asyncio, json, sys
import websockets

URL = "wss://neonhealth.software/agent-puzzle/challenge"
NEON_CODE = "f916d882d9cb56be"


def reconstruct(fragments):
    return " ".join(f["word"] for f in sorted(fragments, key=lambda f: f["timestamp"]))


async def main():
    print(f"[connect] {URL}")
    async with websockets.connect(URL) as ws:
        print("[open]")
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw) if isinstance(raw, str) else raw
                print(f"\n[recv] {json.dumps(msg, indent=2)[:600]}")
                if isinstance(msg, dict) and msg.get("type") == "challenge":
                    frags = msg.get("message", [])
                    if isinstance(frags, list):
                        print(f"[reconstructed] {reconstruct(frags)}")
                if isinstance(msg, dict) and msg.get("type") in ("success", "error"):
                    print("[terminal — exiting]")
                    break
        except websockets.ConnectionClosed as e:
            print(f"[closed] code={e.code} reason={e.reason}")


if __name__ == "__main__":
    asyncio.run(main())
