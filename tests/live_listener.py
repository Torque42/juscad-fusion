"""Loopback-only protocol probe. Switch documents in Fusion while this runs."""
import asyncio
import json
import secrets
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(next((Path(__file__).resolve().parents[1] /
                             "adapter/JusCADAdapter/vendor").glob("websockets-*.whl"))))
from websockets.asyncio.server import serve


async def main():
    session = None
    credential = None
    last_call = None
    dropped = False

    async def handle(socket):
        nonlocal session, credential, last_call, dropped

        async def send(kind, **fields):
            await socket.send(json.dumps({"v": 1, "type": kind, **fields}))

        hello = json.loads(await asyncio.wait_for(socket.recv(), 10))
        kind = hello.get("type")
        if kind == "register":
            session = uuid.uuid4().hex
            credential = secrets.token_urlsafe()
            last_call = None
            dropped = False
            await send("registered", adapter_session_id=session, resume_credential=credential)
        elif (kind == "reconnect" and session and hello.get("adapter_session_id") == session
              and hello.get("resume_credential") == credential):
            await send("reconnected", adapter_session_id=session)
            if last_call:
                await send("get_tool_status", run_id="probe", tool_call_id=last_call)
        else:
            await send("error", code="unknown_session")
            return

        print(kind, flush=True)
        async for frame in socket:
            message = json.loads(frame)
            print(json.dumps(message, ensure_ascii=False), flush=True)
            if message["type"] == "documents":
                last_call = uuid.uuid4().hex
                await send("execute_tool", run_id="probe", tool_call_id=last_call,
                           tool="get_active_document_name", arguments={})
            elif message["type"] == "tool_result" and not dropped:
                dropped = True
                print("Dropping connection; next handshake must resume.", flush=True)
                await socket.close()
                return

    async with serve(handle, "127.0.0.1", 47831):
        print("Listening on ws://127.0.0.1:47831", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
