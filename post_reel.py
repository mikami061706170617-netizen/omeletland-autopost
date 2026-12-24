#!/usr/bin/env python3
"""Omelet Land Tbilisi — リールの自動投稿（Instagram Reels + ストーリーズ + Facebookページ動画）。

標準ライブラリのみ。写真の毎朝投稿（post.py）とは独立して動く。
必要な環境変数: IG_USER_ID / FB_PAGE_ID / PAGE_TOKEN
任意: DRY_RUN=true, VIDEO_BASE_URL, POST_STORY=false（ストーリーズに出さない）
"""
import json
import os
import sys

import promo
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
TBILISI = timezone(timedelta(hours=4))
VERSIONS = ["v23.0", "v22.0", "v21.0", ""]
POLL_SECONDS = 600          # 動画は処理に時間がかかる（最大10分待つ）


def today_str():
    # 「投稿の日」は朝6時に切り替わる。GitHub の予約が数時間遅れて夜中0時を過ぎても、前の日の分として数える
    return (datetime.now(TBILISI) - timedelta(hours=6)).strftime("%Y-%m-%d")


def load_json(name, default=None):
    path = os.path.join(ROOT, name)
    if not os.path.exists(path) and default is not None:
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(os.path.join(ROOT, "state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _request(url, params, method):
    data = urllib.parse.urlencode(params).encode()
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode())
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode())


def api(path, params, method="GET"):
    errors = []
    for v in VERSIONS:
        base = "https://graph.facebook.com/" + (v + "/" if v else "")
        try:
            return _request(base + path, params, method)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            errors.append("%s -> %s %s" % (v or "(no version)", e.code, body[:400]))
            low = body.lower()
            if not ("unsupported get request" in low or "unsupported post request" in low
                    or "unknown path" in low or "version" in low):
                raise RuntimeError(" | ".join(errors))
        except Exception as e:
            errors.append("%s -> %s" % (v or "(no version)", e))
    raise RuntimeError(" | ".join(errors))


def video_urls(post):
    """raw.githubusercontent を第一候補、jsDelivr を予備に使う。"""
    explicit = os.environ.get("VIDEO_BASE_URL")
    if explicit:
        base = explicit if explicit.endswith("/") else explicit + "/"
        return [urllib.parse.urljoin(base, post["video"])]
    repo = os.environ.get("GITHUB_REPOSITORY")
    # kick/reel から起動しても、動画は main に置いてあるので必ず main を見る
    ref = os.environ.get("MEDIA_REF", "main")
    if not repo:
        raise RuntimeError("VIDEO_BASE_URL か GITHUB_REPOSITORY が必要です")
    return [
        "https://raw.githubusercontent.com/%s/%s/%s" % (repo, ref, post["video"]),
        "https://cdn.jsdelivr.net/gh/%s@%s/%s" % (repo, ref, post["video"]),
    ]


def slots_due(now=None):
    """SLOTS（トビリシ時刻 "HH:MM,HH:MM"）のうち、今日もう来ている枠の数。
    SLOTS が無いときや手動実行（EVENT=workflow_dispatch）のときは None（制限しない）。
    1日の区切りは today_str と同じ朝6時。枠の10分前から「来た」とみなす。"""
    slots = [x.strip() for x in os.environ.get("SLOTS", "").split(",") if x.strip()]
    if not slots or os.environ.get("EVENT", "") == "workflow_dispatch":
        return None
    now = now or datetime.now(TBILISI)
    shifted = now - timedelta(hours=6)
    mins = shifted.hour * 60 + shifted.minute + 360      # 朝6時起点の「その日の分」
    n = 0
    for x in slots:
        h, m = x.split(":")
        sm = int(h) * 60 + int(m)
        if sm < 360:
            sm += 1440
        if mins >= sm - 10:
            n += 1
    return n


