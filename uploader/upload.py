"""Clear as Pi Shorts uploader: official YouTube Data API, your own Google sign-in, run on GitHub Actions.

Rails:
  - Right channel only: stops unless the signed-in channel id is the one in queue.json.
  - Publish order, private with a scheduled public time, not made for kids.
  - No repeats: skips anything in ledger.json or already on the channel with the same title.
  - Stops on the first error. A YouTube daily upload limit ends the run quietly; the next run carries on.
  - A Short whose public time is less than 30 minutes away is never uploaded late; the run stops so a person decides.
  - Never prints a secret or token.
  - After YouTube confirms an upload, its file is removed from the repo (the workflow commits that).

Usage: python uploader/upload.py --dry-run | --max N
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
Q = ROOT / "uploader" / "queue.json"
L = ROOT / "uploader" / "ledger.json"
API = "https://www.googleapis.com/youtube/v3"


class Stop(Exception):
    pass


class DailyLimit(Exception):
    pass


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC  {msg}", flush=True)


def token():
    need = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        raise Stop(f"missing secrets: {', '.join(missing)}")
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["YT_CLIENT_ID"], "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}, timeout=30)
    if r.status_code != 200:
        err = (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}).get("error", r.status_code)
        raise Stop(f"Google refused the sign-in ({err}); check the three secrets")
    tok = r.json()["access_token"]
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{tok}")
    return tok


def api(tok, method, path, **kw):
    r = requests.request(method, f"{API}/{path}", headers={"Authorization": f"Bearer {tok}"}, timeout=60, **kw)
    if r.status_code >= 400:
        try:
            reason = r.json()["error"]["errors"][0]["reason"]
        except Exception:  # noqa: BLE001
            reason = str(r.status_code)
        if reason in ("uploadLimitExceeded", "quotaExceeded", "rateLimitExceeded"):
            raise DailyLimit(reason)
        raise Stop(f"YouTube API {method} {path.split('?')[0]} failed: {reason}")
    return r.json() if r.content else {}


def channel(tok):
    items = api(tok, "GET", "channels", params={"part": "id,snippet,contentDetails,status", "mine": "true"}).get("items", [])
    if not items:
        raise Stop("this sign-in has no YouTube channel")
    return items[0]


def titles_on_channel(tok, uploads):
    out, page = set(), None
    for _ in range(20):
        p = {"part": "snippet", "playlistId": uploads, "maxResults": 50}
        if page:
            p["pageToken"] = page
        try:
            d = api(tok, "GET", "playlistItems", params=p)
        except Stop:
            break
        out |= {i["snippet"]["title"].strip().lower() for i in d.get("items", [])}
        page = d.get("nextPageToken")
        if not page:
            break
    return out


def upload(tok, path, body):
    init = requests.post("https://www.googleapis.com/upload/youtube/v3/videos",
                         params={"uploadType": "resumable", "part": "snippet,status"},
                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8",
                                  "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(path.stat().st_size)},
                         data=json.dumps(body), timeout=60)
    if init.status_code >= 400:
        try:
            reason = init.json()["error"]["errors"][0]["reason"]
        except Exception:  # noqa: BLE001
            reason = str(init.status_code)
        if reason in ("uploadLimitExceeded", "quotaExceeded", "rateLimitExceeded"):
            raise DailyLimit(reason)
        raise Stop(f"YouTube refused to start the upload: {reason}")
    url = init.headers["Location"]
    with open(path, "rb") as f:
        r = requests.put(url, data=f, headers={"Content-Type": "video/mp4"}, timeout=900)
    if r.status_code not in (200, 201):
        raise Stop(f"upload of {path.name} failed with HTTP {r.status_code}")
    return r.json()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max", type=int, default=10)
    a = ap.parse_args()
    q = json.loads(Q.read_text(encoding="utf-8"))
    led = json.loads(L.read_text(encoding="utf-8"))
    try:
        tok = token()
        ch = channel(tok)
        if ch["id"] != q["channel_id"]:
            raise Stop(f"signed in to channel {ch['id']}, not Clear as Pi ({q['channel_id']}). Nothing uploaded.")
        if ch.get("status", {}).get("madeForKids"):
            raise Stop("the channel is set as made for kids")
        log(f"signed in to {ch['snippet']['title']} ({ch['id']})" + (" [dry run]" if a.dry_run else ""))
        on_channel = titles_on_channel(tok, ch["contentDetails"]["relatedPlaylists"]["uploads"])
        now = datetime.now(timezone.utc)
        done = 0
        for it in sorted(q["items"], key=lambda x: x["publish_at"]):
            if it["id"] in led["uploaded"]:
                continue
            if it["title"].strip().lower() in on_channel:
                log(f"skip {it['id']}: a video with this title is already on the channel")
                led["uploaded"][it["id"]] = {"state": "already_on_channel"}
                continue
            when = datetime.fromisoformat(it["publish_at"])
            if when - now < timedelta(minutes=30):
                raise Stop(f"{it['id']} was due {it['publish_at']} and is not up; not uploading it late without a person deciding")
            f = ROOT / it["file"]
            if not f.exists():
                raise Stop(f"file {it['file']} is missing")
            if done >= a.max:
                log(f"reached --max {a.max}; the rest wait for the next run")
                break
            body = {"snippet": {"title": it["title"], "description": it["description"], "tags": it["tags"],
                                "categoryId": q["category_id"], "defaultLanguage": "en", "defaultAudioLanguage": "en"},
                    "status": {"privacyStatus": "private", "publishAt": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                               "selfDeclaredMadeForKids": bool(q["made_for_kids"]), "embeddable": True, "license": "youtube"}}
            if a.dry_run:
                log(f"[dry run] would upload {it['id']} \"{it['title']}\" ({f.stat().st_size / 1e6:.1f} MB) to go public {it['publish_at']}")
                done += 1
                continue
            v = upload(tok, f, body)
            vid = v["id"]
            chk = api(tok, "GET", "videos", params={"part": "status", "id": vid}).get("items", [{}])[0].get("status", {})
            if chk.get("uploadStatus") in ("rejected", "failed"):
                raise Stop(f"YouTube {chk.get('uploadStatus')} {it['id']} ({vid})")
            if not chk.get("publishAt"):
                raise Stop(f"{it['id']} ({vid}) uploaded but has no scheduled time; it is private, check it in Studio")
            led["uploaded"][it["id"]] = {"video_id": vid, "publish_at": it["publish_at"], "at": now.isoformat()}
            L.write_text(json.dumps(led, indent=1), encoding="utf-8")
            subprocess.run(["git", "rm", "-q", it["file"]], cwd=ROOT, check=True)
            log(f"uploaded {it['id']} \"{it['title']}\": https://youtu.be/{vid}, public {it['publish_at']}")
            done += 1
        left = [i["id"] for i in q["items"] if i["id"] not in led["uploaded"]]
        log(f"done this run: {done}; still to upload: {len(left)}")
    except DailyLimit as e:
        log(f"YouTube's daily limit reached ({e}); the next run carries on")
    except Stop as e:
        log(f"STOPPED: {e}")
        L.write_text(json.dumps(led, indent=1), encoding="utf-8")
        sys.exit(1)
    L.write_text(json.dumps(led, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
