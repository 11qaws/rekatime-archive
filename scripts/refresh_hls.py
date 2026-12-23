#!/usr/bin/env python3
"""영상과 소리 재생용 HLS 주소를 갱신합니다.

CHZZK 다시보기의 HLS 주소에는 서명 토큰이 붙어 약 17시간 뒤 만료됩니다.
서버를 두지 않는 대신 이 스크립트를 4시간마다 돌립니다.

페이지 전체를 다시 굽지 않고 **주소만 담은 artifacts/hls.json 하나**를 새로 씁니다.
폰트도 썸네일도 건드리지 않으므로 GitHub Actions 러너에서 몇 초면 끝나고,
로컬 폰트가 없는 환경에서도 돌아갑니다. 페이지는 이 파일을 먼저 읽고,
없거나 실패하면 빌드 시점에 박혀 있던 주소로 되돌아갑니다.

  python scripts/refresh_hls.py --check    남은 시간만 확인
  python scripts/refresh_hls.py            필요할 때만 갱신
  python scripts/refresh_hls.py --force    무조건 갱신
"""

import argparse
import json
import os
import pathlib
import re
import sys
import time
from urllib.parse import urlsplit

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


HERE = pathlib.Path(__file__).resolve().parent
WORKSPACE = HERE.parent
# 작업 폴더에서는 workspace/data → artifacts/hls.json 이지만,
# 배포 저장소는 평평하다(data/sessions.json → hls.json). --data/--out 으로 맞춘다.
DATA = WORKSPACE / "data"
OUT = WORKSPACE.parent / "artifacts" / "hls.json"

# 정기 작업은 --force를 쓴다. 수동 점검의 갱신 기준도 보조 점검과 맞춘다.
RENEW_BELOW_HOURS = 8.0


def expires_at(url):
    stamps = [int(x) for x in re.findall(r"exp=(\d+)", url or "")]
    return min(stamps) if stamps else 0


def describe(url, now=None):
    now = now or time.time()
    exp = expires_at(url)
    if not exp:
        return ("아직 받은 적 없음" if not url else "만료 시각을 읽을 수 없음"), 0.0
    left = (exp - now) / 3600
    stamp = time.strftime("%m-%d %H:%M", time.localtime(exp))
    return ("만료 %s (남음 %.1f시간)" % (stamp, left)) if left > 0 else ("만료됨 %s" % stamp), left


def chzzk_hls(video_id):
    """로그인 없이 받는 다시보기 HLS 주소.

    돌려주는 값은 (주소, 상태) 입니다. 상태는 셋 중 하나입니다.
      ""      받았다
      "gone"  영상이 치지직에서 사라졌다(404) — 다시 시도해도 소용없다
      "fail"  일시적 실패 — 다음 주기에 다시 받으면 된다

    둘을 구분하는 이유: 사라진 영상은 링크를 눌러도 죽은 페이지로 간다.
    화면에서 미리 밝혀 두려면 "못 받았다"와 "없어졌다"를 나눠야 한다.
    """
    import urllib.request
    import urllib.error

    url = "https://api.chzzk.naver.com/service/v3/videos/%s" % video_id
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://chzzk.naver.com/"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            content = json.loads(response.read().decode("utf-8")).get("content") or {}
        raw = content.get("liveRewindPlaybackJson")
        if not raw:
            return "", "fail"
        for media in (json.loads(raw).get("media") or []):
            if media.get("protocol") == "HLS" and media.get("path"):
                return media["path"], ""
        return "", "fail"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            print("  ! %s 영상이 치지직에 없습니다 (404)" % video_id)
            return "", "gone"
        print("  ! %s 주소를 못 받았습니다: HTTP %d" % (video_id, exc.code))
    except Exception as exc:
        print("  ! %s 주소를 못 받았습니다: %s" % (video_id, type(exc).__name__))
    return "", "fail"


