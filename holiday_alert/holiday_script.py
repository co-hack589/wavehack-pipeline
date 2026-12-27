"""連休の波予想のリールの台本・キャプション・Slack のカード（holiday_judge.judge の alert から決まった形で作る。LLM は使わない）。

決まりごと（うねり速報 swell_alert/swell_script.py と同じ）
  - 断定しない（「〜の予報」「予報は変わることがあります」「最新の予報はアプリで」）。煽らない
  - オーバーヘッド（約1.7m）以上の地点があれば「上級者向け・無理をしない」を入れる
  - 締めは保存・フォロー（リンク案内・DM 誘導はしない）
  - 点数の azure 強調は 55 点以上だけ（デザイン規定）
  - キャプションの1行目は「🌊 <lead>｜」で始め、版ごとに違う（Instagram の投稿済みの判定に使う）
  - 年末年始・連休は海が混むので、譲り合い・駐車とゴミのマナーを一言入れる
publish 側（素の python3）からも読むので標準ライブラリだけで書く。
"""
from __future__ import annotations

import html
import re
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "swell_alert"))
import swell_script as SC  # noqa: E402

DAYJ = SC.DAYJ
HL_MIN = SC.HL_MIN
OVERHEAD_M = 1.7
day_label, day_say, _hhmm = SC.day_label, SC.day_say, SC._hhmm
SIZE_SAY = SC.SIZE_SAY
READINGS = {**SC.READINGS, "乗り納め": "のりおさめ", "乗り初め": "のりぞめ", "初日の出": "はつひので", "日の出": "ひので",
            "三が日": "さんがにち", "譲り合って": "ゆずりあって", "千葉北": "ちばきた", "千葉南": "ちばみなみ",
            "日本海西部": "にほんかいせいぶ", "日本海北部": "にほんかいほくぶ", "伊勢・志摩": "伊勢志摩", "伊豆・伊東": "伊豆伊東",
            "静岡・浜松": "静岡浜松", "福岡周辺": "ふくおかしゅうへん", "小豆浜": "あずきはま", "蚊口": "かぐち",
            "平井浜": "ひらいはま", "堀川浜": "ほりかわはま", "波崎": "はさき", "千倉": "ちくら", "千歳": "ちとせ",
            "徳光": "とくみつ", "西目": "にしめ", "浪板": "なみいた", "大貫": "おおぬき", "金ヶ浜": "かねがはま",
            "伊勢ヶ浜": "いせがはま", "坂下": "さかした", "片浜": "かたはま", "静波": "しずなみ", "豊浜": "とよはま",
            "潮見坂": "しおみざか", "宇佐美": "うさみ"}
SUN_ICON = {2: "☀️", 1: "⛅", 0: "☁️", -1: ""}


def _short(d: str) -> str:
    x = date.fromisoformat(d)
    return f"{x.month}/{x.day}"


def head_text(al: dict) -> str:
    """キャプション1行目の中身・カードの題。"""
    days = [date.fromisoformat(x) for x in al["days"]]
    span = day_label(days[0]) if len(days) == 1 else f"{day_label(days[0])}〜{day_label(days[-1])}"
    return f"{span}{al['title']}"


def head_line(al: dict) -> str:
    return f"🌊 {al['lead']}｜{head_text(al)}"


def caution(al: dict) -> bool:
    return any((p.get("surf") or 0) >= OVERHEAD_M for p in show_rows(al))


def show_rows(al: dict, n: int = 6) -> list[dict]:
    """画面に出すエリアのおすすめ（multi は全体のいちばん良い日の並び）。"""
    if al["style"] == "multi":
        return [{**r["cells"][r["best_day"]], "best_day": r["best_day"]} for r in (al.get("table") or [])[:n]]
    k = al["days"][0]
    return (al.get("picks") or {}).get(k, [])[:n]


def readings_for(al: dict) -> dict[str, str]:
    r = dict(READINGS)
    for x in al["days"]:
        d = date.fromisoformat(x)
        r[f"{d.month}月{d.day}日"] = SC.date_reading(d)
    return r