def pick(reels, state):
    order = reels["order"]
    posted = {h["id"] for h in state.get("reels_history", [])}
    today = today_str()
    hist = state.get("reels_history", [])
    per_day = max(1, int(os.environ.get("MAX_PER_DAY", "1") or 1))
    if sum(1 for h in hist if h.get("date") == today) >= per_day:
        return None, "今日はすでにリールを %d 本出しています" % per_day
    # 予約が遅れて2本が続けて出ないよう、前のリールから4時間はあける
    last_at = next((h.get("at") for h in reversed(hist) if h.get("at")), None)
    if last_at and datetime.now(TBILISI) - datetime.fromisoformat(last_at) < timedelta(hours=4):
        return None, "前のリールから4時間たっていません"
    # 時刻どおりの起動（kick ブランチへの push）を正にし、遅れて来た予備の schedule は
    # 「もう来ているはずの枠の数」より少ないときだけ出す（SLOTS="12:37,19:37"、手動実行は対象外）
    due = slots_due()
    if due is not None and sum(1 for h in hist if h.get("date") == today) >= due:
        return None, "この時刻の枠はもう出しています（%d 枠分）" % due
    for pid in order:
        if pid not in posted:
            return pid, None
    return None, "未投稿のリールがありません（新しく撮ったら reels.json に足してください）"


def publish_instagram(ig_user, token, url, caption, media_type="REELS"):
    """REELS（フィード＋リール）または STORIES（ストーリーズ）を出す。"""
    params = {"media_type": media_type, "video_url": url, "access_token": token}
    if media_type == "REELS":
        params.update({"caption": caption, "share_to_feed": "true"})
        loc = os.environ.get("IG_LOCATION_ID")
        if loc:
            params["location_id"] = loc
    try:
        container = api("%s/media" % ig_user, params, "POST")["id"]
    except RuntimeError as e:
        if "location_id" not in params:
            raise
        # 場所が使えなくても投稿は止めない（場所なしでもう一度）
        print("場所タグが使えなかったので、場所なしで出します: %s" % str(e)[:200])
        params.pop("location_id")
        container = api("%s/media" % ig_user, params, "POST")["id"]

    waited = 0
    while waited < POLL_SECONDS:
        info = api(container, {"fields": "status_code,status", "access_token": token})
        status = info.get("status_code")
        if status == "FINISHED":
            break
        if status == "ERROR":
            raise RuntimeError("IGの動画処理に失敗: %s" % info.get("status"))
        time.sleep(10)
        waited += 10
    else:
        raise RuntimeError("IGの動画処理が%d秒以内に終わりませんでした" % POLL_SECONDS)

    media_id = api("%s/media_publish" % ig_user,
                   {"creation_id": container, "access_token": token}, "POST")["id"]
    permalink = ""
    if media_type == "REELS":
        try:
            permalink = api(media_id, {"fields": "permalink", "access_token": token}).get("permalink", "")
        except Exception:
            pass
    return media_id, permalink


def publish_facebook(page_id, token, url, caption):
    res = api("%s/videos" % page_id,
              {"file_url": url, "description": caption, "access_token": token}, "POST")
    vid = res.get("id", "")
    return vid, ("https://www.facebook.com/%s/videos/%s" % (page_id, vid) if vid else "")


def run_story(story_id, dry):
    """ストーリーズだけを1本出す（手動実行用。リールの枠・順番・reels_history は使わない）。
    stories.json の posts にある動画を STORY_ID で指定する。同じ動画は二度出さない。"""
    stories = load_json("stories.json")
    state = load_json("state.json", {"history": []})
    post = stories["posts"].get(story_id)
    if not post:
        print("stories.json に %s がありません" % story_id, file=sys.stderr)
        return 1
    if any(h.get("id") == story_id for h in state.get("stories_history", [])):
        print("停止: %s はもうストーリーズに出しています" % story_id)
        return 0
    urls = video_urls(post)
    print("ストーリーズ: %s — %s" % (story_id, post["title"]))
    print("動画URL : %s" % urls[0])
    if dry:
        print("\n--- DRY RUN: 実際には投稿していません ---")
        return 0
    ig_user = os.environ.get("IG_USER_ID")
    token = os.environ.get("PAGE_TOKEN")
    if not ig_user or not token:
        print("Secrets が足りません: IG_USER_ID / PAGE_TOKEN", file=sys.stderr)
        return 1
    media_id = ""
    last_err = None
    for url in urls:
        try:
            media_id, _ = publish_instagram(ig_user, token, url, "", "STORIES")
            print("ストーリーズに投稿しました: %s" % media_id)
            break
        except Exception as e:
            last_err = e
            print("この動画URLでは失敗しました（次を試します）: %s" % e, file=sys.stderr)
    else:
        raise RuntimeError("ストーリーズへの投稿に失敗しました: %s" % last_err)
    state.setdefault("stories_history", []).append({
        "id": story_id, "date": today_str(),
        "at": datetime.now(TBILISI).isoformat(timespec="minutes"), "story": media_id})
    save_state(state)
    print("state.json に記録しました")
    return 0


