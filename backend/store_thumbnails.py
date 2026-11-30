"""WebP encoding shared by the Truper proxy and durable catalog thumbnails."""
from io import BytesIO

from PIL import Image


def thumbnail_webp(raw: bytes, width: int) -> bytes:
    with Image.open(BytesIO(raw)) as source, source.convert("RGB") as photo:
        photo.thumbnail((width, width * 2), Image.Resampling.LANCZOS)
        with BytesIO() as output:
            photo.save(output, "WEBP", quality=75, method=6)
            return output.getvalue()