def _size_say(p: dict) -> str:
    return SIZE_SAY.get(p.get("size"), p.get("size", ""))


def _row_view(p: dict, al: dict) -> dict:
    v = {"area": p["area"], "name": p["name"], "size": p["size"], "size_text": p["size_text"], "best": p["best"],
         "hl": (p["best"] or 0) >= HL_MIN, "time": p.get("best_time"), "over": (p.get("surf") or 0) >= OVERHEAD_M}
    if p.get("best_day"):
        v["day"] = day_label(date.fromisoformat(p["best_day"]))
    if al["style"] == "sunrise":
        w = p["weather"]
        v.update(sunrise=p["sunrise"], weather=w["label"], sun=w["sun"], sun_cls=w["cls"], pop=w.get("pop"))
    return v


def build_episode(al: dict, hourly: list[dict] | None = None) -> dict:
    """holiday_alert/template.html に入れる ep。scenes[].say が読み上げ、readings が読み。"""
    days = [date.fromisoformat(x) for x in al["days"]]
    d0 = days[0]
    top = al.get("top") or {}
    rows = show_rows(al)
    style = al["style"]
    over = caution(al)
    scenes: list[dict] = []
    if style == "sunrise":
        h = f"初日の出サーフィン、<br><b>どこで入る？</b>" if "初日の出" in al["title"] else \
            f"{html.escape(al['title'].split('、')[0])}、<br><b>どこで入る？</b>"
        sub = f"{day_label(d0)}日の出の時間帯の波予想"
        w = top.get("weather") or {}
        open_say = (f"{al['title']}。{day_say(d0)}、日の出の時間帯の波と天気の予報です。"
                    f"{top.get('area', '')}の{top.get('name', '')}は、日の出が{top.get('sunrise', '')}ごろ。"
                    f"{_size_say(top)}くらいで、天気は{w.get('label', '')}の予報です。") if top else f"{al['title']}。"
        scenes.append({"kind": "open", "say": open_say, "h": h, "sub": sub})
        list_say = "海から日が昇るポイントを、エリアごとに選びました。" + "".join(
            f"{r['area']}は{r['name']}、{_size_say(r)}、{r['weather']['label']}。" for r in rows[1:3])
        scenes.append({"kind": "list", "say": list_say, "h": "海から日が昇る<b>ポイント</b>", "cols": "sunrise"})
        cnt = al.get("sun_counts") or {}
        sky_say = "雲が多いところもあります。" if int(cnt.get("0", 0)) else "晴れるところが多い予報です。"
        scenes.append({"kind": "sky", "say": f"天気は気象庁の予報です。{sky_say}初日の出は、雲の具合で見え方が変わります。",
                       "h": "初日の出は<b>見えそう？</b>"})
        care_say = ("日の出の前は暗く、海も冷えます。明るくなってから、無理をせずに入ってください。"
                    "予報は変わることがあります。最新の予報はアプリで確かめてください。")
        care = ["日の出の前は<b>暗く</b>、海も冷えます。明るくなってから、無理をせずに。",
                "予報は変わることがあります。<b style=\"color:var(--azure)\">最新の予報はアプリ</b>で確かめてください。"]
        if over:
            care_say = "上級者向けのサイズのところもあります。" + care_say
            care.insert(0, "<b>上級者向けのサイズ</b>のところもあります。")
        scenes.append({"kind": "care", "say": care_say, "h": "暗いうちは<b>入らない</b>", "boxes": care, "warn": over})
    else:
        word = al["title"].split("、")[0]
        h = f"{html.escape(word)}、<br><b>どこで入る？</b>"
        if style == "multi":
            bd = date.fromisoformat(al["best_day"]) if al.get("best_day") else d0
            sub = f"{day_label(days[0])}〜{day_label(days[-1])}の波予想"
            open_say = (f"{word}、どこで入る？{days[0].month}月{days[0].day}日から{days[-1].month}月{days[-1].day}日の波予想です。"
                        f"いちばん良さそうなのは{day_say(bd)}。")
            if top:
                open_say += f"{top['area']}の{top['name']}が{_size_say(top)}くらいの予報です。"
            scenes.append({"kind": "open", "say": open_say, "h": h, "sub": sub, "bestDay": day_label(bd)})
            ds = al.get("strength") or {}
            day_say_s = "日ごとに、各エリアのいちばんいいところの点を比べました。" + "".join(
                f"{date.fromisoformat(k).day}日は{round(v)}点、" for k, v in ds.items()).rstrip("、") + "です。"
            scenes.append({"kind": "days", "say": day_say_s, "h": "<b>どの日</b>がいい？"})
            list_say = "エリアごとのいちばんいい日です。" + "".join(
                f"{r['area']}は{date.fromisoformat(r['best_day']).day}日、" for r in (al.get("table") or [])[:3]).rstrip("、") + "。"
            scenes.append({"kind": "table", "say": list_say, "h": "エリアごとの<b>いい日</b>"})
        else:
            sub = f"{day_label(d0)}の波予想"
            open_say = f"{word}、どこで入る？{day_say(d0)}の波予想です。"
            if top:
                open_say += (f"いちばん良さそうなのは{top['area']}の{top['name']}。"
                             f"{_hhmm(top.get('best_time'))}ごろ、{_size_say(top)}くらいの予報です。")
            scenes.append({"kind": "open", "say": open_say, "h": h, "sub": sub})
            list_say = "エリアごとのおすすめです。" + "".join(
                f"{r['area']}は{r['name']}、{_size_say(r)}。" for r in rows[1:4])
            scenes.append({"kind": "list", "say": list_say, "h": "エリア別の<b>おすすめ</b>", "cols": "day"})
        b = al.get("beginner")
        if b:
            scenes.append({"kind": "beginner",
                           "say": f"初心者の人は、小さめで入りやすい{b['area']}の{b['name']}も。{_size_say(b)}くらいの予報です。",
                           "h": "初心者は<b>小さめ</b>のここも"})
        care_say = ("お休みの日は海も混み合います。譲り合って、駐車とゴミのマナーを守りましょう。"
                    "予報は変わることがあります。最新の予報はアプリで確かめてください。")
        care = ["お休みの日は海も<b>混み合います</b>。譲り合って、駐車とゴミのマナーを。",
                "予報は変わることがあります。<b style=\"color:var(--azure)\">最新の予報はアプリ</b>で確かめてください。"]
        if over:
            care_say = "上級者向けのサイズのところもあります。無理をせず、現地で海の様子を見て判断してください。" + care_say
            care.insert(0, "<b>上級者向けのサイズ</b>のところもあります。無理をせず、現地で判断を。")
        scenes.append({"kind": "care", "say": care_say, "h": "<b>譲り合って</b>楽しもう", "boxes": care, "warn": over})
    scenes.append({"kind": "next", "say": "保存して、当日の朝の予報もチェックしてね。", "h": "保存して、<br><b>当日の朝</b>もチェック",
                   "follow": "フォローして波情報をチェック", "followSub": "Wave Hack 公式"})
    b = al.get("beginner")
    ep_alert = {
        "style": style, "day": day_label(d0), "caution": over,
        "top": _row_view(top, al) if top else None,
        "rows": [_row_view(p, al) for p in rows],
        "beginner": _row_view(b, al) if b else None,
        "hourly": [{"t": x["t"], "surf": x["surf"], "score": x["score"], "hl": (x["score"] or 0) >= HL_MIN} for x in (hourly or [])],
    }
    if style == "multi":
        ds = al.get("strength") or {}
        ep_alert["days"] = [{"label": day_label(date.fromisoformat(k)), "short": _short(k), "dow": DAYJ[date.fromisoformat(k).weekday()],
                             "score": round(v), "hl": round(v) >= HL_MIN, "best": k == al.get("best_day"),
                             "top": (lambda p: {"area": p["area"], "name": p["name"], "size": p["size"], "best": p["best"],
                                                "hl": (p["best"] or 0) >= HL_MIN} if p else None)((al["picks"].get(k) or [None])[0])}
                            for k, v in ds.items()]
        ep_alert["table"] = [{"area": r["area"], "cells": [
            ({"best": r["cells"][k]["best"], "hl": (r["cells"][k]["best"] or 0) >= HL_MIN, "size": r["cells"][k]["size"],
              "top": k == r["best_day"]} if k in r["cells"] else None) for k in al["days"]]} for r in (al.get("table") or [])[:6]]
        ep_alert["dayHeads"] = [_short(k) + f"（{DAYJ[date.fromisoformat(k).weekday()]}）" for k in al["days"]]
    if style == "sunrise":
        ep_alert["sunCounts"] = al.get("sun_counts") or {}
        ep_alert["sunAreas"] = {str(k): [r["area"] for r in (al.get("picks") or {}).get(al["days"][0], []) if r["weather"]["cls"] == k][:5]
                                for k in (2, 1, 0)}
    run = al["run_date"]
    src = f"{_short(al['days'][0])}" + (f"〜{_short(al['days'][-1])}" if len(al["days"]) > 1 else "")
    source = f"{src} の予報（{run[5:].replace('-', '/')} 時点）" + ("・天気は気象庁" if style == "sunrise" else "")
    return {"badge": src, "series": al["lead"], "title": "全国のおすすめ" if style != "sunrise" else "日の出の時間帯",
            "source": source,
            "alert": ep_alert, "readings": readings_for(al), "scenes": scenes}


