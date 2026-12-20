"""うねり速報のリールの台本・キャプション・Slack のカード（判定の結果 swell_alert/swell_judge.py の alert から決まった形で作る。LLM は使わない）。

決まりごと
  - 断定しない（「〜の予報」「予報は変わることがあります」「最新の予報はアプリで」）。煽らない（「史上最大」「絶対」などは使わない）
  - サイズがオーバーヘッド（約1.7m）以上の地点があれば「上級者向け・無理をしない」を画面・読み上げ・キャプションに入れる
  - 締めは保存・フォロー（リンク案内・DM 誘導はしない）
  - 点数の azure 強調は 55 点以上だけ（デザイン規定）
  - キャプションの1行目は「⚡ うねり速報｜」で始め、速報の id ごとに違う（投稿済みの判定に使う）
publish 側（素の python3）からも読むので標準ライブラリだけで書く。
"""
from __future__ import annotations

import html
import re
from datetime import date

DAYJ = "月火水木金土日"
HL_MIN = 55
HEAD = "⚡ うねり速報｜"
AREA_TAGS = {"千葉北": "千葉サーフィン", "千葉南": "千葉サーフィン", "湘南": "湘南サーフィン", "伊豆・伊東": "伊豆サーフィン",
             "静岡・浜松": "静岡サーフィン", "伊良湖": "伊良湖サーフィン", "伊勢・志摩": "伊勢サーフィン", "和歌山": "和歌山サーフィン",
             "四国": "四国サーフィン", "宮崎": "宮崎サーフィン", "茨城": "茨城サーフィン", "東北": "東北サーフィン",
             "日本海北部": "新潟サーフィン", "日本海西部": "日本海サーフィン", "福岡周辺": "福岡サーフィン",
             "北海道": "北海道サーフィン", "アイランド": "サーフトリップ", "東シナ海": "鹿児島サーフィン"}
# 読み上げの読み（画面・キャプションは漢字のまま）。narration.READINGS に無いもの
READINGS = {"四国": "しこく", "伊良湖": "いらご", "上級者": "じょうきゅうしゃ", "無理をせず": "むりをせず", "頭オーバー": "あたまオーバー",
            "白浜海水浴場": "しらはまかいすいよくじょう", "磯ノ浦": "いそのうら", "中田島": "なかたじま", "舞阪": "まいさか",
            "大洗": "おおあらい", "片貝": "かたかい", "作田": "さくた", "曽山寺": "そざんじ", "木崎浜": "きざきはま"}
SIZE_SAY = {"スネ・ヒザ": "すねからひざ", "モモ・コシ": "ももから腰", "ハラ・ムネ": "腹から胸", "カタ・アタマ": "肩から頭",
            "オーバーヘッド": "頭オーバー"}
_NUM = ["ゼロ", "いち", "に", "さん", "よん", "ご", "ろく", "なな", "はち", "きゅう", "じゅう", "じゅういち", "じゅうに"]


def day_label(d: date) -> str:
    """12/24（木）"""
    return f"{d.month}/{d.day}（{DAYJ[d.weekday()]}）"


def day_say(d: date) -> str:
    return f"{d.month}月{d.day}日、{DAYJ[d.weekday()]}曜日"


def _dir_words(label: str | None) -> str:
    return f"{label}からの" if label else ""


def _hhmm(t: str | None) -> str:
    return str(int(t[:2])) + "時" if t else ""


def _points_line(al: dict, n: int = 3) -> list[dict]:
    """画面・キャプションに出す地点（同じ名前は1回。主役が先頭）。"""
    out, seen = [], set()
    for p in ([al["top"]] if al.get("top") else []) + al.get("points", []):
        if p and p["name"] not in seen:
            seen.add(p["name"])
            out.append(p)
    return out[:n]


def headline(al: dict) -> tuple[str, str]:
    """(画面の見出し HTML, キャプション1行目の中身)。"""
    d = date.fromisoformat(al["day"])
    top = al.get("top") or {}
    area = al["area"]
    if al.get("is_update"):
        return (f"{day_label(d)}の<b>{html.escape(area)}</b><br>予報が変わりました",
                f"{day_label(d)}{area}の予報が変わりました（更新）")
    if al["kind"] == "good":
        return (f"{day_label(d)}<br><b>{html.escape(area)}</b>が<br>いい波の予報",
                f"{day_label(d)}{area}がいい波の予報")
    sw = top.get("swell_dir") or ""
    return (f"{day_label(d)}<br><b>{html.escape(area)}</b>に<br>{html.escape(sw)}うねりの予報",
            f"{day_label(d)}{area}に{sw}うねり・{top.get('size', '')}の予報")


_MONTH = {4: "しがつ", 7: "しちがつ", 9: "くがつ"}
_DAY = {1: "ついたち", 2: "ふつか", 3: "みっか", 4: "よっか", 5: "いつか", 6: "むいか", 7: "なのか", 8: "ようか", 9: "ここのか",
        10: "とおか", 14: "じゅうよっか", 20: "はつか", 24: "にじゅうよっか"}


