"""Build web delivery copies from originals. Run from repo root with FFmpeg on PATH."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1] / "static"
OUT = ROOT / "optimized"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def assets():
    for path in sorted((ROOT / "videos").glob("shinshin*.mp4")):
        yield path, ".mp4", ["-an", "-c:v", "libx264", "-preset", "slow", "-crf", "23",
                             "-pix_fmt", "yuv420p", "-g", "60", "-movflags", "+faststart"]
    for path in sorted((ROOT / "images").iterdir()):
        if path.suffix.lower() in {".png", ".jpg"}:
            yield path, ".webp", ["-c:v", "libwebp", "-quality", "90", "-compression_level", "6"]
    for name in ["first-visit", "returning", "returning-discount", "faq/assistance-prompt",
                 "faq/payment-method", "faq/meal-pricing", "faq/set-meal", "faq/drink-guide",
                 "faq/dining-area"]:
        yield ROOT / "audio" / (name + ".wav"), ".mp3", ["-c:a", "libmp3lame", "-b:a", "80k"]


def main():
    OUT.mkdir(exist_ok=True)
    manifest = {}
    before = after = 0
    with tempfile.TemporaryDirectory(dir=OUT) as tmp:
        for path, suffix, options in assets():
            target = Path(tmp) / (path.stem + suffix)
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
                            "-map_metadata", "-1", *options, str(target)], check=True)
            size = path.stat().st_size
            result = min(size, target.stat().st_size)
            before += size
            after += result
            print(path.name, size, result)
            if result < size:
                name = f"{path.stem}-{digest(target)[:16]}{suffix}"
                target.replace(OUT / name)
                manifest[path.relative_to(ROOT).as_posix()] = [digest(path), name]
        index = Path(tmp) / "manifest.json"
        index.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")
        index.replace(OUT / index.name)
    print("Total", before, after)


if __name__ == "__main__":
    main()