def _tag(s: str) -> str | None:
    t = re.sub(r"[\s・･/／()（）#＃、。,.!?！？「」『』-]", "", s or "")
    return f"#{t}" if t else None


def build_caption(al: dict) -> str:
    style = al["style"]
    lines = [head_line(al), ""]
    if style == "sunrise":
        d = date.fromisoformat(al["days"][0])
        lines.append(f"{day_label(d)}日の出の時間帯（日の出の1時間前〜2時間後）の波予想と天気。海から日が昇るポイントです。")
        for r in show_rows(al, 8):
            w = r["weather"]
            pop = f"・降水{w['pop']}%" if w.get("pop") is not None else ""
            lines.append(f"📍{r['area']}｜{r['name']}　日の出 {r['sunrise']}　{r['size']}（{r['size_text']}）"
                         f"　SCORE {r['best']}　{SUN_ICON.get(w['cls'], '')}{w['label']}{pop}（{w['sun']}）")
    elif style == "multi":
        ds = al.get("strength") or {}
        bd = al.get("best_day")
        if bd:
            lines.append(f"3日間でいちばん良さそうなのは {day_label(date.fromisoformat(bd))}")
        lines.append("日ごとの点（各エリアのいちばんいいところ・上位{}エリアの平均）: ".format(5) +
                     " / ".join(f"{_short(k)} {round(v)}点" for k, v in ds.items()))
        lines.append("")
        for r in (al.get("table") or [])[:10]:
            p = r["cells"][r["best_day"]]
            lines.append(f"📍{r['area']}｜{day_label(date.fromisoformat(r['best_day']))} {p['name']}"
                         f"　{p['size']}（{p['size_text']}）　{_hhmm(p.get('best_time'))}ごろ　SCORE {p['best']}")
    else:
        d = date.fromisoformat(al["days"][0])
        lines.append(f"{day_label(d)}日中のエリア別おすすめ（予報）")
        for p in show_rows(al, 10):
            lines.append(f"📍{p['area']}｜{p['name']}　{p['size']}（{p['size_text']}）　{_hhmm(p.get('best_time'))}ごろ　SCORE {p['best']}")
    b = al.get("beginner")
    if b:
        lines.append(f"🔰 初心者向けの小さめ: {b['area']}｜{b['name']}　{b['size']}（{b['size_text']}）　SCORE {b['best']}")
    lines.append("")
    if caution(al):
        lines.append("⚠️ 上級者向けのサイズのところもあります。無理をせず、現地で海の様子を見て判断してください。")
    if style == "sunrise":
        lines.append("日の出の前は暗く、海も冷えます。明るくなってから、無理をせずに入ってください。")
    else:
        lines.append("お休みの日は海も混み合います。譲り合って、駐車とゴミのマナーを守って楽しみましょう。")
    lines += ["予報は変わることがあります。最新の予報は Wave Hack のアプリで確かめてください。",
              "※ NOAA GFS / 気象庁データをもとにした自動生成の予報です。" + ("天気は気象庁の府県天気予報。" if style == "sunrise" else ""),
              "保存して当日の朝の予報もチェック。フォローすると次の連休の波予想も届きます。", ""]
    tags = list(al.get("tags") or []) + ["#波情報", "#波予報", "#サーフィン", "#surfjapan", "#wavehack"]
    for p in show_rows(al, 3):
        tags.append(f"#{SC.AREA_TAGS.get(p['area'], 'サーフィン')}")
    seen, uniq = set(), []
    for t in tags:
        if t and t not in seen:
            seen.add(t)
            uniq.append(t)
    lines.append(" ".join(uniq))
    return "\n".join(lines)