def date_reading(d: date) -> str:
    """12月24日 → 12がつにじゅうよっか（数字はそのまま読める。訓読みの日だけかなにする）"""
    return _MONTH.get(d.month, f"{d.month}がつ") + _DAY.get(d.day, f"{d.day}にち")


def readings_for(al: dict) -> dict[str, str]:
    r = dict(READINGS)
    d = date.fromisoformat(al["day"])
    r[f"{d.month}月{d.day}日"] = date_reading(d)
    for p in _points_line(al, 6):
        if p.get("per"):
            n = round(p["per"])
            if n < len(_NUM):
                r[f"周期{n}秒"] = f"しゅうき{_NUM[n]}びょう"
    return r


def build_episode(al: dict, hourly: list[dict]) -> dict:
    """swell_alert/template.html に入れる ep。scenes[].say が読み上げ、readings が読み。"""
    d = date.fromisoformat(al["day"])
    top = al.get("top") or {}
    pts = _points_line(al)
    h_html, _ = headline(al)
    area = al["area"]
    per = round(top.get("per") or 0)
    sw = top.get("swell_dir")
    if al.get("is_update"):
        prev = al.get("prev_max_surf") or 0
        open_say = f"うねり速報の更新です。{day_say(d)}の{area}、予報が変わりました。"
        detail_say = f"いちばん大きいところで、{SIZE_SAY.get(top.get('size'), top.get('size', ''))}くらいの予報になっています。"
    elif al["kind"] == "good":
        open_say = f"うねり速報。{day_say(d)}、{area}でいい波の予報が出ています。"
        detail_say = (f"{top.get('name')}は{_hhmm(top.get('best_time'))}ごろ、{SIZE_SAY.get(top.get('size'), '')}くらい。"
                      f"予報スコアは{top.get('best')}点です。")
    else:
        open_say = f"うねり速報。{day_say(d)}、{area}に{_dir_words(sw)}大きめのうねりが届く予報です。"
        ratio = top.get("ratio") or 0
        detail_say = (f"{top.get('name')}は{SIZE_SAY.get(top.get('size'), '')}くらい。周期{per}秒と長めで、"
                      f"この30日のふだんの{ratio:.1f}倍ほどの高さです。")
    others = al.get("others") or []
    list_say = (f"ほかのポイントも、{'、'.join(p['name'] for p in pts[1:3])}などで同じくらいの予報です。" if len(pts) > 1
                else "エリアのほかのポイントも、最新の予報で確かめてください。")
    if others:
        list_say += f"{'、'.join(others[:2])}でも大きくなる予報です。"
    care_say = ("上級者向けのサイズです。無理をせず、現地で海の様子を見て判断してください。" if al.get("caution") else "")
    care_say += "予報は変わることがあります。最新の予報はアプリで確かめてください。"
    hourly_view = [{"t": x["t"], "surf": x["surf"], "score": x["score"], "hl": (x["score"] or 0) >= HL_MIN} for x in hourly]
    scenes = [
        {"kind": "open", "say": open_say, "h": h_html},
        {"kind": "detail", "say": detail_say, "h": f"<b>{html.escape(top.get('name', ''))}</b>の{d.month}/{d.day}"},
        {"kind": "list", "say": list_say, "h": f"{html.escape(area)}の<b>ほかのポイント</b>"},
        {"kind": "care", "say": care_say, "h": ("<b>上級者向け</b>のサイズ<br>無理をしない" if al.get("caution") else "予報は<b>変わること</b>があります")},
        {"kind": "next", "say": "保存して、当日の予報をチェックしてね。", "h": "保存して、<br><b>当日の予報</b>をチェック",
         "follow": "フォローして波情報をチェック", "followSub": "Wave Hack 公式"},
    ]
    return {
        "badge": "速報" if not al.get("is_update") else "更新",
        "series": "うねり速報",
        "title": f"{area}エリア",
        "source": f"{d.month}/{d.day} の予報（{al['run_date'][5:].replace('-', '/')} 時点）",
        "alert": {
            "area": area, "day": day_label(d), "kind": al["kind"], "caution": bool(al.get("caution")),
            "is_update": bool(al.get("is_update")),
            "top": {"name": top.get("name"), "size": top.get("size"), "size_text": top.get("size_text"), "per": per,
                    "swell": sw, "wind": top.get("wind"), "best": top.get("best"), "best_hl": (top.get("best") or 0) >= HL_MIN,
                    "best_time": top.get("best_time"), "h": top.get("h"), "base": top.get("base"), "ratio": top.get("ratio")},
            "points": [{"name": p["name"], "size": p["size"], "size_text": p["size_text"], "best": p["best"],
                        "hl": (p["best"] or 0) >= HL_MIN, "time": p.get("best_time")} for p in pts],
            "others": others,
            "hourly": hourly_view,
        },
        "readings": readings_for(al),
        "scenes": scenes,
    }


def _tag(s: str) -> str | None:
    t = re.sub(r"[\s・･/／()（）#＃、。,.!?！？「」『』-]", "", s or "")
    return f"#{t}" if t else None


def head_line(al: dict) -> str:
    return HEAD + headline(al)[1]


