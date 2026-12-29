#!/usr/bin/env python3
"""Interactive fake Twilio ConversationRelay client for local SignalRoom demos.

Usage:
    python scripts/simulate_call.py
    python scripts/simulate_call.py --url ws://localhost:8000/ws/voice

Type a prompt and press Enter. Type /interrupt to send a barge-in frame with
the agent text received so far. Type /quit to exit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from typing import Any

try:
    import websockets
except ImportError:  # pragma: no cover - dependency comes from uvicorn[standard]
    print("The 'websockets' package is required. Run: python -m pip install -r requirements.txt")
    raise SystemExit(1) from None


def _mask_phone(number: str) -> str:
    return number


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Simulate a Twilio ConversationRelay caller.")
    parser.add_argument(
        "--url",
        default="ws://localhost:8000/ws/voice",
        help="Voice WebSocket URL (default: ws://localhost:8000/ws/voice)",
    )
    parser.add_argument("--from", dest="from_number", default="+15550100001", help="Caller number (E.164)")
    parser.add_argument("--to", dest="to_number", default="+15550100002", help="Called number (E.164)")
    parser.add_argument("--call-sid", default=None, help="Optional Twilio callSid (CA...)")
    return parser


async def _receive_loop(websocket: Any, state: dict[str, Any], stop: asyncio.Event) -> None:
    try:
        async for raw in websocket:
            try:
                frame = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                print(f"\n[server sent non-JSON] {raw!r}")
                continue

            frame_type = frame.get("type")
            if frame_type == "text":
                token = str(frame.get("token", ""))
                last = bool(frame.get("last"))
                if token:
                    print(f"\nAGENT: {token}" + ("  [last]" if last else "  [continuing]"))
                state["agent_text"] = f"{state['agent_text']} {token}".strip()
                if last:
                    state["pending_response"] = False
                    state["agent_text"] = ""
                    print("You> ", end="", flush=True)
                else:
                    print("       ... type /interrupt to barge in", flush=True)
            elif frame_type == "end":
                print("\n[server ended the ConversationRelay session]")
                break
            else:
                print(f"\n[frame] {json.dumps(frame, ensure_ascii=False)}")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not stop.is_set():
            print(f"\n[socket closed: {type(exc).__name__}: {exc}]")
    finally:
        state["connected"] = False
        stop.set()


async def _run(args: argparse.Namespace) -> int:
    url = args.url
    call_sid = args.call_sid or f"CA{uuid.uuid4().hex[:32]}"
    setup_frame = {
        "type": "setup",
        "sessionId": f"VX{uuid.uuid4().hex[:32]}",
        "accountSid": "AC00000000000000000000000000000000",
        "callSid": call_sid,
        "from": args.from_number,
        "to": args.to_number,
        "callType": "PSTN",
        "direction": "inbound",
        "callStatus": "RINGING",
        "customParameters": {},
    }

    print(f"Connecting to {url} ...")
    try:
        websocket = await websockets.connect(url)
    except Exception as exc:
        print(f"Could not connect: {type(exc).__name__}: {exc}")
        return 1

    state: dict[str, Any] = {"agent_text": "", "pending_response": False, "connected": True}
    stop = asyncio.Event()
    receiver = asyncio.create_task(_receive_loop(websocket, state, stop), name="sim-receiver")

    try:
        await websocket.send(json.dumps(setup_frame))
        print(f"Connected. callSid={call_sid} from={_mask_phone(args.from_number)}")
        print("Type a prompt and press Enter. /interrupt = barge in. /quit = exit.\n")

        while not stop.is_set():
            try:
                line = await asyncio.to_thread(sys.stdin.readline)
            except (KeyboardInterrupt, EOFError):
                break
            if line == "":
                break
            text = line.strip()
            if not text:
                continue
            if text.lower() in {"/quit", "/exit"}:
                break
            if text.lower() == "/interrupt":
                if not state["pending_response"]:
                    print("[nothing to interrupt]")
                    continue
                utterance = state["agent_text"]
                await websocket.send(
                    json.dumps({"type": "interrupt", "utteranceUntilInterrupt": utterance})
                )
                state["pending_response"] = False
                state["agent_text"] = ""
                print(f"[sent interrupt] utteranceUntilInterrupt={utterance!r}")
                continue

            state["pending_response"] = True
            state["agent_text"] = ""
            await websocket.send(json.dumps({"type": "prompt", "voicePrompt": text, "last": True}))
            print(f"You> {text}")
            print("       ... waiting for agent", flush=True)
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        receiver.cancel()
        try:
            await receiver
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await websocket.close()
        except Exception:
            pass
        print("\nDisconnected.")
    return 0


def main() -> None:
    args = _build_parser().parse_args()
    try:
        raise SystemExit(asyncio.run(_run(args)))
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
