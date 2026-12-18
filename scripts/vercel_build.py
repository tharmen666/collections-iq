"""Zero-duplication static asset build script for Vercel Edge CDN (stdlib only).

Populates ``public/`` (or ``--out-dir``) with ``web/index.html`` and
``docs/collectiq_demo_training.mp4`` so Vercel serves static assets and the
pre-built MP4 directly from the Edge CDN with native HTTP 206 Range support.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build(out_dir: str | Path = "public") -> dict:
    out_path = Path(out_dir)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    docs_out = out_path / "docs"
    out_path.mkdir(parents=True, exist_ok=True)
    docs_out.mkdir(parents=True, exist_ok=True)

    src_html = ROOT / "web" / "index.html"
    if not src_html.is_file():
        raise FileNotFoundError(f"Missing frontend source: {src_html}")
    dst_html = out_path / "index.html"
    shutil.copy2(src_html, dst_html)

    copied_mp4 = False
    src_mp4 = ROOT / "docs" / "collectiq_demo_training.mp4"
    dst_mp4 = docs_out / "collectiq_demo_training.mp4"
    if src_mp4.is_file():
        shutil.copy2(src_mp4, dst_mp4)
        copied_mp4 = True

    return {
        "out_dir": str(out_path),
        "index_html": str(dst_html),
        "mp4_copied": copied_mp4,
        "mp4_path": str(dst_mp4) if copied_mp4 else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build CollectIQ static assets for Vercel Edge CDN.")
    parser.add_argument("--out-dir", default="public", help="Target output directory (default: public)")
    args = parser.parse_args(argv)
    info = build(args.out_dir)
    print(f"Copied index.html -> {info['index_html']}")
    if info["mp4_copied"]:
        size_mb = Path(info["mp4_path"]).stat().st_size / (1024 * 1024)
        print(f"Copied demo MP4 ({size_mb:.1f} MB) -> {info['mp4_path']}")
    else:
        print("Note: docs/collectiq_demo_training.mp4 not found; skipped MP4 copy.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

