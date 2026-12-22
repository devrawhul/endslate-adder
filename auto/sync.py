#!/usr/bin/env python3
"""Daily Reel Finisher sync.

For every .mp4 under the source Drive folder, render it with the endslate and
upload it into the matching subfolder of the destination Drive folder. Files
already present at the destination are skipped, so reruns are safe.

Drive I/O uses rclone (remote "reeldrive", configured with the org-internal
OAuth client). Rendering uses the Reel Finisher module.
"""
import argparse
import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import traceback

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUTO_DIR = os.path.join(APP_DIR, "auto")
CACHE_DIR = os.path.join(AUTO_DIR, "cache")
LOG_DIR = os.path.join(AUTO_DIR, "logs")

SRC_ROOT = os.environ.get("SRC_ROOT_ID", "1_7Isb6DmB4WSeXzHT6UYfPSnF_ko3bUB")
DST_ROOT = os.environ.get("DST_ROOT_ID", "141NOgHpUF1pK6Yc_7PkVDaLezjWfEK0B")
REMOTE = os.environ.get("RCLONE_REMOTE", "reeldrive")
ARCHIVE_DIR = "processed [ignore]"
ENDSLATE = os.environ.get(
    "ENDSLATE_PATH", os.path.join(APP_DIR, "Assets", "lenskart - end slate.mov"))
RCLONE = shutil.which("rclone") or "/opt/homebrew/bin/rclone"
RCLONE_CONF = os.path.expanduser("~/.config/rclone/rclone.conf")
VIDEO_EXTS = (".mp4", ".mov", ".m4v")