def main():
    dry = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    story_id = os.environ.get("STORY_ID", "").strip()
    if story_id:
        return run_story(story_id, dry)
    reels = load_json("reels.json")
    state = load_json("state.json", {"history": []})

    forced = os.environ.get("REEL_ID", "").strip()
    if forced:
        done = {h["id"] for h in state.get("reels_history", [])}
        pid, stop = (forced, None) if forced in reels["posts"] and forced not in done else (None, "指定のリールが無いか、もう出しています")
    else:
        pid, stop = pick(reels, state)
    if stop:
        print("停止: %s" % stop)
        return 0

    post = reels["posts"][pid]
    ig_user = os.environ.get("IG_USER_ID")
    page_id = os.environ.get("FB_PAGE_ID")
    token = os.environ.get("PAGE_TOKEN")

    missing = [k for k, v in (("IG_USER_ID", ig_user), ("FB_PAGE_ID", page_id),
                              ("PAGE_TOKEN", token)) if not v]
    if missing and not dry:
        print("Secrets が足りません: %s" % ", ".join(missing), file=sys.stderr)
        return 1

    post = dict(post, caption=promo.apply(post["caption"], today_str()))   # 期間限定のお知らせ（promo.json）
    urls = video_urls(post)
    print("今日のリール: %s — %s" % (pid, post["title"]))
    print("動画URL : %s" % urls[0])
    print("文字数  : %d / ハッシュタグ %d 個" % (len(post["caption"]), post["caption"].count("#")))

    if dry:
        print("\n--- DRY RUN: 実際には投稿していません ---")
        print(post["caption"])
        return 0

    ig_id = ig_link = ""
    last_err = None
    for url in urls:
        try:
            ig_id, ig_link = publish_instagram(ig_user, token, url, post["caption"])
            print("Instagram に投稿しました: %s" % (ig_link or ig_id))
            break
        except Exception as e:
            last_err = e
            print("この動画URLでは失敗しました（次を試します）: %s" % e, file=sys.stderr)
    else:
        raise RuntimeError("Instagramへの投稿に失敗しました: %s" % last_err)

    # 同じ動画をストーリーズにも出す（失敗してもリールは活かす）
    story_id = ""
    if os.environ.get("POST_STORY", "true").lower() not in ("0", "false", "no"):
        for url in urls:
            try:
                story_id, _ = publish_instagram(ig_user, token, url, "", "STORIES")
                print("ストーリーズに投稿しました: %s" % story_id)
                break
            except Exception as e:
                print("ストーリーズは失敗しました（リールは成功）: %s" % e, file=sys.stderr)

    fb_id = fb_link = ""
    try:
        if os.environ.get("NO_FB"):
            raise RuntimeError("NO_FB 指定のため出しません")
        fb_id, fb_link = publish_facebook(page_id, token, urls[0], post["caption"])
        print("Facebook に投稿しました: %s" % (fb_link or fb_id))
    except Exception as e:
        print("Facebook は失敗しました（Instagramは成功）: %s" % e, file=sys.stderr)

    state.setdefault("reels_history", []).append({
        "id": pid, "date": today_str(), "at": datetime.now(TBILISI).isoformat(timespec="minutes"), "ig": ig_id, "ig_link": ig_link, "fb": fb_id,
        "story": story_id,
    })
    save_state(state)
    print("state.json に記録しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