def build_caption(al: dict) -> str:
    top = al.get("top") or {}
    pts = _points_line(al, 4)
    lines = [head_line(al), ""]
    if al.get("is_update"):
        lines.append(f"前回の速報（{al.get('update_of', '')}）から予報が変わりました: {al.get('reason', '')}")
    for p in pts:
        sc = f"　SCORE {p['best']}" if p.get("best") is not None else ""
        lines.append(f"📍{p['name']}　{p['size']}（{p['size_text']}）　{_hhmm(p.get('best_time'))}ごろ{sc}")
    if top.get("per"):
        sw = f"{top['swell_dir']}から " if top.get("swell_dir") else ""
        base = f"／ふだん（直近30日）の約{top['ratio']:.1f}倍" if top.get("ratio") and al["kind"] == "big" else ""
        lines.append(f"うねり: {sw}周期{round(top['per'])}秒{base}")
    if al.get("others"):
        lines.append(f"ほかにも {'・'.join(al['others'])} で大きくなる予報")
    lines.append("")
    if al.get("caution"):
        lines.append("⚠️ 上級者向けのサイズです。無理をせず、現地で海の様子を見て判断してください。")
    lines += [
        "予報は変わることがあります。最新の予報は Wave Hack のアプリで確かめてください。",
        "※ NOAA GFS / 気象庁データをもとにした自動生成の予報です（2〜4日先の予報）。",
        "",
    ]
    tags = ["#うねり速報", "#波情報", "#波予報", _tag(al["area"]), f"#{AREA_TAGS.get(al['area'], 'サーフィン')}",
            "#サーフィン", "#surfjapan", "#wavehack"]
    seen, uniq = set(), []
    for t in tags:
        if t and t not in seen:
            seen.add(t)
            uniq.append(t)
    lines.append(" ".join(uniq))
    return "\n".join(lines)


# ---------------------------------------------------------------- Slack（#wave-hack-report のカード）
def basis_lines(al: dict) -> list[str]:
    """判定の根拠（どの地点・何日・波高・周期・スコア）。"""
    out = [f"対象日 {al['day']}（{al['lead']}日後・{al['run_date']} の予報）／{al['area']}／"
           f"{'大きいうねり' if al['kind'] == 'big' else 'いい条件' if al['kind'] == 'good' else '小さくなった'}"]
    for p in al.get("points", [])[:5]:
        ratio = f" ふだん{p['base']:.2f}mの{p['ratio']:.1f}倍" if p.get("ratio") and p.get("base") is not None else ""
        out.append(f"・{p['name']}: 波高{p['h']:.2f}m（日中の中央値）{ratio}／周期{p['per']:.1f}秒／"
                   f"{p['size']} {p['size_text']}／最高{p['best']}点 {p.get('best_time') or ''}")
    if al.get("others"):
        out.append(f"ほかにも: {'・'.join(al['others'])}")
    if al.get("is_update"):
        out.append(f"更新の理由: {al.get('reason')}（前回 {al.get('update_of')}）")
    return out


def card_blocks(al: dict, *, dry_run: bool) -> tuple[str, list[dict]]:
    title = headline(al)[1]
    head = (f":test_tube: うねり速報の候補あり（試運転・投稿はしない）: {title}" if dry_run
            else f":zap: うねり速報: {title}。スレッドの動画とキャプションを見て［投稿する］か［見送る］を選んでください")
    basis = "\n".join(basis_lines(al))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": head}},
              {"type": "section", "text": {"type": "mrkdwn", "text": f"*判定の根拠*\n{basis}"}}]
    if dry_run:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "SWELL_ALERT_ENABLED=dry_run の試運転です。動画は作っていません"}]})
    return f"{head}\n{basis}", blocks


def decision_blocks(al: dict, caption: str, deadline: str) -> tuple[str, list[dict]]:
    """スレッドの「投稿する・見送る」メッセージ（波レポートのリールの readyMessage と同じ並び）。value = 速報の id。"""
    head = f":clapper: うねり速報のリールができました（{al['id']}）。上の動画を確認して、投稿するか決めてください（{deadline} まで）。"
    shown = re.sub(r"#(?=\S)", "#​", caption)  # Slack で #タグ がチャンネルのリンクにならないように（表示だけ）
    confirm = {"title": {"type": "plain_text", "text": "Instagram に投稿"},
               "text": {"type": "plain_text", "text": "このリールを Wave Hack 公式 Instagram（と Facebook ページ）に公開します。"},
               "confirm": {"type": "plain_text", "text": "投稿する"}, "deny": {"type": "plain_text", "text": "やめる"}}
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": head}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*キャプション*"}},
        {"type": "rich_text", "elements": [{"type": "rich_text_preformatted", "elements": [{"type": "text", "text": caption[:2800]}]}]},
        {"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "投稿する"}, "action_id": "swell_publish",
             "value": al["id"], "style": "primary", "confirm": confirm},
            {"type": "button", "text": {"type": "plain_text", "text": "見送る"}, "action_id": "swell_skip", "value": al["id"]},
        ]},
    ]
    return f"{head}\n\n{shown}", blocks