def load_finisher():
    spec = importlib.util.spec_from_file_location(
        "reel_finisher", os.path.join(APP_DIR, "reel_finisher.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Log:
    def __init__(self, name):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.path = os.path.join(LOG_DIR, name + ".log")
        self.fh = open(self.path, "a", encoding="utf-8")

    def __call__(self, msg):
        line = "%s  %s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        print(line, flush=True)
        self.fh.write(line + "\n")
        self.fh.flush()


def run(cmd, log=None, check=True):
    if log:
        log("$ " + " ".join(cmd[:3]) + " ...")
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("%s failed (%d): %s" % (cmd[0], p.returncode,
                                                   (p.stderr or "")[-1500:]))
    return p


def root_flag(root_id):
    return ["--drive-root-folder-id", root_id, "--config", RCLONE_CONF]


def lsjson(root_id, log):
    p = run([RCLONE, "lsjson", "%s:" % REMOTE, "--recursive", "--files-only",
             "--no-mimetype", "--no-modtime"] + root_flag(root_id), log)
    return json.loads(p.stdout or "[]")


def remote_path(rel):
    return "%s:%s" % (REMOTE, rel.replace(os.sep, "/").lstrip("/"))


def download(rel, dest, log):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    run([RCLONE, "copyto", remote_path(rel), dest] + root_flag(SRC_ROOT), log)


def upload(local, rel, log):
    run([RCLONE, "copyto", local, remote_path(rel), "--drive-acknowledge-abuse"]
        + root_flag(DST_ROOT), log)


def destination_size(rel, log):
    """Size in bytes of a destination file, or None if it is not there."""
    p = run([RCLONE, "lsjson", remote_path(rel)] + root_flag(DST_ROOT),
            log, check=False)
    if p.returncode != 0 or not (p.stdout or "").strip():
        return None
    try:
        data = json.loads(p.stdout)
        if isinstance(data, list):
            data = data[0] if data else None
        return int((data or {}).get("Size") or 0) or None
    except (ValueError, TypeError, IndexError):
        return None


def trash_source(rel, log):
    """Move a processed source video to the Drive trash."""
    run([RCLONE, "deletefile", remote_path(rel), "--drive-use-trash"]
        + root_flag(SRC_ROOT), log)


def archive_source(rel, log):
    """Clear a processed source video out of its working folder.

    Trashes it when the account owns it; teammates' files cannot be deleted,
    so those are moved into the source folder's processed/ directory instead.
    """
    try:
        trash_source(rel, log)
        return "trashed"
    except Exception:  # noqa: BLE001
        run([RCLONE, "moveto", remote_path(rel),
             remote_path(ARCHIVE_DIR + "/" + rel.replace(os.sep, "/"))]
            + root_flag(SRC_ROOT), log)
        return "moved to " + ARCHIVE_DIR + "/"


def source_videos(log):
    """Videos in the source tree, excluding the archive folder."""
    out = []
    for f in lsjson(SRC_ROOT, log):
        path = f["Path"]
        head = path.split("/", 1)[0].strip().lower()
        if head.startswith("_processed") or head.startswith("processed"):
            continue
        if path.lower().endswith(VIDEO_EXTS):
            out.append(f)
    out.sort(key=lambda f: f["Path"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="process at most N videos")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--single", help="process one source-relative path only")
    ap.add_argument("--keep-source", action="store_true",
                    help="do not trash source videos after a verified upload")
    ap.add_argument("--purge-existing", action="store_true",
                    help="trash source videos that already have an output at the destination")
    args = ap.parse_args()

    os.makedirs(CACHE_DIR, exist_ok=True)
    log = Log("run-" + dt.date.today().isoformat())
    log("=== start (pid %d) ===" % os.getpid())

    if not os.path.isfile(ENDSLATE):
        log("FATAL endslate missing: " + ENDSLATE)
        return 2
    if not os.path.exists(RCLONE):
        log("FATAL rclone missing")
        return 2

    rf = load_finisher()
    ends = rf.probe(ENDSLATE)

    existing = {f["Path"].lower(): f for f in lsjson(DST_ROOT, log)}
    log("destination has %d files" % len(existing))

    sources = source_videos(log)
    log("source has %d videos" % len(sources))

    if args.purge_existing:
        purged = skipped_perm = 0
        for f in sources:
            out_rel = os.path.splitext(f["Path"])[0] + ".mp4"
            hit = existing.get(out_rel.lower())
            if not hit:
                continue
            s_src, s_dst = int(f.get("Size") or 0), int(hit.get("Size") or 0)
            if s_src and s_dst and abs(s_src - s_dst) <= max(2048, s_src * 0.15):
                try:
                    how = archive_source(f["Path"], log)
                    log("   cleared source (%s): %s" % (how, f["Path"]))
                    purged += 1
                except Exception as e:  # noqa: BLE001
                    skipped_perm += 1
                    log("   could not clear %s: %s" % (f["Path"], str(e)[-160:]))
        log("purged %d source video(s), %d left in place" % (purged, skipped_perm))
        if not args.single:
            sources = source_videos(log)

    if args.single:
        sources = [f for f in sources if f["Path"] == args.single]

    todo = [f for f in sources if f["Path"].lower() not in existing]
    if args.limit:
        todo = todo[:args.limit]
    log("%d video(s) to process" % len(todo))
    if args.dry_run:
        for f in todo:
            log("would process " + f["Path"])
        return 0

    ok = failed = 0
    for f in todo:
        rel = f["Path"]
        out_rel = os.path.splitext(rel)[0] + ".mp4"
        local_src = os.path.join(CACHE_DIR, "src", rel)
        local_out = os.path.join(CACHE_DIR, "out", out_rel)
        try:
            log("-> " + rel)
            download(rel, local_src, log)
            os.makedirs(os.path.dirname(local_out), exist_ok=True)
            job = {"cancel": threading.Event(), "proc": None}
            cfg = {"overlap": 1.2, "mode": "size", "crf": 14,
                   "bgm_volume": 1.0, "bgm_path": None}
            tmpdir = os.path.join(CACHE_DIR, "tmp")
            os.makedirs(tmpdir, exist_ok=True)
            info = rf.process_video(local_src, local_out, ENDSLATE, ends, cfg, job, tmpdir)
            log("   rendered %.1fMB -> %.1fMB" % (info["src_size"] / 1e6,
                                                 info["out_size"] / 1e6))
            upload(local_out, out_rel, log)
            log("   uploaded -> " + out_rel)
            local_size = os.path.getsize(local_out)
            got = destination_size(out_rel, log)
            if got and abs(got - local_size) <= max(2048, local_size * 0.01):
                if not args.keep_source:
                    try:
                        how = archive_source(rel, log)
                        log("   source " + how)
                    except Exception as e:  # noqa: BLE001
                        log("   source left in place: %s" % str(e)[-160:])
            else:
                log("   WARNING: destination size %s vs local %d — source kept, check manually"
                    % (got, local_size))
            ok += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            log("   FAILED %s: %s" % (rel, e))
            log(traceback.format_exc()[-800:])
        finally:
            for p in (local_src, local_out):
                try:
                    os.remove(p)
                except OSError:
                    pass

    log("=== done: %d uploaded, %d failed, %d total ===" % (ok, failed, len(todo)))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
