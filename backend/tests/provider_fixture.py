"""Local Responses API fixture used only by integration tests."""

import json
from uuid import uuid4

from fastapi import FastAPI, HTTPException

app = FastAPI()


@app.post("/v1/responses")
async def respond(body: dict):
    assert body["tools"][0]["name"] == "get_active_document_name"
    last = body["input"][-1]
    if last.get("type") == "function_call_output" or last.get("content") == "repeat previous response":
        if last.get("type") == "function_call_output":
            assert last["call_id"] == body["input"][-2]["call_id"]
            name = json.loads(last["output"])["name"]
            answer = f"The active design is {name}." if name is not None else "No design is active."
        else:
            prior = [item for item in body["input"] if item.get("role") == "assistant"]
            answer = prior[-1]["content"] if prior else "No previous answer."
        output = [{"type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": answer, "annotations": []}]}]
    else:
        if last["content"] == "provider failure":
            raise HTTPException(403, "fixture provider rejection")
        name = "get_active_document_name"
        if last["content"] == "request unknown tool":
            name = "unknown_tool"
        output = [{"type": "function_call", "id": "fc_test", "call_id": "call_test",
                   "name": name, "arguments": "{}", "status": "completed"}]
    return {"id": "resp_" + uuid4().hex, "object": "response", "created_at": 1,
            "model": body["model"], "status": "completed", "output": output}
