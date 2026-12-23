# Reel Finisher

A tiny local app that adds an alpha endslate to every video in a folder
(or a single video), optionally with background music.

It keeps each video's native resolution and aspect ratio, places the
endslate 1.2 s before the end (adjustable), and by default encodes at
exactly the source's bitrate so output file sizes stay within a few
percent of the originals.

## Run it

Double-click **run.command**, or:

```bash
python3 reel_finisher.py
```

It opens http://127.0.0.1:7717 in your browser. Press Ctrl+C in the
terminal to stop it.

Requires Python 3 and ffmpeg/ffprobe on your PATH.

## Web app (no install, phone-friendly)

A mobile-friendly web version lives in `docs/` and is hosted on GitHub Pages:
**https://devrawhul.github.io/endslate-adder/**

Open it on any phone or computer, pick videos or a whole folder, and tap
**Add endslate**. Videos are processed entirely on the device with
ffmpeg.wasm — nothing is uploaded to a server. It's best for short clips;
long videos are faster in the desktop app.

Features: drag & drop files or folders, multi-video selection with
**Select all**, batch processing with per-video status, a Save button for
every finished clip, **Save all as .zip** to download every finished video
in one file, an adjustable endslate start (0–3 s before the end), and a
custom endslate picker — use your own WebM/MOV with transparency instead of
the built-in Lenskart endslate (its length and audio are detected
automatically).

The web app uses a web-optimized endslate (`docs/endslate.webm`, VP9 with
alpha) and a self-hosted ffmpeg.wasm engine (`docs/vendor/`).

## Use it

1. **Video folder or file** — paste a path, drag & drop a video or whole
   folder onto the card, or use Browse / Upload folder. Uploaded folders are
   copied into `uploads/` next to the app. When a folder has several videos,
   tick the ones you want to process — **Select all** toggles them all.
2. **Endslate** — the built-in **Lenskart endslate** (`Assets/lenskart - end slate.mov`)
   is selected automatically, so you can skip this step. If the file is
   missing, click **Use default** to download it from the public release.
   You can still pick any other `.mov` with alpha (not the green-screen MP4).
3. **Background music** (optional) — tick the box and pick a folder with
   one audio file per video. Tracks are assigned in filename order;
   short tracks loop to the end, and the video stops exactly at the
   output length.
4. **Output folder** (optional) — defaults to `<source>-endslate`.
5. Click **Start**. Progress and per-file source → output sizes appear
   below. You can cancel at any point.

## Notes

- Endslate overlap defaults to 1.2 s. The endslate starts at
  `video duration − overlap` and holds the final card to the end.
- Encode modes:
  - **Match source file size** (default, recommended) — two-pass.
  - **Visually lossless** (larger) — CRF 14.
  - **Mathematically lossless** (much larger) — H.264 qp 0 + FLAC.
- The app never writes into your source folder; outputs go to the
  output folder you choose. Existing files there are skipped.
- **Default endslate:** `Assets/lenskart - end slate.mov` (1080×1920, alpha,
  ~4 s). On first launch the app downloads it automatically from the public
  GitHub release (`REEL_FINISHER_ENDSLATE_URL` overrides the URL). The
  `auto/` scripts use the same file.
- Video formats: MP4, MOV, M4V, WebM, MKV, AVI, 3GP, 3G2, QT.
- **Open output folder** opens the destination in Finder (macOS).

## Files

- `reel_finisher.py` — the app (Python standard library only).
- `run.command` — double-click launcher for macOS.
