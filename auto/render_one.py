#!/usr/bin/env python3
"""Render one video with the Reel Finisher endslate.

Usage:
  python3 render_one.py --src input.mp4 --out output.mp4 [--mode size|crf|lossless]

Exit code 0 on success, non-zero with a message on stderr on failure.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import sys
import threading

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENDSLATE = os.environ.get(
    "ENDSLATE_PATH", os.path.join(APP_DIR, "Assets", "lenskart - end slate.mov"))
TMP = os.path.join(APP_DIR, "auto", "cache", "tmp")


def load_finisher():
    spec = importlib.util.spec_from_file_location(
        "reel_finisher", os.path.join(APP_DIR, "reel_finisher.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", default="size", choices=["size", "crf", "lossless"])
    ap.add_argument("--overlap", type=float, default=1.2)
    args = ap.parse_args()

    if not os.path.isfile(args.src):
        sys.exit("source not found: " + args.src)
    if not os.path.isfile(ENDSLATE):
        sys.exit("endslate not found: " + ENDSLATE)

    rf = load_finisher()
    ends = rf.probe(ENDSLATE)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    os.makedirs(TMP, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.src)), exist_ok=True)

    job = {"cancel": threading.Event(), "proc": None}
    cfg = {"overlap": args.overlap, "mode": args.mode, "crf": 14,
           "bgm_volume": 1.0, "bgm_path": None}
    info = rf.process_video(args.src, args.out, ENDSLATE, ends, cfg, job, TMP)
    h = hashlib.sha256()
    with open(args.out, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    print(json.dumps({"output": os.path.abspath(args.out),
                      "sha256": h.hexdigest(),
                      "src_size": info["src_size"],
                      "out_size": info["out_size"],
                      "width": info["width"],
                      "height": info["height"],
                      "duration": round(info["duration"], 3)}))


if __name__ == "__main__":
    main()
