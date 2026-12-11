"""Read provider events and publish only text explicitly tagged as a final answer."""


async def stream_response(client, publish, **request):
    stream = await client.responses.create(stream=True, **request)
    request_id = stream.response.headers.get("x-request-id")
    final_items = set()
    parts = {}
    proposed_tool = False
    response = None
    async with stream:
        async for event in stream:
            if event.type == "response.output_item.added":
                if event.item.type == "function_call":
                    proposed_tool = True
                    publish("")
                elif event.item.type == "message" and event.item.phase == "final_answer":
                    final_items.add(event.item.id)
            elif event.type == "response.output_text.delta" and not proposed_tool and event.item_id in final_items:
                key = (event.output_index, event.content_index)
                parts[key] = parts.get(key, "") + event.delta
                text = "".join(parts[key] for key in sorted(parts))
                if text.strip():
                    publish(text)
            elif event.type in {"response.completed", "response.incomplete", "response.failed"}:
                response = event.response
                break
    if response is not None and any(item.type == "function_call" for item in response.output):
        publish("")
    return response, request_id


def final_answer(response):
    messages = [item for item in response.output if item.type == "message"]
    final = [item for item in messages if item.phase == "final_answer"]
    messages = final or [item for item in messages if item.phase is None]
    text = "".join(part.text for item in messages for part in item.content if part.type == "output_text").strip()
    return text or "\n".join(part.refusal for item in messages for part in item.content if part.type == "refusal").strip()