# ---------------------------------------------------------------- Slack（#wave-hack-report のカード）
def basis_lines(al: dict) -> list[str]:
    out = [f"{al['key']}（{al['style']}）／対象 {'・'.join(al['days'])}／{al['run_date']} の予報（{al.get('run_base_utc', '')}）"]
    if al["style"] == "multi":
        out.append("日ごとの点（上位5エリアの平均）: " + " / ".join(f"{k} {v}" for k, v in (al.get("strength") or {}).items())
                   + f"／いちばん良い日 {al.get('best_day')}")
    for k, lst in (al.get("picks") or {}).items():
        out.append(f"*{k}*")
        for p in lst[:8]:
            extra = ""
            if al["style"] == "sunrise":
                w = p["weather"]
                extra = (f"／日の出 {p['sunrise']}（方位{p['sun_az']}°・浜の向き{p['facing']}°）／{w['label']}"
                         f"（code {w['code']}・降水{w.get('pop')}%）")
            out.append(f"・{p['area']} {p['name']}: {p['size']} {p['size_text']}／最高{p['best']}点 {p.get('best_time') or ''}"
                       f"／周期{(p.get('per') or 0):.1f}秒{extra}")
    b = al.get("beginner")
    if b:
        out.append(f"初心者向け: {b['area']} {b['name']} {b['size_text']} {b['best']}点（風 {b.get('wind')}）")
    return out


