"""Visual-frame throttling: resize, dHash dedupe, freshness, openai interception.

Pillow is imported lazily so importing this module never requires the optional
``meeting`` extra.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


def _image_module() -> Any:
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - optional extra
        raise RuntimeError(
            "Pillow is required for visual throttling; install the meeting extra"
        ) from exc
    return Image


def resize_to_long_edge(image: Any, max_long_edge: int = 1024) -> Any:
    width, height = image.size
    longest = max(width, height)
    if longest <= max_long_edge:
        return image
    scale = max_long_edge / float(longest)
    Image = _image_module()
    return image.resize(
        (max(1, int(width * scale)), max(1, int(height * scale))),
        Image.LANCZOS,
    )


def dhash(image: Any, *, hash_size: int = 8) -> int:
    """Classic difference hash: compare adjacent pixels on a grayscale grid."""
    gray = image.convert("L").resize(
        (hash_size + 1, hash_size), _image_module().LANCZOS
    )
    pixels = list(gray.getdata())
    bits = 0
    width = hash_size + 1
    for row in range(hash_size):
        for col in range(hash_size):
            left = pixels[row * width + col]
            right = pixels[row * width + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


@dataclass
class FrameDecision:
    send: bool
    reason: str
    hash: int | None = None


@dataclass
class ScreenThrottle:
    max_long_edge: int = 1024
    dedup_hamming: int = 6
    refresh_seconds: float = 15.0
    voice_provider: str = "gemini_live"
    last_hash: int | None = None
    last_sent_at: float | None = None
    latest_visual_frame: Any | None = field(default=None, repr=False)

    def process(
        self,
        image: Any,
        *,
        now: float | None = None,
        force: bool = False,
    ) -> FrameDecision:
        moment = time.time() if now is None else now
        resized = resize_to_long_edge(image, self.max_long_edge)
        digest = dhash(resized)
        # Always refresh the snapshot cache, even when the frame is dropped.
        self.latest_visual_frame = resized
        if self.voice_provider == "openai_realtime":
            return FrameDecision(False, "openai_realtime_no_video", digest)
        if force:
            self.last_hash = digest
            self.last_sent_at = moment
            return FrameDecision(True, "forced", digest)
        if self.last_hash is not None and self.last_sent_at is not None:
            stale = moment - self.last_sent_at >= self.refresh_seconds
            if hamming(digest, self.last_hash) < self.dedup_hamming and not stale:
                return FrameDecision(False, "deduped", digest)
        self.last_hash = digest
        self.last_sent_at = moment
        return FrameDecision(True, "changed", digest)
