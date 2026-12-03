"""freebel.stats — persistent Minecraft Bedrock playtime and habit statistics."""

import datetime as _dt
import json
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .config import DATA

STATS_FILE = DATA / "stats.json"
_LOCK = threading.Lock()
_ACTIVE_SESSION: dict[str, Any] | None = None

_WEEKDAYS = [
    ("Mon", "Monday"),
    ("Tue", "Tuesday"),
    ("Wed", "Wednesday"),
    ("Thu", "Thursday"),
    ("Fri", "Friday"),
    ("Sat", "Saturday"),
    ("Sun", "Sunday"),
]


def _default_data() -> dict[str, Any]:
    return {
        "firstPlayedAt": "",
        "lastPlayedAt": "",
        "totalSeconds": 0,
        "sessionsCount": 0,
        "longestSessionSeconds": 0,
        "lastSessionSeconds": 0,
        "dailySeconds": {},
        "weekdaySeconds": {short: 0 for short, _ in _WEEKDAYS},
        "weekdaySessions": {short: 0 for short, _ in _WEEKDAYS},
        "editionSeconds": {"release": 0, "preview": 0},
        "recentSessions": [],
    }


def _load_unlocked() -> dict[str, Any]:
    base = _default_data()
    try:
        raw = json.loads(STATS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in (
                "firstPlayedAt",
                "lastPlayedAt",
                "totalSeconds",
                "sessionsCount",
                "longestSessionSeconds",
                "lastSessionSeconds",
            ):
                if k in raw:
                    base[k] = raw[k]
            if isinstance(raw.get("dailySeconds"), dict):
                base["dailySeconds"] = {str(k): int(v) for k, v in raw["dailySeconds"].items() if int(v) >= 0}
            if isinstance(raw.get("weekdaySeconds"), dict):
                for short, _ in _WEEKDAYS:
                    base["weekdaySeconds"][short] = int(raw["weekdaySeconds"].get(short, 0))
            if isinstance(raw.get("weekdaySessions"), dict):
                for short, _ in _WEEKDAYS:
                    base["weekdaySessions"][short] = int(raw["weekdaySessions"].get(short, 0))
            if isinstance(raw.get("editionSeconds"), dict):
                base["editionSeconds"]["release"] = int(raw["editionSeconds"].get("release", 0))
                base["editionSeconds"]["preview"] = int(raw["editionSeconds"].get("preview", 0))
            if isinstance(raw.get("recentSessions"), list):
                base["recentSessions"] = raw["recentSessions"][:10]
    except (OSError, ValueError, TypeError):
        pass
    return base


def _save_unlocked(data: dict[str, Any]) -> None:
    STATS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".stats-", dir=STATS_FILE.parent)
    tmp = Path(tmp_path)
    try:
        with open(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        tmp.replace(STATS_FILE)
    finally:
        tmp.unlink(missing_ok=True)


def _iso_local(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _apply_interval(data: dict[str, Any], start_ts: float, end_ts: float, edition: str, version: str) -> None:
    duration = max(0, int(round(end_ts - start_ts)))
    if not data["firstPlayedAt"]:
        data["firstPlayedAt"] = _iso_local(start_ts)
    data["lastPlayedAt"] = _iso_local(end_ts)
    data["sessionsCount"] = int(data.get("sessionsCount", 0)) + 1
    data["totalSeconds"] = int(data.get("totalSeconds", 0)) + duration
    data["lastSessionSeconds"] = duration
    if duration > int(data.get("longestSessionSeconds", 0)):
        data["longestSessionSeconds"] = duration

    ed = "preview" if str(edition).lower() == "preview" else "release"
    data["editionSeconds"][ed] = int(data["editionSeconds"].get(ed, 0)) + duration

    # Distribute seconds accurately across local calendar days (handles midnight crossings)
    cur = start_ts
    end = max(start_ts, end_ts)
    start_weekday_short = _WEEKDAYS[_dt.datetime.fromtimestamp(start_ts).weekday()][0]
    data["weekdaySessions"][start_weekday_short] = int(data["weekdaySessions"].get(start_weekday_short, 0)) + 1

    if duration == 0:
        day_key = _dt.datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
        data["dailySeconds"][day_key] = int(data["dailySeconds"].get(day_key, 0))
    else:
        while cur < end:
            dt_cur = _dt.datetime.fromtimestamp(cur)
            next_midnight = (dt_cur + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            seg_end = min(end, next_midnight.timestamp())
            seg_secs = max(1, int(round(seg_end - cur))) if seg_end > cur else 0
            day_key = dt_cur.strftime("%Y-%m-%d")
            w_short = _WEEKDAYS[dt_cur.weekday()][0]
            data["dailySeconds"][day_key] = int(data["dailySeconds"].get(day_key, 0)) + seg_secs
            data["weekdaySeconds"][w_short] = int(data["weekdaySeconds"].get(w_short, 0)) + seg_secs
            if seg_end <= cur:
                break
            cur = seg_end

    recent = list(data.get("recentSessions", []))
    recent.insert(
        0,
        {
            "startedAt": _iso_local(start_ts),
            "endedAt": _iso_local(end_ts),
            "durationSeconds": duration,
            "edition": ed,
            "version": str(version or "latest"),
        },
    )
    data["recentSessions"] = recent[:10]


def begin_session(edition: str = "release", version: str = "latest") -> None:
    """Mark a live Minecraft play session as started."""
    global _ACTIVE_SESSION
    now = time.time()
    with _LOCK:
        _ACTIVE_SESSION = {
            "startedAt": now,
            "edition": "preview" if str(edition).lower() == "preview" else "release",
            "version": str(version or "latest"),
        }
        data = _load_unlocked()
        if not data["firstPlayedAt"]:
            data["firstPlayedAt"] = _iso_local(now)
            _save_unlocked(data)


def end_session(start_ts: float | None = None, edition: str = "release", version: str = "latest") -> None:
    """Persist a completed Minecraft play session."""
    global _ACTIVE_SESSION
    now = time.time()
    with _LOCK:
        active = _ACTIVE_SESSION
        _ACTIVE_SESSION = None
        if active is not None:
            s_ts = float(active["startedAt"])
            ed = str(active.get("edition") or edition)
            ver = str(active.get("version") or version)
        elif start_ts is not None:
            s_ts = float(start_ts)
            ed = edition
            ver = version
        else:
            return
        data = _load_unlocked()
        _apply_interval(data, s_ts, now, ed, ver)
        _save_unlocked(data)


def _compute_streaks(daily_seconds: dict[str, int]) -> tuple[int, int]:
    played_dates = sorted(
        _dt.date.fromisoformat(d)
        for d, secs in daily_seconds.items()
        if secs > 0
    )
    if not played_dates:
        return 0, 0

    best = 1
    run = 1
    for i in range(1, len(played_dates)):
        if (played_dates[i] - played_dates[i - 1]).days == 1:
            run += 1
            best = max(best, run)
        else:
            run = 1

    today = _dt.date.today()
    latest = played_dates[-1]
    if (today - latest).days > 1:
        current = 0
    else:
        current = 1
        idx = len(played_dates) - 1
        while idx > 0 and (played_dates[idx] - played_dates[idx - 1]).days == 1:
            current += 1
            idx -= 1
    return current, best


def get_summary() -> dict[str, Any]:
    """Return calculated playtime, daily average, favorite days, streaks, and recent sessions."""
    now = time.time()
    with _LOCK:
        data = _load_unlocked()
        active = dict(_ACTIVE_SESSION) if _ACTIVE_SESSION is not None else None

    active_seconds = 0
    if active is not None:
        active_seconds = max(0, int(round(now - float(active["startedAt"]))))
        _apply_interval(
            data,
            float(active["startedAt"]),
            now,
            str(active.get("edition") or "release"),
            str(active.get("version") or "latest"),
        )

    total_secs = int(data.get("totalSeconds", 0))
    sessions_count = int(data.get("sessionsCount", 0))
    daily = dict(data.get("dailySeconds", {}))
    active_days = sum(1 for v in daily.values() if int(v) > 0)
    if sessions_count > 0 and active_days == 0:
        active_days = 1

    first_iso = str(data.get("firstPlayedAt") or "")
    days_since_start = 0
    if first_iso:
        try:
            first_date = _dt.datetime.fromisoformat(first_iso).date()
            days_since_start = max(1, (_dt.date.today() - first_date).days + 1)
        except ValueError:
            days_since_start = max(1, active_days)

    daily_avg_active = (total_secs // active_days) if active_days > 0 else 0
    daily_avg_calendar = (total_secs // days_since_start) if days_since_start > 0 else 0
    avg_session = (total_secs // sessions_count) if sessions_count > 0 else 0
    current_streak, best_streak = _compute_streaks(daily)

    w_secs = data.get("weekdaySeconds", {})
    w_sess = data.get("weekdaySessions", {})
    max_w_sec = max((int(w_secs.get(s, 0)) for s, _ in _WEEKDAYS), default=0)
    max_w_sess = max((int(w_sess.get(s, 0)) for s, _ in _WEEKDAYS), default=0)

    weekday_rows = []
    for short, full in _WEEKDAYS:
        sec = int(w_secs.get(short, 0))
        cnt = int(w_sess.get(short, 0))
        score = sec if max_w_sec > 0 else cnt
        top_score = max_w_sec if max_w_sec > 0 else max_w_sess
        is_top = top_score > 0 and score >= top_score * 0.8
        weekday_rows.append(
            {
                "day": short,
                "fullDay": full,
                "seconds": sec,
                "sessions": cnt,
                "isTop": is_top,
            }
        )

    sorted_days = sorted(
        weekday_rows,
        key=lambda r: (r["seconds"], r["sessions"]),
        reverse=True,
    )
    normal_days = [
        r["fullDay"]
        for r in sorted_days
        if (r["seconds"] > 0 or r["sessions"] > 0) and r["isTop"]
    ][:2]
    if not normal_days and sorted_days and (sorted_days[0]["seconds"] > 0 or sorted_days[0]["sessions"] > 0):
        normal_days = [sorted_days[0]["fullDay"]]

    today = _dt.date.today()
    recent_days = []
    for offset in range(6, -1, -1):
        d = today - _dt.timedelta(days=offset)
        d_key = d.isoformat()
        recent_days.append(
            {
                "date": d_key,
                "label": _WEEKDAYS[d.weekday()][0],
                "seconds": int(daily.get(d_key, 0)),
            }
        )

    return {
        "firstPlayedAt": first_iso,
        "lastPlayedAt": str(data.get("lastPlayedAt") or ""),
        "daysSinceStart": days_since_start,
        "totalSeconds": total_secs,
        "sessionsCount": sessions_count,
        "activeDays": active_days,
        "dailyAverageSeconds": daily_avg_active,
        "calendarDailyAverageSeconds": daily_avg_calendar,
        "averageSessionSeconds": avg_session,
        "longestSessionSeconds": int(data.get("longestSessionSeconds", 0)),
        "lastSessionSeconds": int(data.get("lastSessionSeconds", 0)),
        "currentStreakDays": current_streak,
        "bestStreakDays": best_streak,
        "normalPlayDays": normal_days,
        "weekdayBreakdown": weekday_rows,
        "recentDays": recent_days,
        "editionSeconds": data.get("editionSeconds", {"release": 0, "preview": 0}),
        "recentSessions": list(data.get("recentSessions", [])),
        "currentlyPlaying": active is not None,
        "activeSeconds": active_seconds,
    }


def reset_stats() -> dict[str, Any]:
    """Clear recorded statistics."""
    global _ACTIVE_SESSION
    with _LOCK:
        _ACTIVE_SESSION = None
        _save_unlocked(_default_data())
    return get_summary()
