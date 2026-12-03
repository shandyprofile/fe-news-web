"""Serve legacy static images and newly uploaded media under ``/images``."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

router = APIRouter()

_STATIC_IMAGES_DIR = Path(__file__).resolve().parents[3] / "static" / "images"


def _resolve_safe_child(base_dir: Path, relative_path: str) -> Path | None:
    if not relative_path or relative_path.startswith("/") or "\\" in relative_path:
        return None
    resolved_base = base_dir.expanduser().resolve()
    candidate = (resolved_base / relative_path).resolve()
    if not candidate.is_relative_to(resolved_base):
        return None
    if not candidate.is_file():
        return None
    return candidate


@router.get("/images/{file_path:path}", include_in_schema=False)
def serve_image(file_path: str, request: Request) -> FileResponse:
    """Serve uploaded images first, falling back to migrated legacy static images."""
    upload_dir: Path = request.app.state.settings.upload_dir
    uploaded = _resolve_safe_child(upload_dir / "images", file_path)
    if uploaded is not None:
        return FileResponse(uploaded)

    static_file = _resolve_safe_child(_STATIC_IMAGES_DIR, file_path)
    if static_file is not None:
        return FileResponse(static_file)

    raise HTTPException(status_code=404, detail="Image not found.")
