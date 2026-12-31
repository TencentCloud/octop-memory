"""Project archived conversation content into text for raw-event search."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence

IMAGE_BLOCK_TYPES = ("image", "image_url", "input_image")
IMAGE_PAYLOAD_FIELDS = ("base64", "data", "file_id", "image_url", "source", "url", "workspace_path")
IMAGE_PLACEHOLDERS = ("User sent an image.", "用户发送了图片。", "[image]")


def _is_image_block(line: str) -> bool:
    if not (line.startswith("{") and line.endswith("}")):
        return False
    try:
        block = json.loads(line)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(block, dict)
        and block.get("type") in IMAGE_BLOCK_TYPES
        and any(field in block for field in IMAGE_PAYLOAD_FIELDS)
    )


def raw_search_text(content: str) -> str:
    """Exclude serialized image blocks and image-only placeholders from search."""
    # Ordinary multi-line answers need no per-line processing. Every JSON
    # image block starts with "{", and placeholders must occur verbatim.
    if "{" not in content and ("\n" not in content or not any(marker in content for marker in IMAGE_PLACEHOLDERS)):
        text = content.strip()
        return "" if text in IMAGE_PLACEHOLDERS else text

    lines = []
    for line in content.split("\n"):
        stripped = line.strip()
        if stripped not in IMAGE_PLACEHOLDERS and not _is_image_block(stripped):
            lines.append(line)
    return "\n".join(lines).strip()


# Python character offsets in the projected text. Keep the archive byte-for-byte
# intact. Only long events need a second, passage-level index.
WINDOW_CHARS = 900
WINDOW_OVERLAP = 140


def windows(text: str) -> Iterator[tuple[int, str]]:
    """Prefer line, then word boundaries. Always advance, even on a giant line."""
    start = 0
    while start < len(text):
        end = min(start + WINDOW_CHARS, len(text))
        if end < len(text):
            floor = start + WINDOW_CHARS * 2 // 3
            split = text.rfind("\n", floor, end)
            if split < 0:
                split = text.rfind(" ", floor, end)
            if split >= floor:
                end = split + 1
        yield start, text[start:end]
        if end == len(text):
            break
        start = end - WINDOW_OVERLAP


def index_windows(content: str) -> Iterator[tuple[int, str]]:
    """Project before splitting, so a long serialized image never becomes searchable."""
    if len(content) > WINDOW_CHARS:
        projected = raw_search_text(content)
        if len(projected) > WINDOW_CHARS:
            yield from windows(projected)


def focused_excerpt(text: str, terms: Sequence[str], width: int) -> str:
    """Keep the densest set of distinct query terms visible under a smaller display cap."""
    if len(text) <= width or width <= 0:
        return text[: max(0, width)]
    folded = text.lower()
    words = tuple(dict.fromkeys(t.lower() for t in terms if t))[:32]
    positions = [folded.find(t) for t in words]
    starts = {0, len(text) - width}
    starts.update(max(0, min(len(text) - width, pos - width // 4)) for pos in positions if pos >= 0)
    start = max(sorted(starts), key=lambda i: sum(t in folded[i : i + width] for t in words))
    return text[start : start + width]
