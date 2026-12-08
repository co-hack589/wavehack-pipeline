"""週次リールの「週末版（木曜）」と「平日版（月曜）」の違いをまとめる。

  weekend: 木曜 18:00 から投稿。対象は土日。遅れても土曜 9:00 以降は出さない（従来どおり）
  weekday: 月曜 17:30 から投稿。対象は火〜金（月曜は夕方の時点でほぼ終わっているので入れない）。
           遅れても火曜 9:00 以降は出さない（火曜の朝に入る人に間に合わないため）

reel_data.json の "mode" で分ける。"mode" が無い古い reel_data は weekend として扱う。
publish_reels.py は素の python3 で動くので、ここは標準ライブラリだけで書く。
"""
from __future__ import annotations

import datetime as _dt

JST = _dt.timezone(_dt.timedelta(hours=9))

WEEKEND, WEEKDAY = "weekend", "weekday"
MODES = (WEEKEND, WEEKDAY)
KEYS = {WEEKEND: ("sat", "sun"), WEEKDAY: ("tue", "wed", "thu", "fri")}
DAYJ = {"mon": "月", "tue": "火", "wed": "水", "thu": "木", "fri": "金", "sat": "土", "sun": "日"}
DAYEN = {"mon": "MON", "tue": "TUE", "wed": "WED", "thu": "THU", "fri": "FRI", "sat": "SAT", "sun": "SUN"}
# 投稿開始（JST）。ここから15分おき。木曜版は 18:00、月曜版は 17:30（2026-12-14 の回から）
POST_AT = {WEEKEND: _dt.time(18, 0), WEEKDAY: _dt.time(17, 30)}
DEADLINE = _dt.time(9, 0)   # 対象の最初の日のこの時刻を過ぎたら出さない

# 平日版で各日に見せる時間帯: 朝（10時より前）のいちばん良い枠が、その日のいちばん良い枠から
# MORNING_MARGIN 点以内なら朝を見せる（出勤前に入る平日サーファー向け）。それより差があれば日中のベスト
MORNING_END = 10
MORNING_MARGIN = 5


def mode_of(data: dict) -> str:
    return data.get("mode") or WEEKEND


def keys(data: dict) -> tuple[str, ...]:
    return tuple(data.get("keys") or KEYS[mode_of(data)])


def anchor(data: dict) -> str:
    """その回を表す日付（YYYY-MM-DD）。週末版は土曜、平日版は火曜。投稿済み判定・カバーの名前・待ち時間の基準。"""
    return data["saturday"] if mode_of(data) == WEEKEND else data["first_day"]


def first_day(mode: str, today: _dt.date) -> _dt.date:
    """今日（JST）から見た対象の最初の日。週末版は次の土曜（土曜当日はその日）、平日版は次の火曜（火曜当日はその日）。"""
    target = 5 if mode == WEEKEND else 1
    return today + _dt.timedelta(days=(target - today.weekday()) % 7)


def post_window(mode: str, first: _dt.date) -> tuple[_dt.datetime, _dt.datetime]:
    """(投稿開始, 期限)。週末版は木曜18:00〜土曜9:00、平日版は月曜17:30〜火曜9:00。"""
    before = 2 if mode == WEEKEND else 1
    start = _dt.datetime.combine(first - _dt.timedelta(days=before), POST_AT[mode], JST)
    return start, _dt.datetime.combine(first, DEADLINE, JST)


def window_of(data: dict) -> tuple[_dt.datetime, _dt.datetime]:
    return post_window(mode_of(data), _dt.date.fromisoformat(anchor(data)))


def day_pick(slots: list[dict]) -> dict:
    """平日版でその日に見せる枠（朝を優先）。slot に "morning"（朝の枠か）を付けて返す。"""
    best = max(slots, key=lambda x: x["score"])
    morning = [x for x in slots if int(x["t"][:2]) < MORNING_END]
    pick = best
    if morning:
        mb = max(morning, key=lambda x: x["score"])
        if mb["score"] >= best["score"] - MORNING_MARGIN:
            pick = mb
    return {**pick, "morning": int(pick["t"][:2]) < MORNING_END}


def best_of(data: dict, P: dict) -> tuple[str, dict]:
    """(ベストの日, その枠)。週末版は土日の全枠の最高（従来どおり）。平日版は各日の見せる枠（朝優先）の最高。
    同点は早い日・早い時刻。"""
    if mode_of(data) == WEEKEND:
        return max(((k, x) for k in keys(data) for x in P["days"][k]), key=lambda kx: kx[1]["score"])
    picks = P.get("picks") or {k: day_pick(P["days"][k]) for k in keys(data)}
    return max(((k, picks[k]) for k in keys(data)), key=lambda kx: kx[1]["score"])
