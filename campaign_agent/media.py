"""Reads the local media files an ad points to.

Always (no model needed): file existence, size, SHA-256, image pixel size, video duration,
resolution and frame rate (``ffprobe``). With a vision model: keyframes / resized stills that
are sent to the model so a recommendation can cite a concrete image detail.
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

VIDEO_EXT = (".mp4", ".mov", ".webm", ".m4v")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MAX_SIDE = 1024          # longest side of any image sent to a model (keeps tokens low)


def read_facts(path: Optional[Path]) -> Dict[str, Any]:
    """Open the file and describe it. Never raises; ``readable`` says whether it worked."""
    if path is None or not Path(path).exists():
        return {"readable": False, "kind": "missing"}
    path = Path(path)
    data = path.read_bytes()
    facts: Dict[str, Any] = {"readable": True, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()[:16],
                             "file": path.name}
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        facts["kind"] = "image"
        try:
            from PIL import Image
            with Image.open(path) as im:
                facts["width"], facts["height"] = im.size
        except Exception as e:            # noqa: BLE001
            facts["readable"], facts["error"] = False, f"image decode failed: {e}"
    elif ext in VIDEO_EXT:
        facts["kind"] = "video"
        if shutil.which("ffprobe"):
            try:
                out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                                     capture_output=True, text=True, timeout=30, check=True).stdout
                info = json.loads(out)
                vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
                facts["width"], facts["height"] = vs.get("width"), vs.get("height")
                facts["duration_s"] = round(float(info.get("format", {}).get("duration", 0) or 0), 2)
                num, _, den = (vs.get("avg_frame_rate") or "0/1").partition("/")
                facts["fps"] = round(float(num) / float(den or 1), 2) if float(den or 1) else None
                facts["has_audio"] = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
            except Exception as e:        # noqa: BLE001
                facts["error"] = f"ffprobe failed: {e}"
    else:
        facts["kind"] = "other"
    return facts


def image_for_model(path: Path, crop_top_pct: Optional[float] = None) -> Optional[bytes]:
    """JPEG bytes of a still (optionally only its top ``crop_top_pct`` %), longest side <= MAX_SIDE."""
    try:
        from PIL import Image
        import io
        with Image.open(path) as im:
            im = im.convert("RGB")
            if crop_top_pct:
                im = im.crop((0, 0, im.width, math.floor(im.height * crop_top_pct / 100)))
            im.thumbnail((MAX_SIDE, MAX_SIDE))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            return buf.getvalue()
    except Exception:                      # noqa: BLE001
        return None


def keyframe(path: Path, t_ms: int) -> Optional[bytes]:
    """JPEG of the video frame at ``t_ms`` (needs ffmpeg), resized for the model."""
    if not shutil.which("ffmpeg"):
        return None
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{max(t_ms, 0) / 1000:.3f}", "-i", str(path), "-frames:v", "1",
             "-vf", f"scale='min({MAX_SIDE},iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
            capture_output=True, timeout=45, check=True)
        return proc.stdout or None
    except Exception:                      # noqa: BLE001
        return None


def crop_box(width: int, height: int, keep_top_pct: float) -> Dict[str, int]:
    """Pixel box that keeps the top ``keep_top_pct`` % of the height (floored, never over-crops)."""
    h = math.floor(height * keep_top_pct / 100)
    return {"left": 0, "top": 0, "width": width, "height": h, "bottom_removed_px": height - h}
