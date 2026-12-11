"""Chat image validation and the model's chronological inline image budget."""

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass
from io import BytesIO
from typing import Literal
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException


MAX_IMAGES = 12
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
REPLAY_TRIGGER = 25 * 1024 * 1024
REPLAY_TARGET = 15 * 1024 * 1024
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


def encoded_size(byte_count):
    return 4 * ((byte_count + 2) // 3)


class ImageInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    media_type: Literal["image/png", "image/jpeg"]
    data: str = Field(min_length=4, max_length=encoded_size(MAX_UPLOAD_BYTES))


class RunBodyLimit:
    """Limit the submitted JSON before FastAPI buffers it, including chunked uploads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].endswith("/runs"):
            return await self.app(scope, receive, send)
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > encoded_size(MAX_UPLOAD_BYTES) + 1024 * 1024:
                raise HTTPException(413, "The message exceeds the upload limit.")
            return message

        return await self.app(scope, limited_receive, send)


def validate_images(images):
    validated = []
    total = 0
    for position, image in enumerate(images, start=1):
        if re.search(r"[\x00\ud800-\udfff]", image.name):
            raise ValueError("Use a valid image filename.")
        try:
            data = base64.b64decode(image.data, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(f"Image {position} could not be read.") from exc
        total += len(data)
        if total > MAX_UPLOAD_BYTES:
            raise ValueError("Attachments can total up to 10 MiB per message.")
        try:
            with Image.open(BytesIO(data), formats=("PNG", "JPEG")) as decoded:
                width, height = decoded.size
                if Image.MIME[decoded.format] != image.media_type or getattr(decoded, "is_animated", False):
                    raise ValueError(f"Image {position} must be a static PNG or JPEG matching its file type.")
                if width * height > MAX_IMAGE_PIXELS:
                    raise ValueError(f"Image {position} exceeds 40 megapixels.")
                if decoded.format == "PNG":
                    if not data.endswith(PNG_END):
                        raise OSError("Missing PNG terminator")
                    decoded.verify()
                else:
                    decoded.load()
            if image.media_type == "image/png":
                with Image.open(BytesIO(data), formats=("PNG",)) as decoded:
                    decoded.load()
        except Image.DecompressionBombError as exc:
            raise ValueError(f"Image {position} exceeds 40 megapixels.") from exc
        except (OSError, SyntaxError, OverflowError) as exc:
            raise ValueError(f"Image {position} could not be read as a PNG or JPEG.") from exc
        validated.append({
            "image_id": uuid4().hex, "position": position, "name": image.name,
            "media_type": image.media_type, "width": width, "height": height, "byte_count": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "data": data,
        })
    return validated


@dataclass(frozen=True)
class ImagePart:
    metadata: dict
    turn: int | None

    @property
    def id(self):
        return self.metadata["image_id"]

    def label(self):
        origin = f" from turn {self.turn}" if self.turn is not None else ""
        return f"Image {self.metadata['position']}{origin}"

    def omitted(self):
        recovery = (f"Call read_chat_turn with turn={self.turn}, offset=0, and "
                    f"image_number={self.metadata['position']} to view it again."
                    if self.turn is not None else "Ask the user to attach it again if needed.")
        return f"[{self.label()} omitted to reduce the request size. {recovery}]"


def text_part(text):
    return {"type": "input_text", "text": text}


def user_content(prompt, images, turn=None):
    return [text_part(prompt), *(ImagePart(image, turn) for image in images)] if images else prompt


def replay_cut(images):
    # Walk chronological prefixes so the cut stays stable between budget crossings.
    sizes = [encoded_size(image.metadata["byte_count"]) for image in images]
    cut = 0
    kept = 0
    for size in sizes:
        kept += size
        if kept > REPLAY_TRIGGER:
            while kept > REPLAY_TARGET:
                kept -= sizes[cut]
                cut += 1
    return cut


async def prepare_image_inputs(inputs, load_data, cache):
    groups = [(index, field, item[field]) for index, item in enumerate(inputs) if isinstance(item, dict)
              for field in ("content", "output") if isinstance(item.get(field), list)
              and any(isinstance(part, ImagePart) for part in item[field])]
    if not groups:
        return inputs, ()

    images = [part for _, _, parts in groups for part in parts if isinstance(part, ImagePart)]
    cut = replay_cut(images)
    remaining = {part.id: part for part in images[cut:]}
    for image_id in cache.keys() - remaining.keys():
        del cache[image_id]
    missing = remaining.keys() - cache.keys()
    if missing:
        for image_id, data in (await load_data(list(missing))).items():
            media_type = remaining[image_id].metadata["media_type"]
            cache[image_id] = f"data:{media_type};base64," + base64.b64encode(data).decode("ascii")

    prepared = list(inputs)
    references = []
    position = 0
    for index, field, parts in groups:
        converted = []
        for part in parts:
            if not isinstance(part, ImagePart):
                converted.append(part)
                continue
            url = cache.get(part.id) if position >= cut else None
            position += 1
            if url is None:
                converted.append(text_part(part.omitted()))
            else:
                converted.append(text_part(f"[{part.label()}]"))
                converted.append({"type": "input_image", "image_url": url, "detail": "auto"})
                references.append((url, part.metadata))
        prepared[index] = {**prepared[index], field: converted}
    return prepared, references
