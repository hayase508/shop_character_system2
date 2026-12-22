"""Resolve only verified delivery copies. Edited originals take priority immediately."""
from functools import lru_cache
import hashlib
import json
import logging
from pathlib import Path


@lru_cache(maxsize=128)
def _digest(path: Path, size: int, modified: int) -> str:
    # Size and modification time invalidate the cache after a replacement.
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(path):
    stat = path.stat()
    return _digest(path, stat.st_size, stat.st_mtime_ns)


def versioned_video(root: Path, url: str) -> str:
    try:
        stat = (root / url.removeprefix("/static/")).stat()
        return f"{url}?rev={stat.st_mtime_ns}-{stat.st_size}"
    except OSError:
        return url


def delivery_urls(root: Path) -> dict[str, str]:
    folder = root / "optimized"
    result = {}
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf8"))
        for source, (original, name) in manifest.items():
            if Path(name).name != name or not (root / source).resolve().is_relative_to(root.resolve()):
                continue
            try:
                if (fingerprint(root / source) == original and
                        Path(name).stem.endswith("-" + fingerprint(folder / name)[:16])):
                    result["/static/" + source] = "/static/optimized/" + name
            except OSError:
                continue
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, AttributeError):
        logging.getLogger(__name__).warning("Invalid delivery index, using original media")
    for video in (root / "videos").glob("*.mp4"):
        url = "/static/videos/" + video.name
        result[url] = versioned_video(root, url)
    return result
