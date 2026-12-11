import json
import unittest

from backend.chat_images import ImagePart, encoded_size, prepare_image_inputs, replay_cut, user_content
from backend.provider_trace import image_request_evidence, image_response_evidence, recorded_images, redact_stream


class ChatImageTests(unittest.IsolatedAsyncioTestCase):
    def test_replay_cut_matches_chronological_trigger_and_target(self):
        megabyte = 1024 * 1024
        parts = [ImagePart({"byte_count": 3 * megabyte}, turn) for turn in range(1, 12)]
        self.assertEqual(encoded_size(3 * megabyte), 4 * megabyte)
        self.assertEqual(replay_cut(parts[:6]), 0)
        self.assertEqual(replay_cut(parts[:7]), 4)
        self.assertEqual(replay_cut(parts[:10]), 4)
        self.assertEqual(replay_cut(parts), 8)
        at_limit = ImagePart({"byte_count": 25 * megabyte * 3 // 4}, 1)
        self.assertEqual(replay_cut([at_limit]), 0)
        self.assertEqual(replay_cut([at_limit, ImagePart({"byte_count": 1}, 2)]), 1)

    async def test_prepare_omits_old_images_before_loading_bytes_and_keeps_references_in_order(self):
        images = [{"image_id": str(i), "position": 1, "byte_count": 3 * 1024 * 1024, "media_type": "image/png"}
                  for i in range(1, 8)]
        inputs = [{"role": "user", "content": user_content("Prompt", [image], turn)}
                  for turn, image in enumerate(images, 1)]
        requested = []

        async def load(ids):
            requested.extend(ids)
            return {image_id: b"same bytes" for image_id in ids}

        cache = {}
        prepared, references = await prepare_image_inputs(inputs, load, cache)
        self.assertEqual(set(requested), {"5", "6", "7"})
        self.assertIn("turn=1", prepared[0]["content"][1]["text"])
        self.assertEqual([ref[1]["image_id"] for ref in references], ["5", "6", "7"])
        self.assertNotIn("same bytes", json.dumps(prepared))
        record = json.loads(image_request_evidence(json.dumps({"input": prepared}).encode(), references))
        attached = [message["content"][-1] for message in record["input"][4:]]
        self.assertEqual([part["image_url"] for part in attached],
                         ["juscad:attachment:5", "juscad:attachment:6", "juscad:attachment:7"])
        await prepare_image_inputs(inputs, load, cache)
        self.assertEqual(len(requested), 3)
        self.assertEqual(recorded_images(json.dumps(record).encode()), [image for _, image in references])

    def test_error_records_keep_codes_and_remove_echoed_image_bytes(self):
        refs = [("data:image/png;base64,abcdef", {"image_id": "1"})]
        error = {"code": "invalid_image", "param": "input[0].image_url", "message": "abcdef data:image/png;base64,abc"}
        http = image_response_evidence(json.dumps({"error": error}).encode(), refs, 422, streamed=False)
        self.assertNotIn(b"abcdef", http)
        self.assertNotIn(b"base64,abc", http)
        self.assertEqual(json.loads(http)["error"]["code"], "invalid_image")
        failed = {"type": "response.failed", "response": {"error": error}}
        stream = b"event: response.failed\ndata: " + json.dumps(failed).encode() + b"\n\n"
        response = image_response_evidence(stream, refs, 200, streamed=True)
        self.assertNotIn(b"abcdef", response)
        self.assertIn(b"invalid_image", response)

    def test_image_echo_split_across_successful_stream_deltas_is_redacted(self):
        data_url = "data:image/png;base64,iVBORw0KGgo" + "a" * 60
        refs = [(data_url, {"image_id": "1"})]
        for split in range(1, len(data_url)):
            chunks = ["ordinary text ", data_url[:split], data_url[split:], " end"]
            stream = b"".join(b"data: " + json.dumps({"type": "response.output_text.delta",
                              "item_id": "one", "delta": text}).encode() + b"\n\n" for text in chunks)
            deltas = redact_stream(stream, b"", redact_images=True)
            safe = image_response_evidence(deltas, refs, 200, streamed=True)
            self.assertNotIn(b"iVBOR", safe)
            self.assertNotIn(b"data:image", safe)
            self.assertNotIn(b"aaaa", safe)
            self.assertIn(b"ordinary text ", safe)
            self.assertIn(b" end", safe)
