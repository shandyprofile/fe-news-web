"""Safe local image upload validation and storage."""

from __future__ import annotations

import io
import uuid
from pathlib import Path

from PIL import Image, UnidentifiedImageError

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_ALLOWED_SUBFOLDERS = frozenset({"categories", "news", "newsletters"})
_FORMAT_TO_EXT = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}


class InvalidImageUpload(ValueError):
    """Raised when an uploaded file exceeds limits or is not a valid image."""


def save_uploaded_image(
    raw_bytes: bytes,
    *,
    upload_dir: Path,
    subfolder: str,
    max_dimension: int = 400,
) -> str:
    """Validate image bytes with Pillow, resize safely, and return a public ``/images/...`` URL."""
    if subfolder not in _ALLOWED_SUBFOLDERS:
        raise InvalidImageUpload("Unsupported upload target.")
    if not raw_bytes:
        raise InvalidImageUpload("Uploaded image is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise InvalidImageUpload("Uploaded image exceeds the 10 MB limit.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(raw_bytes)) as image:
            image_format = (image.format or "").upper()
            ext = _FORMAT_TO_EXT.get(image_format)
            if ext is None:
                raise InvalidImageUpload("Unsupported image format. Use JPEG, PNG, or WEBP.")
            if image_format == "JPEG" and image.mode not in {"RGB", "L"}:
                image = image.convert("RGB")
            image.thumbnail((max_dimension, max_dimension))

            target_dir = upload_dir.expanduser().resolve() / "images" / subfolder
            target_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{uuid.uuid4().hex}{ext}"
            output_path = target_dir / filename
            save_kwargs: dict[str, object] = {"quality": 85} if image_format in {"JPEG", "WEBP"} else {}
            image.save(output_path, format=image_format, **save_kwargs)
    except InvalidImageUpload:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise InvalidImageUpload("Invalid or corrupted image file.") from exc

    return f"/images/{subfolder}/{filename}"
