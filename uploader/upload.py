"""Clear as Pi uploader (long videos and Shorts): official YouTube Data API, your own Google sign-in,
run on GitHub Actions.

Rails:
  - Right channel only: stops unless the signed-in channel id is the one in queue.json.
  - Publish order, private with a scheduled public time, not made for kids.
  - No repeats: skips anything in ledger.json or already on the channel with the same title.
  - Stops on the first error. A YouTube daily upload limit ends the run quietly; the next run carries on.
  - A Short whose public time is less than 30 minutes away is never uploaded late; the run stops so a person decides.
  - Never prints a secret or token.
  - Daily cap of its own (queue.json "daily_cap"): Clear as Pi shares one Google Cloud project, and so one
    YouTube API quota, with the Survive the Ages autopilot. Every call's cost is counted per quota day
    (midnight to midnight Pacific, when YouTube resets it) in ledger.json, across runs. Before an item
    starts, the run checks that the whole item (upload, thumbnail, captions) fits under the cap; if not,
    it ends quietly and the next quota day carries on in publish order.
  - After YouTube confirms an upload, its file is removed from the repo (the workflow commits that).
  - Files live in the repo root or in media/ (the `media` branch, checked out by the workflow), so big
    long videos can sit on a branch that is replaced batch by batch instead of growing main's history.
  - Long videos: a "thumbnail" (png/jpg) and "captions" (.srt) in the item are set after the upload.
    If one of those fails, the upload is still recorded, the step is retried on the next run, and the run stops.
  - Replacements: an item with "replaces" (an old private video id) and "replaces_item" (the queue item it stands in
    for) is a new version of a video already scheduled. It is uploaded at the same public time; then, only if the old
    copy is still private, the old copy is deleted, and the ledger points replaces_item at the new id so later
    "{url:...}" links use it. A replacement within 60 minutes of its time is skipped (the old copy goes out as planned),
    and the run carries on. A public old copy is never deleted, and NEVER_DELETE ids are never touched.
  - "{url:ITEM_ID}" in a description becomes https://youtu.be/<id> of an item already uploaded
    (how each day's Shorts link to that day's long video). The run stops if that item isn't up yet.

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


# YouTube Data API quota costs, from developers.google.com/youtube/v3/determine_quota_cost (read 23 Dec 2026).
# videos.insert has its own bucket (100 calls a day, 1 each); everything else comes out of the 10,000 units.
COST = {"channels.list": 1, "playlistItems.list": 1, "videos.list": 1, "thumbnails.set": 50, "captions.insert": 400,
        "videos.delete": 50}
NEVER_DELETE = {"FpNBW6XVGJE"}  # Ahsan's own "Circles Draw Pi"; never touched
PACIFIC = timezone(timedelta(hours=-8))  # quota day boundary; YouTube resets at midnight Pacific


def quota_day(now=None):
    """Pacific date of the quota day. Uses -8h all year, so in summer this counter resets an hour after YouTube does: the safe side."""
    return (now or datetime.now(timezone.utc)).astimezone(PACIFIC).strftime("%Y-%m-%d")


class Budget:
    """Units and uploads this uploader has spent in the current quota day, kept in the ledger across runs."""

    def __init__(self, led, cap, now=None):
        self.cap_units = int(cap.get("units", 2500))
        self.cap_uploads = int(cap.get("uploads", 8))
        day = quota_day(now)
        q = led.get("quota") or {}
        if q.get("day") != day:
            q = {"day": day, "units": 0, "uploads": 0}
        led["quota"] = q
        self.q = q

    def fits(self, units=0, uploads=0):
        return self.q["units"] + units <= self.cap_units and self.q["uploads"] + uploads <= self.cap_uploads

    def spend(self, what, n=1):
        """Counts a call before it is made (YouTube charges failed calls too). Ends the run at the cap."""
        if what == "videos.insert":
            if not self.fits(uploads=n):
                raise DailyLimit(f"this uploader's own cap of {self.cap_uploads} uploads a quota day")
            self.q["uploads"] += n
            return
        units = COST[what] * n
        if not self.fits(units=units):
            raise DailyLimit(f"this uploader's own cap of {self.cap_units} quota units a day")
        self.q["units"] += units

    def item_cost(self, it, rec=None):
        """Units an item still needs: the upload check plus any thumbnail and captions not yet done."""
        rec = rec or {}
        units = 0 if rec.get("video_id") else COST["videos.list"]
        if it.get("replaces") and not rec.get("video_id"):
            units += COST["videos.list"] + COST["videos.delete"]
        for key, call in (("thumbnail", "thumbnails.set"), ("captions", "captions.insert")):
            if it.get(key) and rec.get(key) != "done":
                units += COST[call]
        return units, (0 if rec.get("video_id") else 1)

    def summary(self):
        return (f"quota day {self.q['day']} (Pacific): {self.q['units']} of {self.cap_units} units, "
                f"{self.q['uploads']} of {self.cap_uploads} uploads")


BUDGET = None
DRY = False


def save(led):
    """A dry run never changes the ledger, so the real run starts clean."""
    if not DRY:
        L.write_text(json.dumps(led, indent=1), encoding="utf-8")


def spend(what, n=1):
    if BUDGET is not None:
        BUDGET.spend(what, n)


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
    spend(f"{path.split('?')[0]}.list" if method == "GET" else f"{path}.{method.lower()}")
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
    spend("videos.insert")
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


def find_file(name):
    for base in (ROOT, ROOT / "media"):
        f = base / name
        if f.exists():
            return f
    return None


def remove_file(f):
    repo = ROOT / "media" if (ROOT / "media") in f.parents else ROOT
    subprocess.run(["git", "rm", "-q", str(f.relative_to(repo))], cwd=repo, check=True)


def fill_links(text, led):
    import re
    def sub(m):
        rec = led["uploaded"].get(m.group(1), {})
        if not rec.get("video_id"):
            raise Stop(f"description needs the link of {m.group(1)}, which isn't uploaded yet")
        return f"https://youtu.be/{rec['video_id']}"
    return re.sub(r"\{url:([A-Za-z0-9_-]+)\}", sub, text)


def set_thumbnail(tok, vid, f):
    spend("thumbnails.set")
    ctype = "image/png" if f.suffix.lower() == ".png" else "image/jpeg"
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/thumbnails/set", params={"videoId": vid},
                      headers={"Authorization": f"Bearer {tok}", "Content-Type": ctype}, data=f.read_bytes(), timeout=120)
    if r.status_code >= 400:
        raise Stop(f"thumbnail for {vid} refused (HTTP {r.status_code})")


def add_captions(tok, vid, f):
    spend("captions.insert")
    meta = json.dumps({"snippet": {"videoId": vid, "language": "en", "name": "English", "isDraft": False}})
    boundary = "clearaspi-captions"
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
            f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n").encode() + f.read_bytes() + f"\r\n--{boundary}--".encode()
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/captions",
                      params={"part": "snippet", "uploadType": "multipart"},
                      headers={"Authorization": f"Bearer {tok}", "Content-Type": f"multipart/related; boundary={boundary}"},
                      data=body, timeout=120)
    if r.status_code >= 400:
        raise Stop(f"captions for {vid} refused (HTTP {r.status_code})")


def replace_old(tok, it, rec, led):
    """Delete the old private copy that this upload replaces. Called only after the new upload is confirmed scheduled."""
    old = it["replaces"]
    if old in NEVER_DELETE or old == rec["video_id"]:
        raise Stop(f"{it['id']}: refusing to delete {old}")
    items = api(tok, "GET", "videos", params={"part": "status", "id": old}).get("items", [])
    if not items:
        log(f"{it['id']}: old copy {old} is already gone")
        rec["replaced"] = old
    else:
        st = items[0].get("status", {})
        if st.get("privacyStatus") != "private":
            raise Stop(f"{it['id']}: old copy {old} is {st.get('privacyStatus')}, not private; both copies now exist, "
                       f"the new one is {rec['video_id']} and still private. A person must decide which goes.")
        api(tok, "DELETE", "videos", params={"id": old})
        rec["replaced"] = old
        log(f"{it['id']}: deleted the old private copy {old}")
    tgt = it.get("replaces_item")
    if tgt:
        prev = led["uploaded"].get(tgt, {})
        led["uploaded"][tgt] = dict(prev, video_id=rec["video_id"], old_video_id=old, replaced_by=it["id"])


def extras(tok, it, rec, dry):
    """Thumbnail and captions for an uploaded long video; records each step so a failure is retried."""
    for key, fn in (("thumbnail", set_thumbnail), ("captions", add_captions)):
        if not it.get(key) or rec.get(key) == "done":
            continue
        f = find_file(it[key])
        if f is None:
            raise Stop(f"{key} file {it[key]} for {it['id']} is missing")
        if dry:
            log(f"[dry run] would set {key} for {it['id']} from {it[key]}")
            continue
        rec[key] = "pending"
        fn(tok, rec["video_id"], f)
        rec[key] = "done"
        remove_file(f)
        log(f"{key} set for {it['id']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max", type=int, default=10)
    a = ap.parse_args()
    q = json.loads(Q.read_text(encoding="utf-8"))
    led = json.loads(L.read_text(encoding="utf-8"))
    global BUDGET, DRY
    DRY = a.dry_run
    BUDGET = Budget(led, q.get("daily_cap", {}))
    try:
        tok = token()
        ch = channel(tok)
        if ch["id"] != q["channel_id"]:
            raise Stop(f"signed in to channel {ch['id']}, not Clear as Pi ({q['channel_id']}). Nothing uploaded.")
        if ch.get("status", {}).get("madeForKids"):
            raise Stop("the channel is set as made for kids")
        log(f"signed in to {ch['snippet']['title']} ({ch['id']})" + (" [dry run]" if a.dry_run else ""))
        log("so far " + BUDGET.summary())
        on_channel = titles_on_channel(tok, ch["contentDetails"]["relatedPlaylists"]["uploads"])
        now = datetime.now(timezone.utc)
        done = 0
        for it in sorted(q["items"], key=lambda x: x["publish_at"]):
            if it["id"] in led["uploaded"]:
                rec = led["uploaded"][it["id"]]
                if rec.get("video_id") and any(rec.get(k) != "done" for k in ("thumbnail", "captions") if it.get(k)):
                    units, _ = BUDGET.item_cost(it, rec)
                    if not BUDGET.fits(units=units):
                        raise DailyLimit(f"the thumbnail and captions still due for {it['id']} would pass the daily cap")
                    if a.dry_run:
                        BUDGET.q["units"] += units
                    try:
                        extras(tok, it, rec, a.dry_run)
                    finally:
                        save(led)
                continue
            when = datetime.fromisoformat(it["publish_at"])
            if it.get("replaces"):
                if when - now < timedelta(minutes=60):
                    log(f"skip {it['id']}: too close to {it['publish_at']}; the old copy {it['replaces']} goes out as planned")
                    led["uploaded"][it["id"]] = {"state": "replacement_too_late"}
                    continue
            elif it["title"].strip().lower() in on_channel:
                log(f"skip {it['id']}: a video with this title is already on the channel")
                led["uploaded"][it["id"]] = {"state": "already_on_channel"}
                continue
            if when - now < timedelta(minutes=30):
                raise Stop(f"{it['id']} was due {it['publish_at']} and is not up; not uploading it late without a person deciding")
            f = find_file(it["file"])
            if f is None:
                raise Stop(f"file {it['file']} is missing")
            if done >= a.max:
                log(f"reached --max {a.max}; the rest wait for the next run")
                break
            units, ups = BUDGET.item_cost(it)
            if not BUDGET.fits(units=units, uploads=ups):
                raise DailyLimit(f"{it['id']} needs {units} quota units and {ups} upload, which would pass the daily cap; "
                                 f"it and the rest wait for the next quota day, in publish order")
            if a.dry_run:
                BUDGET.q["units"] += units
                BUDGET.q["uploads"] += ups
            desc = fill_links(it["description"], led) if not a.dry_run else it["description"]
            body = {"snippet": {"title": it["title"], "description": desc, "tags": it["tags"],
                                "categoryId": q["category_id"], "defaultLanguage": "en", "defaultAudioLanguage": "en"},
                    "status": {"privacyStatus": "private", "publishAt": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                               "selfDeclaredMadeForKids": bool(q["made_for_kids"]), "embeddable": True, "license": "youtube"}}
            if a.dry_run:
                log(f"[dry run] would upload {it['id']} \"{it['title']}\" ({f.stat().st_size / 1e6:.1f} MB) to go public {it['publish_at']}"
                    + (f", then delete the old private copy {it['replaces']}" if it.get("replaces") else ""))
                for key in ("thumbnail", "captions"):
                    if it.get(key) and find_file(it[key]) is None:
                        raise Stop(f"{key} file {it[key]} for {it['id']} is missing")
                done += 1
                continue
            v = upload(tok, f, body)
            vid = v["id"]
            chk = api(tok, "GET", "videos", params={"part": "status", "id": vid}).get("items", [{}])[0].get("status", {})
            if chk.get("uploadStatus") in ("rejected", "failed"):
                raise Stop(f"YouTube {chk.get('uploadStatus')} {it['id']} ({vid})")
            if not chk.get("publishAt"):
                raise Stop(f"{it['id']} ({vid}) uploaded but has no scheduled time; it is private, check it in Studio")
            rec = {"video_id": vid, "publish_at": it["publish_at"], "at": now.isoformat()}
            led["uploaded"][it["id"]] = rec
            save(led)
            if it.get("replaces"):
                try:
                    replace_old(tok, it, rec, led)
                finally:
                    save(led)
            remove_file(f)
            log(f"uploaded {it['id']} \"{it['title']}\": https://youtu.be/{vid}, public {it['publish_at']}")
            done += 1
            try:
                extras(tok, it, rec, False)
            finally:
                save(led)
        left = [i["id"] for i in q["items"] if i["id"] not in led["uploaded"]]
        log(f"done this run: {done}; still to upload: {len(left)}")
        log("used " + BUDGET.summary() + (" (dry run: counted as if uploaded, not saved)" if a.dry_run else ""))
    except DailyLimit as e:
        log(f"daily limit reached ({e}); the next run carries on")
        log("used " + BUDGET.summary())
    except Stop as e:
        log(f"STOPPED: {e}")
        save(led)
        sys.exit(1)
    save(led)


if __name__ == "__main__":
    main()