def chzzk_sessions():
    path = DATA / "sessions.json"
    if not path.exists():
        raise SystemExit("sessions.json 이 없습니다: %s" % path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    # 작업본은 배열, 배포본은 {"sessions": [...]} 다. 둘 다 받는다.
    rows = raw.get("sessions", []) if isinstance(raw, dict) else raw
    return [s for s in rows if s.get("platform") == "chzzk"]


def alternate_video_ids(sessions):
    path = DATA / "performances.json"
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw.get("performances", []) if isinstance(raw, dict) else raw
    else:
        site_path = DATA.parent / "site-data.json"
        if not site_path.exists():
            return []
        site = json.loads(site_path.read_text(encoding="utf-8"))
        rows = site.get("main", {}).get("performances", [])
    primary = {str(s.get("video_id") or "") for s in sessions}
    found = set()
    for row in rows:
        video_id = str(row.get("source_video_id") or "")
        if not video_id:
            urls = " ".join(str(row.get(key) or "") for key in ("url", "u", "embed", "chzzk_url"))
            match = re.search(r"chzzk\.naver\.com/video/(\d+)", urls)
            video_id = match.group(1) if match else ""
        if video_id and video_id not in primary:
            found.add(video_id)
    return sorted(found)


def load_current():
    if not OUT.exists():
        return {"sessions": {}, "videos": {}}
    payload = json.loads(OUT.read_text(encoding="utf-8"))
    if not isinstance(payload.get("sessions"), dict) or not isinstance(payload.get("videos", {}), dict):
        raise ValueError("invalid HLS snapshot")
    payload.setdefault("videos", {})
    return payload


def usable(url, now):
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and expires_at(url) > now


def refresh(sessions, alternate_ids, current, lookup, now):
    """Retain each valid fallback independently. Never publish a failed batch."""
    by_date = {s["date"]: str(s["video_id"]) for s in sessions}
    if len(by_date) != len(sessions):
        raise ValueError("ambiguous CHZZK session date")
    targets = [("sessions", date, video_id) for date, video_id in by_date.items()]
    targets += [("videos", video_id, video_id) for video_id in alternate_ids]
    previous_gone = {(item.get("date"), str(item["video_id"])) for item in current.get("gone", [])}
    output = {"sessions": {}, "videos": {}, "gone": []}
    failed = []
    renewed = 0
    confirmed_gone = 0
    for section, key, video_id in targets:
        if not video_id.isdigit():
            raise ValueError("invalid CHZZK video ID")
        date = key if section == "sessions" else None
        old = current.get(section, {}).get(key, {})
        url, why = lookup(video_id)
        if why != "gone" and not usable(url, now + RENEW_BELOW_HOURS * 3600):
            time.sleep(1)
            url, why = lookup(video_id)
        if why == "gone":
            confirmed_gone += 1
        if why == "gone" or (not usable(url, now) and (date, video_id) in previous_gone):
            output["gone"].append({"video_id": video_id, **({"date": date} if date else {})})
            continue
        if not usable(url, now + RENEW_BELOW_HOURS * 3600):
            failed.append(video_id)
        else:
            renewed += 1
        # Reject a stale response, including one with a plausible but incorrect exp field.
        old_url = old.get("url", "")
        if usable(old_url, now) and (not usable(url, now) or expires_at(old_url) > expires_at(url)):
            url = old_url
        if usable(url, now):
            output[section][key] = {"url": url, "exp": expires_at(url)}
    if targets and confirmed_gone == len(targets):
        return output
    if not renewed or not output["sessions"]:
        raise RuntimeError("갱신 가능한 방송이 없어 기존 파일을 보존합니다.")
    if failed:
        output["pending"] = failed
    return output


def main():
    parser = argparse.ArgumentParser(description="HLS 주소만 갱신합니다.")
    parser.add_argument("--check", action="store_true", help="남은 시간만 확인합니다")
    parser.add_argument("--force", action="store_true", help="남은 시간과 무관하게 갱신합니다")
    parser.add_argument("--data", help="sessions.json 이 있는 폴더")
    parser.add_argument("--out", help="쓸 hls.json 경로")
    args = parser.parse_args()

    global DATA, OUT
    if args.data: DATA = pathlib.Path(args.data)
    if args.out:  OUT = pathlib.Path(args.out)

    sessions = chzzk_sessions()
    current = load_current()
    current_sessions = current["sessions"]
    current_videos = current["videos"]
    alternate_ids = alternate_video_ids(sessions)

    entries = list(current_sessions.values()) + list(current_videos.values())
    now = int(time.time())
    minimum = min((expires_at(e.get("url")) for e in entries), default=0)
    known = set(current_sessions) | {g.get("date") for g in current.get("gone", [])}
    known_videos = set(current_videos) | {g.get("video_id") for g in current.get("gone", [])}
    incomplete = (current.get("pending") or set(alternate_ids) - known_videos
                  or any(s["date"] not in known for s in sessions))
    print("치지직 방송 %d개 · 주소 %d개 · 최소 잔여 %.1f시간" %
          (len(sessions), len(entries), max(0, minimum - now) / 3600))
    if args.check or (not args.force and not incomplete and minimum > now + RENEW_BELOW_HOURS * 3600):
        return
    payload = refresh(sessions, alternate_ids, current, chzzk_hls, now)
    no_targets = not payload["sessions"]
    if no_targets and payload == {key: value for key, value in current.items() if key != "generated_at"}:
        print("모든 치지직 영상이 404입니다. 갱신할 주소가 없습니다.")
        return
    payload["generated_at"] = int(time.time())
    failed = len(payload.get("pending", []))
    for section in ("sessions", "videos"):
        for key, entry in list(payload[section].items()):
            if entry["exp"] <= payload["generated_at"]:
                del payload[section][key]
    if not no_targets and not payload["sessions"]:
        raise RuntimeError("유효한 주소가 없어 기존 파일을 보존합니다.")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    temp = OUT.with_suffix(OUT.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temp.replace(OUT)
    print("hls.json 갱신 · 방송 %d개 · 보조 %d개 · 재시도 필요 %d개" %
          (len(payload["sessions"]), len(payload["videos"]), failed))
    if failed:
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print("pending=%d" % failed, file=output)
        else:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
