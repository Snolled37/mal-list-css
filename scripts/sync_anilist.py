"""Copy my MAL anime list onto AniList (one way: MAL -> AniList), for titles already on both.

Per title it sets status, episode progress, start/finish dates, the two advanced scores and the
main score:
  advanced  "Should Watch?" <- tag "Should Watch : x/10",  "Review" <- tag "Review Score : x/10"
  score     mean of the two when both are rated, otherwise the MAL score
AniList list is POINT_100 here, so x/10 is sent as x*10.

Titles on MAL but not on AniList are listed, never added; titles only on AniList are left alone.
Reading uses the public API. Writing needs a token in ANILIST_TOKEN (a GitHub secret for the
daily Action; how to make one: README "AniList sync").

  python scripts/sync_anilist.py              # dry run: print what would change
  python scripts/sync_anilist.py --apply      # write (needs ANILIST_TOKEN)
  python scripts/sync_anilist.py --apply --limit 3
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_covers import fetch_list  # noqa: E402

API = "https://graphql.anilist.co"
STATUS = {1: "CURRENT", 2: "COMPLETED", 3: "PAUSED", 4: "DROPPED", 6: "PLANNING"}
TAG = re.compile(r"^(should\s*watch|review\s*scores?)\s*:\s*(-?[\d.]+)\s*/\s*10$", re.I)


def gql(query: str, variables: dict, token: str | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "mal-list-css-sync/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(5):
        req = urllib.request.Request(API, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                out = json.load(r)
            if out.get("errors"):
                raise RuntimeError(out["errors"])
            return out["data"]
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:  # rate limited: AniList says how long to wait
                time.sleep(int(e.headers.get("Retry-After", 60)) + 1)
                continue
            raise RuntimeError(f"HTTP {e.code}: {e.read()[:300]!r}") from e
    raise RuntimeError("rate limited too many times")


def anilist_list(user: str) -> tuple[list[str], dict[int, dict]]:
    q = """query($u:String){
      User(name:$u){mediaListOptions{scoreFormat animeList{advancedScoring}}}
      MediaListCollection(userName:$u,type:ANIME){lists{isCustomList entries{
        id status progress score(format:POINT_100) advancedScores
        startedAt{year month day} completedAt{year month day}
        media{id idMal title{romaji}}}}}}"""
    d = gql(q, {"u": user})
    opts = d["User"]["mediaListOptions"]
    if opts["scoreFormat"] != "POINT_100":
        sys.exit(f"AniList score format is {opts['scoreFormat']}; this script expects POINT_100")
    cats = opts["animeList"]["advancedScoring"]
    entries = {}
    for lst in d["MediaListCollection"]["lists"]:
        if lst["isCustomList"]:
            continue
        for e in lst["entries"]:
            if e["media"]["idMal"]:
                entries[e["media"]["idMal"]] = e
    return cats, entries


def mal_date(s: str | None) -> dict:
    """MAL 'dd-mm-yy' with 00 for unknown parts -> AniList FuzzyDate."""
    m = re.match(r"^(\d\d)-(\d\d)-(\d\d)$", s or "")
    if not m:
        return {"year": None, "month": None, "day": None}
    d, mo, y = (int(x) for x in m.groups())
    return {"year": 2000 + y if y < 70 else 1900 + y, "month": mo or None, "day": d or None}


def two_scores(tags: str | None) -> tuple[float | None, float | None, list[str]]:
    sw = rv = None
    bad = []
    for t in (tags or "").split(","):
        m = TAG.match(t.strip())
        if not m:
            continue
        v = float(m.group(2))
        if not 0 < v <= 10:  # "?/10" never matches; 0, -10 or 100 are typos
            if v != 0:
                bad.append(t.strip())
            continue
        if m.group(1).lower().startswith("should"):
            sw = v
        else:
            rv = v
    return sw, rv, bad


def wanted(it: dict, cats: list[str]) -> tuple[dict, list[str]]:
    sw, rv, bad = two_scores(it.get("tags"))
    score = (sw + rv) / 2 * 10 if sw and rv else (it.get("score") or 0) * 10
    adv = {}
    for c in cats:
        low = c.lower()
        adv[c] = (sw or 0) * 10 if low.startswith("should") else (rv or 0) * 10 if low.startswith("review") else 0
    status = "REPEATING" if it.get("is_rewatching") else STATUS.get(it["status"])
    return {
        "status": status,
        "progress": it.get("num_watched_episodes") or 0,
        "score": round(score, 1),
        "advancedScores": adv,
        "startedAt": mal_date(it.get("start_date_string")),
        "completedAt": mal_date(it.get("finish_date_string")),
    }, bad


def merged(have: dict, want: dict) -> dict:
    """MAL's date, with AniList's month/day filled in where MAL has 00 and the known parts agree."""
    if want["year"] is None:
        return want
    out = dict(want)
    if have["year"] == want["year"] and (want["month"] is None or have["month"] == want["month"]):
        out["month"] = want["month"] or have["month"]
        out["day"] = want["day"] or (have["day"] if out["month"] == have["month"] else None)
    return out


def fmt(d: dict) -> str:
    return "-".join(str(d[p]) if d[p] else "?" for p in ("year", "month", "day")) if d["year"] else "none"


def diff(have: dict, want: dict) -> list[str]:
    out = []
    for k in ("status", "progress"):
        if have[k] != want[k]:
            out.append(f"{k} {have[k]} -> {want[k]}")
    for k in ("startedAt", "completedAt"):
        # MAL often knows only the year (or year + month): keep AniList's fuller date if it agrees
        if any(want[k][p] is not None and have[k][p] != want[k][p] for p in ("year", "month", "day"))                 or (want[k]["year"] is None and have[k]["year"] is not None):
            out.append(f"{k} {fmt(have[k])} -> {fmt(want[k])}")
    if abs((have["score"] or 0) - want["score"]) > 0.5:
        out.append(f"score {have['score']} -> {want['score']}")
    for c, v in want["advancedScores"].items():
        if abs(((have["advancedScores"] or {}).get(c) or 0) - v) > 0.01:
            out.append(f"{c} {(have['advancedScores'] or {}).get(c)} -> {v}")
    return out


SAVE = """mutation($id:Int,$status:MediaListStatus,$progress:Int,$scoreRaw:Int,$adv:[Float],
  $s:FuzzyDateInput,$c:FuzzyDateInput){
  SaveMediaListEntry(id:$id,status:$status,progress:$progress,scoreRaw:$scoreRaw,advancedScores:$adv,
    startedAt:$s,completedAt:$c){id}}"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="Snolled", help="MAL user")
    ap.add_argument("--anilist-user", default="Snolled")
    ap.add_argument("--apply", action="store_true", help="write changes (needs ANILIST_TOKEN)")
    ap.add_argument("--limit", type=int, default=0, help="write at most N titles")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    token = os.environ.get("ANILIST_TOKEN", "").strip()
    if a.apply and not token:
        print("ANILIST_TOKEN not set: nothing written (dry run)")
        a.apply = False

    cats, have = anilist_list(a.anilist_user)
    mal = fetch_list(a.user, "anime")
    missing, todo, typos = [], [], []
    for it in mal:
        e = have.get(it["anime_id"])
        if not e:
            missing.append(str(it.get("anime_title")))
            continue
        want, bad = wanted(it, cats)
        typos += [f"{it.get('anime_title')}: {b}" for b in bad]
        changes = diff(e, want)
        if changes:
            todo.append((it, e, want, changes))

    print(f"MAL {len(mal)} · AniList {len(have)} · to update {len(todo)} · only on MAL {len(missing)}")
    for t in typos:
        print(f"  ! tag out of range, ignored: {t}")
    done = 0
    for it, e, want, changes in todo:
        if a.limit and done >= a.limit:
            break
        print(f"- {it.get('anime_title')}: " + "; ".join(changes))
        if a.apply:
            gql(SAVE, {"id": e["id"], "status": want["status"], "progress": want["progress"],
                       "scoreRaw": round(want["score"]), "adv": [want["advancedScores"][c] for c in cats],
                       "s": merged(e["startedAt"], want["startedAt"]),
                       "c": merged(e["completedAt"], want["completedAt"])}, token)
            time.sleep(2.1)  # AniList allows ~30 requests a minute while degraded
        done += 1
    if missing:
        print(f"only on MAL (not added): {len(missing)}, e.g. " + ", ".join(missing[:8]))
    print(("wrote" if a.apply else "would write") + f" {done} title(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
