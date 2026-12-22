#!/usr/bin/env python3
"""Reel Finisher — local app that adds an alpha endslate to every video,
optionally with a BGM track, without changing resolution or file size.

Run:  python3 reel_finisher.py        (opens http://127.0.0.1:7717)
Needs: ffmpeg + ffprobe on PATH.
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(APP_DIR, "uploads")
TMP_DIR = os.path.join(APP_DIR, "tmp")
HOST, PORT = "127.0.0.1", int(os.environ.get("REEL_FINISHER_PORT", "7717"))

# Built-in endslate: the app ships with this one and pre-selects it so the
# only thing left to choose is the videos. If the file is missing it can be
# fetched from the public release URL below.
DEFAULT_ENDSLATE_NAME = "lenskart - end slate.mov"
DEFAULT_ENDSLATE = os.path.join(APP_DIR, "Assets", DEFAULT_ENDSLATE_NAME)
DEFAULT_ENDSLATE_URL = os.environ.get(
    "REEL_FINISHER_ENDSLATE_URL",
    "https://github.com/devrawhul/endslate-adder/releases/download/"
    "v1.0/lenskart-end-slate.mov")

JOBS = {}
DOWNLOADS = {}
LOCK = threading.Lock()


def run(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, **kw)


def probe(path):
    """Return dict with width, height, fps, duration, size, has_audio."""
    out = run(["ffprobe", "-v", "error", "-show_entries",
               "stream=codec_type,width,height,r_frame_rate:format=duration,size",
               "-of", "json", path])
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = any(s.get("codec_type") == "audio" for s in streams)
    fps = (v.get("r_frame_rate") or "24/1").split(",")[0].strip()
    fps = re.sub(r"[^0-9/]", "", fps) or "24"
    fmt = data.get("format", {})
    dur = float(fmt.get("duration") or 0)
    size = int(fmt.get("size") or os.path.getsize(path))
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "fps": fps,
        "duration": dur,
        "size": size,
        "has_audio": a,
    }


def safe_join(root, rel):
    """Join a relative path under root, refusing escapes."""
    rel = (rel or "").replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    path = os.path.join(root, *parts)
    if os.path.commonpath([os.path.abspath(path), os.path.abspath(root)]) != os.path.abspath(root):
        raise ValueError("bad path")
    return path


def find_videos(src, extra_excludes=()):
    exts = (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".3g2", ".qt")
    found = []
    if os.path.isfile(src):
        return [src]
    for dirpath, dirnames, filenames in os.walk(src):
        parts = set(dirpath.split(os.sep))
        if parts & {"Assets"}:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not (
            d.startswith("test-output") or d.endswith("-endslate") or
            d.endswith("-edited") or d == "edited" or d == "Assets")]
        for name in sorted(filenames):
            if name.lower().endswith(exts):
                found.append(os.path.join(dirpath, name))
    found.sort()
    return found


def list_bgms(bgm_dir):
    return sorted(
        os.path.join(bgm_dir, f) for f in os.listdir(bgm_dir)
        if os.path.isfile(os.path.join(bgm_dir, f))
    )


def filter_graph(s, ends_audio, bgm_path, bgm_vol):
    """Build filter_complex exactly like the tested batch script."""
    w, h, fps = s["width"], s["height"], s["fps"]
    rd, start, out_dur = s["duration"], s["start"], s["out_dur"]
    scale_base = "setsar=1"
    scale_ov = ("scale=%d:%d:force_original_aspect_ratio=increase,"
                "crop=%d:%d,setsar=1,fps=%s" % (w, h, w, h, fps))
    if s["has_audio"]:
        a0 = "[0:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a0]"
    else:
        a0 = ("anullsrc=r=48000:cl=stereo,atrim=duration=%.3f,"
              "asetpts=PTS-STARTPTS[a0]" % rd)
    if ends_audio:
        ea = ("[1:a]aresample=48000,aformat=channel_layouts=stereo,"
              "asetpts=PTS-STARTPTS,adelay=%d:all=1[ea];"
              "[a0][ea]amix=inputs=2:duration=longest:"
              "dropout_transition=0:normalize=0[aout]" % s["delay_ms"])
    else:
        ea = "[a0]anull[aout]"
    graph = (
        "[0:v]%s,format=yuv420p,setpts=PTS-STARTPTS,"
        "tpad=stop_mode=clone:stop_duration=%s[base];"
        "[1:v]format=rgba,%s,setpts=PTS+%s/TB[ov];"
        "[base][ov]overlay=0:0:eof_action=pass:shortest=0,"
        "format=yuv420p[vout];%s;%s" % (
            scale_base, s["end_dur"], scale_ov, start, a0, ea))
    audio_map = "[aout]"
    if bgm_path:
        graph += (
            ";[2:a]atrim=duration=%.6f,aresample=48000,aformat=channel_layouts=stereo,"
            "volume=%s,asetpts=PTS-STARTPTS[bgm];"
            "[aout][bgm]amix=inputs=2:duration=longest:"
            "dropout_transition=0:normalize=0[aout2]" % (s["out_dur"], bgm_vol))
        audio_map = "[aout2]"
    return graph, audio_map


def process_video(src, dst, endslate, ends, cfg, job, tmpdir):
    """Render one video. Returns dict with sizes."""
    p = probe(src)
    if not p["width"] or not p["height"]:
        raise RuntimeError("could not read video dimensions")
    p["end_dur"] = ends["duration"]
    p["start"] = max(0.0, p["duration"] - cfg["overlap"])
    p["out_dur"] = p["start"] + ends["duration"]
    p["delay_ms"] = int(round(p["start"] * 1000))
    bgm = cfg.get("bgm_path")
    graph, amap = filter_graph(p, ends["has_audio"], bgm, cfg["bgm_volume"])
    inputs = ["ffmpeg", "-v", "error", "-y", "-hide_banner", "-i", src, "-i", endslate]
    if bgm:
        bgm_dur = probe(bgm)["duration"]
        loops = int(math.ceil(p["out_dur"] / bgm_dur)) if bgm_dur > 0 else 0
        inputs += ["-stream_loop", str(loops), "-i", bgm]
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    base = inputs + ["-filter_complex", graph, "-map", "[vout]", "-map", amap,
                     "-pix_fmt", "yuv420p", "-t", "%.6f" % p["out_dur"]]
    mode = cfg["mode"]
    if mode == "size":
        ab = 192
        vb = int((p["size"] * 8 / p["out_dur"] / 1000) - ab)
        vb = max(250, vb)
        passlog = os.path.join(tmpdir, "pass_%s" % uuid.uuid4().hex[:8])
        p1 = base + ["-c:v", "libx264", "-b:v", "%dk" % vb, "-preset", "medium",
                     "-pass", "1", "-passlogfile", passlog,
                     "-c:a", "aac", "-b:a", "%dk" % ab, "-f", "null", os.devnull]
        p2 = base + ["-c:v", "libx264", "-b:v", "%dk" % vb, "-preset", "medium",
                     "-pass", "2", "-passlogfile", passlog,
                     "-c:a", "aac", "-b:a", "%dk" % ab, "-ar", "48000", "-ac", "2",
                     "-movflags", "+faststart", "-map_metadata", "0", dst]
        for cmd in (p1, p2):
            job["proc"] = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True)
            job["proc"].communicate()
            if job["cancel"].is_set():
                raise RuntimeError("cancelled")
            if job["proc"].returncode != 0:
                raise RuntimeError(job["proc"].stderr[-2000:])
    else:
        if mode == "lossless":
            codec = ["-c:v", "libx264", "-qp", "0", "-preset", "medium",
                     "-c:a", "flac"]
        else:
            codec = ["-c:v", "libx264", "-crf", str(cfg["crf"]),
                     "-preset", "medium", "-c:a", "aac", "-b:a", "320k"]
        cmd = base + codec + ["-ar", "48000", "-ac", "2",
                              "-movflags", "+faststart", "-map_metadata", "0", dst]
        job["proc"] = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
        job["proc"].communicate()
        if job["cancel"].is_set():
            raise RuntimeError("cancelled")
        if job["proc"].returncode != 0:
            raise RuntimeError(job["proc"].stderr[-2000:])
    return {"src_size": p["size"], "out_size": os.path.getsize(dst),
            "width": p["width"], "height": p["height"],
            "duration": p["out_dur"]}


def run_job(job):
    try:
        src = job["src"]
        videos = find_videos(src)
        if job.get("selected"):
            keep = set(job["selected"])
            videos = [v for v in videos
                      if (os.path.relpath(v, src) if os.path.isdir(src)
                          else os.path.basename(v)) in keep]
        job["total"] = len(videos)
        job["files"] = [{"name": os.path.relpath(v, src) if os.path.isdir(src)
                         else os.path.basename(v), "status": "queued"}
                        for v in videos]
        if not videos:
            job["status"] = "error"
            job["error"] = "No videos found in that folder."
            return
        bgms = []
        if job["bgm_dir"]:
            bgms = list_bgms(job["bgm_dir"])
            if len(bgms) < len(videos):
                job["status"] = "error"
                job["error"] = ("Need one BGM per video: %d videos but only %d "
                                "audio files in the BGM folder." % (len(videos), len(bgms)))
                return
        ends = probe(job["endslate"])
        os.makedirs(job["out"], exist_ok=True)
        os.makedirs(tmpdir := os.path.join(TMP_DIR, job["id"]), exist_ok=True)
        job["status"] = "running"
        for i, v in enumerate(videos):
            if job["cancel"].is_set():
                job["status"] = "cancelled"
                return
            name = job["files"][i]["name"]
            rel = os.path.relpath(v, src) if os.path.isdir(src) else os.path.basename(v)
            dst = os.path.join(job["out"], os.path.splitext(rel)[0] + ".mp4")
            job["files"][i]["status"] = "rendering"
            job["current"] = name
            if os.path.exists(dst):
                job["files"][i].update(status="skipped", out_size=os.path.getsize(dst))
                job["done"] += 1
                continue
            cfg = {"overlap": job["overlap"], "mode": job["mode"],
                   "crf": job["crf"], "bgm_volume": job["bgm_volume"],
                   "bgm_path": bgms[i] if bgms else None}
            try:
                info = process_video(v, dst, job["endslate"], ends, cfg, job, tmpdir)
                job["files"][i].update(status="done", **info)
            except RuntimeError as e:
                if job["cancel"].is_set():
                    job["status"] = "cancelled"
                    return
                job["files"][i].update(status="error", error=str(e)[-800:])
            except Exception as e:  # noqa: BLE001
                job["files"][i].update(status="error", error=str(e)[-800:])
            job["done"] += 1
        job["status"] = "done"
        job["current"] = None
        shutil.rmtree(os.path.join(TMP_DIR, job["id"]), ignore_errors=True)
    except Exception as e:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(e)[-1200:]


def ensure_default_endslate():
    """Kick off a background download of the built-in endslate if missing."""
    if os.path.isfile(DEFAULT_ENDSLATE):
        return None
    return start_default_download()


def start_default_download():
    """Download the built-in endslate into Assets/ in the background."""
    with LOCK:
        for dl_id, st in DOWNLOADS.items():
            if st["status"] == "downloading":
                return dl_id
        dl_id = uuid.uuid4().hex[:8]
    state = {"status": "downloading", "done": 0, "total": 0,
             "error": None, "path": None}
    DOWNLOADS[dl_id] = state

    def work():
        tmp = DEFAULT_ENDSLATE + ".part"
        try:
            os.makedirs(os.path.dirname(DEFAULT_ENDSLATE), exist_ok=True)
            req = urllib.request.Request(
                DEFAULT_ENDSLATE_URL,
                headers={"User-Agent": "ReelFinisher"})
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as fh:
                state["total"] = int(r.headers.get("Content-Length") or 0)
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
                    state["done"] += len(chunk)
            os.replace(tmp, DEFAULT_ENDSLATE)
            state["path"] = DEFAULT_ENDSLATE
            state["status"] = "done"
        except Exception as e:  # noqa: BLE001
            state["status"] = "error"
            state["error"] = str(e)[-400:]
            try:
                os.remove(tmp)
            except OSError:
                pass

    threading.Thread(target=work, daemon=True).start()
    return dl_id


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Reel Finisher</title>
<style>
:root{--bg:#0e1014;--panel:#171a21;--line:#262b36;--text:#e8eaef;--muted:#9aa3b2;--accent:#5b8cff;--ok:#34d399;--err:#f87171;--warn:#fbbf24}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
.wrap{max-width:900px;margin:0 auto;padding:36px 22px 80px}
h1{font-size:26px;margin:0 0 4px;letter-spacing:-.01em}
.sub{color:var(--muted);margin:0 0 26px;font-size:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin-bottom:16px}
label{display:block;font-size:12px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);margin:0 0 7px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
input[type=text]{flex:1;min-width:220px;background:#0f1218;border:1px solid var(--line);color:var(--text);border-radius:9px;padding:11px 13px;font-size:14px;outline:none}
input[type=text]:focus{border-color:var(--accent)}
button,.btn{background:#222836;border:1px solid var(--line);color:var(--text);border-radius:9px;padding:10px 15px;font-size:14px;cursor:pointer;white-space:nowrap}
button:hover,.btn:hover{border-color:#3a4356}
.primary{background:var(--accent);border-color:var(--accent);color:#08101f;font-weight:600;padding:12px 22px}
.primary:disabled{opacity:.45;cursor:not-allowed}
.ghost{background:transparent}
.small{font-size:12px;color:var(--muted)}
.toggle{display:flex;gap:10px;align-items:center;margin:4px 0 12px}
.toggle input{width:17px;height:17px}
.hidden{display:none}
.bar{height:8px;background:#0f1218;border-radius:99px;overflow:hidden;border:1px solid var(--line)}
.bar>i{display:block;height:100%;width:0;background:var(--accent);transition:width .3s}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500;font-size:11px;text-transform:uppercase;letter-spacing:.06em}
td.num{text-align:right;font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:11px;font-weight:600}
.p-queued{background:#232836;color:var(--muted)}.p-rendering{background:#1d2b4d;color:#8db3ff}
.p-done{background:#10362b;color:var(--ok)}.p-error{background:#3c1a1a;color:var(--err)}
.p-skipped{background:#332912;color:var(--warn)}
.err{color:var(--err);white-space:pre-wrap;font-size:12px}
.log{background:#0b0d12;border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#b9c1d0;max-height:190px;overflow:auto;white-space:pre-wrap}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:640px){.grid2{grid-template-columns:1fr}}
.hint{font-size:12px;color:var(--muted);margin-top:7px}
.vrow{display:flex;align-items:center;gap:10px;padding:8px 4px;border-bottom:1px solid var(--line);font-size:13px;text-transform:none;letter-spacing:0;color:var(--text);margin:0;cursor:pointer}
.vrow input{width:16px;height:16px;flex-shrink:0}
.vrow .sz{margin-left:auto;color:var(--muted);font-size:12px}
#srcCard{transition:border-color .15s,background .15s}
#srcCard.drag{border-color:var(--accent);background:#12233f}
code{background:#0f1218;border:1px solid var(--line);padding:1px 6px;border-radius:6px;font-size:12px}
</style></head><body><div class="wrap">
<h1>Reel Finisher</h1>
<p class="sub">Add an alpha endslate to every video, optionally with music. Native resolution is preserved; files are matched to their source size.</p>

<div class="card" id="srcCard">
  <label>Video folder or file</label>
  <div class="row">
    <input type="text" id="src" placeholder="/Users/you/Downloads/Video edits/...">
    <button class="btn" onclick="browse('src','folder')">Browse…</button>
    <label class="btn" style="margin:0">Upload folder…<input id="upFolder" type="file" webkitdirectory directory multiple style="display:none"></label>
  </div>
  <div class="hint" id="scanHint">Drag &amp; drop a video or folder anywhere on this card, or use a path / upload a folder.</div>
</div>

<div class="card hidden" id="pickVideosCard">
  <div class="row" style="justify-content:space-between">
    <label style="margin:0">Videos to process</label>
    <label class="toggle" style="margin:0;text-transform:none;font-size:13px;letter-spacing:0;color:var(--text)"><input type="checkbox" id="selAll" checked> Select all</label>
  </div>
  <div id="videoList" style="margin-top:10px;max-height:240px;overflow:auto"></div>
  <div class="hint" id="selHint"></div>
</div>

<div class="card">
  <label>Endslate (.mov with alpha)</label>
  <div class="row">
    <input type="text" id="endslate" placeholder="/Users/you/.../lenskart - end slate.mov">
    <button class="btn" onclick="browse('endslate','file')">Browse…</button>
    <label class="btn" style="margin:0">Upload…<input id="upEnd" type="file" accept=".mov,.mp4,.m4v" style="display:none"></label>
    <button class="btn ghost" onclick="useDefault()">Use default</button>
  </div>
  <div class="hint" id="endHint">The built-in Lenskart endslate is selected automatically. The endslate starts <b id="ovLabel">1.2s</b> before the video ends and holds the card.</div>
</div>

<div class="card">
  <div class="toggle"><input type="checkbox" id="bgmOn"><label for="bgmOn" style="margin:0;text-transform:none;font-size:14px;letter-spacing:0;color:var(--text)">Add background music (optional)</label></div>
  <div id="bgmBox" class="hidden">
    <label>BGM folder — one audio file per video</label>
    <div class="row">
      <input type="text" id="bgmDir" placeholder="/Users/you/Downloads/bgm">
      <button class="btn" onclick="browse('bgmDir','folder')">Browse…</button>
    </div>
    <div class="row" style="margin-top:12px">
      <label style="margin:0;min-width:120px">Volume</label>
      <input type="range" id="bgmVol" min="0" max="1" step="0.01" value="1" oninput="volOut.textContent=this.value">
      <span id="volOut" class="small">1</span>
    </div>
    <div class="hint">Tracks are assigned one per video in filename order. Fewer tracks than videos will stop the run.</div>
  </div>
</div>

<div class="card">
  <label>Output folder (optional)</label>
  <div class="row">
    <input type="text" id="out" placeholder="Defaults to <source>-endslate next to the source">
    <button class="btn" onclick="browse('out','folder')">Browse…</button>
  </div>
  <div class="grid2" style="margin-top:14px">
    <div><label>Endslate overlap (s)</label><input type="text" id="overlap" value="1.2"></div>
    <div><label>Encode mode</label>
      <select id="mode" style="width:100%;background:#0f1218;border:1px solid var(--line);color:var(--text);border-radius:9px;padding:11px">
        <option value="size">Match source file size (recommended)</option>
        <option value="crf">Visually lossless (larger)</option>
        <option value="lossless">Mathematically lossless (much larger)</option>
      </select>
    </div>
  </div>
  <div class="hint">Size-matched mode uses two-pass encoding to land within a few percent of each source file.</div>
</div>

<div class="row" style="margin-bottom:18px">
  <button class="primary" id="runBtn" onclick="startJob()">Start</button>
  <button class="btn" onclick="scan()">Check folder</button>
  <button class="btn" onclick="revealOut()">Open output folder</button>
  <button class="btn ghost" id="cancelBtn" onclick="cancelJob()" disabled>Cancel</button>
  <span class="small" id="scanOut"></span>
</div>

<div class="card hidden" id="progressCard">
  <div class="row" style="justify-content:space-between">
    <div><b id="progTitle">Working…</b><div class="small" id="progSub"></div></div>
    <div class="small" id="progCount"></div>
  </div>
  <div class="bar" style="margin-top:12px"><i id="progBar"></i></div>
  <div id="errBox" class="err" style="margin-top:10px"></div>
  <table id="fileTable"><thead><tr><th>Video</th><th>Status</th><th style="text-align:right">Size</th></tr></thead><tbody></tbody></table>
</div>
</div>
<script>
let job = null, poll = null;
const $ = id => document.getElementById(id);
const esc = s => String(s||'').replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
function fmt(n){ if(n==null) return ''; const u=['B','KB','MB','GB']; let i=0,x=n; while(x>=1024&&i<3){x/=1024;i++;} return x.toFixed(i?1:0)+' '+u[i]; }
function val(id){ return $(id).value.trim(); }

$('bgmOn').addEventListener('change', e => $('bgmBox').classList.toggle('hidden', !e.target.checked));
$('overlap').addEventListener('input', () => {
  const l = $('ovLabel'); if (l) l.textContent = val('overlap') + 's';
});

let defaults = null;
async function loadDefaults(){
  try { defaults = await (await fetch('/api/defaults')).json(); } catch(e){ return; }
  if (defaults.endslate) {
    if (!val('endslate')) $('endslate').value = defaults.endslate;
    $('endHint').innerHTML = 'Using the built-in <b>Lenskart endslate</b> (1080×1920, alpha) — starts <b id="ovLabel">' + val('overlap') + 's</b> before the end. Change it anytime.';
  } else {
    $('endHint').innerHTML = 'Downloading the built-in Lenskart endslate… or <a href="#" onclick="fetchDefault();return false" style="color:var(--accent)">retry</a> / pick your own .mov with alpha.';
    fetchDefault();  // auto-download on first launch
  }
}
function useDefault(){
  if (defaults && defaults.endslate) { $('endslate').value = defaults.endslate; return; }
  fetchDefault();
}
async function fetchDefault(){
  $('endHint').textContent = 'Starting download of the default endslate…';
  const r = await api('/api/fetch-endslate', {});
  if (r.path) { defaults = defaults || {}; defaults.endslate = r.path; $('endslate').value = r.path; return loadDefaults(); }
  if (!r.id) { $('endHint').textContent = r.error || 'Could not start the download.'; return; }
  const t = setInterval(async () => {
    const s = await (await fetch('/api/download-status?id=' + r.id)).json();
    if (s.status === 'downloading') {
      const pct = s.total ? Math.round(100 * s.done / s.total) : 0;
      $('endHint').textContent = 'Downloading default endslate… ' + pct + '% (' + fmt(s.done) + (s.total ? ' / ' + fmt(s.total) : '') + ')';
    } else {
      clearInterval(t);
      if (s.status === 'done') { defaults = defaults || {}; defaults.endslate = s.path; $('endslate').value = s.path; loadDefaults(); }
      else $('endHint').textContent = 'Download failed: ' + (s.error || 'unknown error');
    }
  }, 700);
}
loadDefaults();

async function api(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body||{})});
  return r.json();
}
async function browse(id, type){
  const r = await api('/api/browse', {type});
  if (r.path) { $(id).value = r.path; if (id==='src') scan(); }
  else if (r.error && r.error !== 'cancelled') alert(r.error);
}
let scanFiles = [];
$('src').addEventListener('input', () => {
  scanFiles = [];
  $('pickVideosCard').classList.add('hidden');
});
async function scan(){
  $('scanOut').textContent = 'Scanning…';
  const r = await api('/api/scan', {dir: val('src')});
  $('scanOut').textContent = r.count != null
    ? `${r.count} videos · ${fmt(r.bytes)}` : (r.error || 'No videos found');
  scanFiles = r.files || [];
  renderVideoList();
}
function renderVideoList(){
  const box = $('videoList');
  box.innerHTML = '';
  $('pickVideosCard').classList.toggle('hidden', scanFiles.length < 2);
  if (scanFiles.length < 2) return;
  scanFiles.forEach((f, i) => {
    const row = document.createElement('label');
    row.className = 'vrow';
    row.innerHTML = `<input type="checkbox" checked data-i="${i}"><span class="nm"></span><span class="sz">${fmt(f.size)}</span>`;
    row.querySelector('.nm').textContent = f.name;
    row.querySelector('input').addEventListener('change', updateSelAll);
    box.appendChild(row);
  });
  $('selAll').checked = true;
  updateSelAll();
}
function updateSelAll(){
  const boxes = Array.from(document.querySelectorAll('#videoList input'));
  const n = boxes.filter(b => b.checked).length;
  $('selAll').checked = n === boxes.length;
  $('selAll').indeterminate = n > 0 && n < boxes.length;
  $('selHint').textContent = `${n} of ${boxes.length} videos selected`;
}
$('selAll').addEventListener('change', e => {
  document.querySelectorAll('#videoList input').forEach(b => { b.checked = e.target.checked; });
  updateSelAll();
});
function selectedFiles(){
  return Array.from(document.querySelectorAll('#videoList input:checked'))
    .map(b => scanFiles[+b.dataset.i].name);
}
async function uploadFile(file, rel){
  const r = await fetch('/api/upload?rel=' + encodeURIComponent(rel), {method:'POST', headers:{'X-Rel-Path':rel}, body:file});
  return r.json();
}
// ---------- drag & drop: videos or whole folders ----------
const VID_RE = /\.(mp4|mov|m4v|webm|mkv|avi|3gp|3g2|qt)$/i;
function readDir(dir){
  return new Promise(resolve => {
    const reader = dir.createReader(), out = [];
    (function next(){
      reader.readEntries(es => {
        if (!es.length) return resolve(out);
        out.push(...es); next();
      }, () => resolve(out));
    })();
  });
}
async function collectEntry(entry, prefix, out){
  if (entry.isFile) {
    if (!VID_RE.test(entry.name)) return;
    const f = await new Promise(res => entry.file(res, () => res(null)));
    if (f) out.push({file: f, rel: prefix + f.name});
  } else if (entry.isDirectory) {
    const kids = await readDir(entry);
    for (const k of kids) await collectEntry(k, prefix + entry.name + '/', out);
  }
}
async function uploadItems(items){
  if (!items.length) { $('scanOut').textContent = 'No videos found in that drop.'; return; }
  let root = null;
  for (let i = 0; i < items.length; i++) {
    $('scanOut').textContent = `Uploading ${i+1}/${items.length}…`;
    const r = await uploadFile(items[i].file, items[i].rel);
    if (r.error) { alert(r.error); return; }
    root = r.root;
  }
  $('src').value = root;
  scan();
}
const srcCard = $('srcCard');
['dragenter','dragover'].forEach(ev => srcCard.addEventListener(ev, e => {
  e.preventDefault(); srcCard.classList.add('drag');
}));
srcCard.addEventListener('dragleave', e => {
  if (!srcCard.contains(e.relatedTarget)) srcCard.classList.remove('drag');
});
srcCard.addEventListener('drop', async e => {
  e.preventDefault();
  srcCard.classList.remove('drag');
  const items = [];
  const entries = Array.from(e.dataTransfer.items || [])
    .map(i => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
  if (entries.length) {
    for (const ent of entries) await collectEntry(ent, '', items);
  } else {
    for (const f of Array.from(e.dataTransfer.files || [])) {
      if (VID_RE.test(f.name)) items.push({file: f, rel: f.name});
    }
  }
  uploadItems(items);
});
// stop the browser from opening files dropped outside the card
window.addEventListener('dragover', e => e.preventDefault());
window.addEventListener('drop', e => e.preventDefault());
$('upFolder').addEventListener('change', async e => {
  const files = Array.from(e.target.files);
  if (!files.length) return;
  await uploadItems(files.map(f => ({file: f, rel: f.webkitRelativePath || f.name})));
  e.target.value = '';
});
$('upEnd').addEventListener('change', async e => {
  const f = e.target.files[0]; if (!f) return;
  $('scanOut').textContent = 'Uploading endslate…';
  const r = await uploadFile(f, 'endslate/' + f.name);
  if (r.error) return alert(r.error);
  $('endslate').value = r.path;
  $('scanOut').textContent = 'Endslate uploaded.';
});
async function startJob(){
  const body = {src: val('src'), endslate: val('endslate'), out: val('out'),
    overlap: parseFloat(val('overlap')) || 1.2, mode: val('mode'),
    bgm_dir: $('bgmOn').checked ? val('bgmDir') : '',
    bgm_volume: parseFloat($('bgmVol').value)};
  if (!body.src) return alert('Choose a video folder first.');
  if (scanFiles.length > 1) {
    body.files = selectedFiles();
    if (!body.files.length) return alert('Select at least one video to process.');
  }
  if (!body.endslate && defaults && defaults.endslate) body.endslate = defaults.endslate;
  if (!body.endslate) return alert('No endslate selected — click "Use default" to get the built-in one.');
  if (body.bgm_dir === '') body.bgm_dir = null;
  const r = await api('/api/start', body);
  if (r.error) return alert(r.error);
  job = r.id;
  $('progressCard').classList.remove('hidden');
  $('runBtn').disabled = true; $('cancelBtn').disabled = false;
  $('errBox').textContent = '';
  poll = setInterval(refresh, 900); refresh();
}
async function refresh(){
  if (!job) return;
  const s = await (await fetch('/api/status?id=' + job)).json();
  const pct = s.total ? Math.round(100 * s.done / s.total) : 0;
  $('progBar').style.width = pct + '%';
  $('progCount').textContent = `${s.done}/${s.total}`;
  $('progTitle').textContent = s.status === 'running' ? 'Rendering…' : s.status.charAt(0).toUpperCase() + s.status.slice(1);
  $('progSub').textContent = s.current || (s.output_dir || '');
  $('errBox').textContent = s.error || '';
  const tb = $('fileTable').querySelector('tbody');
  tb.innerHTML = (s.files||[]).map(f => {
    let size = '';
    if (f.src_size && f.out_size) size = `${fmt(f.src_size)} → ${fmt(f.out_size)} (${((f.out_size-f.src_size)/f.src_size*100).toFixed(1)}%)`;
    const st = f.status === 'error' ? `<span class="pill p-error">error</span>` :
      `<span class="pill p-${f.status}">${f.status}</span>` +
      (f.error ? `<div class="err">${esc(f.error)}</div>` : '');
    return `<tr><td>${esc(f.name)}</td><td>${st}</td><td class="num">${size}</td></tr>`;
  }).join('');
  if (['done','error','cancelled'].includes(s.status)) {
    clearInterval(poll); poll = null;
    $('runBtn').disabled = false; $('cancelBtn').disabled = true;
    if (s.status === 'done') $('progTitle').textContent = `Done — ${s.done} videos in ${s.output_dir}`;
  }
}
async function cancelJob(){
  if (!job) return;
  await api('/api/cancel', {id: job});
}
async function revealOut(){
  const r = await api('/api/reveal', {dir: val('out'), src: val('src')});
  if (r.error) alert(r.error);
}
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        if self.path.startswith("/api/status"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            job = JOBS.get((q.get("id") or [""])[0])
            if not job:
                return self._json({"error": "unknown job"}, 404)
            return self._json({
                "status": job["status"], "done": job["done"], "total": job["total"],
                "current": job.get("current"), "files": job["files"],
                "error": job.get("error"), "output_dir": job["out"],
            })
        if self.path.startswith("/api/ping"):
            return self._json({"ok": True})
        if self.path.startswith("/api/defaults"):
            return self._json({
                "endslate": DEFAULT_ENDSLATE if os.path.isfile(DEFAULT_ENDSLATE) else None,
                "name": DEFAULT_ENDSLATE_NAME,
                "url": DEFAULT_ENDSLATE_URL,
            })
        if self.path.startswith("/api/download-status"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            st = DOWNLOADS.get((q.get("id") or [""])[0])
            if not st:
                return self._json({"error": "unknown download"}, 404)
            return self._json(st)
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        if parsed.path == "/api/upload":
            rel = (parse_qs(parsed.query).get("rel") or [self.headers.get("X-Rel-Path", "file")])[0]
            try:
                dest = safe_join(UPLOAD_DIR, rel)
            except ValueError:
                return self._json({"error": "invalid path"}, 400)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            data = self._body()
            with open(dest, "wb") as fh:
                fh.write(data)
            root = os.path.join(UPLOAD_DIR, rel.split("/")[0])
            return self._json({"path": dest, "root": root})
        try:
            body = json.loads(self._body() or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "invalid JSON"}, 400)
        if parsed.path == "/api/browse":
            kind = body.get("type")
            script = ('POSIX path of (choose folder with prompt "Choose a folder")'
                      if kind == "folder" else
                      'POSIX path of (choose file with prompt "Choose a file")')
            p = run(["osascript", "-e", script])
            path = p.stdout.strip().rstrip("/")
            if p.returncode != 0 or not path:
                return self._json({"error": "cancelled"})
            return self._json({"path": path})
        if parsed.path == "/api/scan":
            src = body.get("dir") or ""
            if not os.path.exists(src):
                return self._json({"error": "Path not found"})
            vids = find_videos(src)
            rel = (lambda v: os.path.relpath(v, src)) if os.path.isdir(src) \
                else (lambda v: os.path.basename(v))
            return self._json({
                "count": len(vids),
                "bytes": sum(os.path.getsize(v) for v in vids),
                "files": [{"name": rel(v), "size": os.path.getsize(v)}
                          for v in vids],
            })
        if parsed.path == "/api/fetch-endslate":
            if os.path.isfile(DEFAULT_ENDSLATE):
                return self._json({"path": DEFAULT_ENDSLATE})
            return self._json({"id": start_default_download()})
        if parsed.path == "/api/start":
            src = (body.get("src") or "").strip()
            ends = (body.get("endslate") or "").strip()
            if not ends and os.path.isfile(DEFAULT_ENDSLATE):
                ends = DEFAULT_ENDSLATE
            if not os.path.exists(src):
                return self._json({"error": "Video path not found: " + src})
            if not os.path.isfile(ends):
                return self._json({"error": "Endslate file not found: " + ends})
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                return self._json({"error": "ffmpeg/ffprobe not found on PATH."})
            out = (body.get("out") or "").strip()
            if not out:
                out = (os.path.splitext(src)[0] if os.path.isfile(src)
                       else src.rstrip("/")) + "-endslate"
            bgm_dir = body.get("bgm_dir") or None
            if bgm_dir and not os.path.isdir(bgm_dir):
                return self._json({"error": "BGM folder not found: " + bgm_dir})
            job_id = uuid.uuid4().hex[:8]
            job = {
                "id": job_id, "src": src, "endslate": ends, "out": out,
                "bgm_dir": bgm_dir,
                "selected": body.get("files") or [],
                "bgm_volume": float(body.get("bgm_volume") if body.get("bgm_volume") is not None else 1.0),
                "overlap": float(body.get("overlap") or 1.2),
                "mode": body.get("mode") or "size",
                "crf": int(body.get("crf") or 14),
                "status": "starting", "done": 0, "total": 0, "files": [],
                "cancel": threading.Event(), "proc": None,
            }
            JOBS[job_id] = job
            threading.Thread(target=run_job, args=(job,), daemon=True).start()
            return self._json({"id": job_id, "out": out})
        if parsed.path == "/api/reveal":
            d = (body.get("dir") or "").strip()
            if not d:
                src = (body.get("src") or "").strip()
                if not src:
                    return self._json({"error": "No output folder yet — run a job first."})
                d = (os.path.splitext(src)[0] if os.path.isfile(src)
                     else src.rstrip("/")) + "-endslate"
            if not os.path.isdir(d):
                return self._json({"error": "Output folder does not exist yet: " + d})
            subprocess.Popen(["open", d])
            return self._json({"ok": True, "dir": d})
        if parsed.path == "/api/cancel":
            job = JOBS.get(body.get("id"))
            if job:
                job["cancel"].set()
                if job.get("proc") and job["proc"].poll() is None:
                    job["proc"].terminate()
                return self._json({"ok": True})
            return self._json({"error": "unknown job"}, 404)
        return self._json({"error": "not found"}, 404)


def main():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    os.makedirs(TMP_DIR, exist_ok=True)
    ensure_default_endslate()
    if not shutil.which("ffmpeg"):
        print("ffmpeg not found on PATH. Install it first (brew install ffmpeg).")
        sys.exit(1)
    url = "http://%s:%d" % (HOST, PORT)
    print("Reel Finisher running at " + url)
    print("Press Ctrl+C to stop.")
    threading.Thread(target=lambda: (time.sleep(1), webbrowser.open(url)),
                     daemon=True).start()
    try:
        ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
    except OSError as e:
        print("Could not start on %s: %s" % (url, e))
        sys.exit(1)


if __name__ == "__main__":
    main()