def card_blocks(al: dict, *, dry_run: bool) -> tuple[str, list[dict]]:
    title = head_text(al)
    head = (f":test_tube: 連休の波予想の試運転（投稿はしない）: {title}" if dry_run
            else f":calendar: 連休の波予想: {title}。スレッドの動画とキャプションを見て［投稿する］か［見送る］を選んでください")
    basis = "\n".join(basis_lines(al))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": head}},
              {"type": "section", "text": {"type": "mrkdwn", "text": f"*選んだ根拠*\n{basis}"[:2900]}}]
    if dry_run:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "HOLIDAY_REEL_ENABLED=dry_run の試運転です。動画は作っていません"}]})
    return f"{head}\n{basis}", blocks


def decision_blocks(al: dict, caption: str, deadline: str) -> tuple[str, list[dict]]:
    """スレッドの「投稿する・見送る」。ボタンはうねり速報と同じ action_id（wavehack-api の lib/swell-alerts.ts が受け、
    repository_dispatch swell-alert-publish を送る。id が -a9N なので holiday-reel.yml が受け持つ）。"""
    text, blocks = SC.decision_blocks(al, caption, deadline)
    head = f":clapper: 連休の波予想のリールができました（{al['id']}）。上の動画を確認して、投稿するか決めてください（{deadline} まで）。"
    blocks[0] = {"type": "section", "text": {"type": "mrkdwn", "text": head}}
    return head + text[text.index("\n\n"):], blocks
