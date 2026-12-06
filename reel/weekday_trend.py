"""月曜の平日版（火〜金）の「今週の流れ」と「ほかにおすすめの日」を、予報の数字から決まった言い回しで作る。

build_reel_data.py --mode weekday が地点ごとに P["trend"] と P["also"] を入れ、画面（reel.html）・読み上げ
（narration_scenes.lines_weekday）・キャプション（publish_reels.caption）はそれを読むだけにする（計算し直さない）。

今週の流れ（日ごとの値は日中の枠から）
  大きさ  その日の最大の波のサイズ（アプリの waveSizeLabel と同じ換算 surf_m）の推移。
          最大と最小の差が FLAT_M 未満か、全日が同じサイズ区分なら「大きな変化はなし」。最大から NEAR_TOP 以内の日が
          2日以上あれば「〇曜・〇曜が大きく」。それ以外はピークの日と最小の日の位置で言い回しを選ぶ
  風      日中の平均風速。ある日から最後の日まで WIND_STEP 以上強いままで WIND_STRONG 以上なら「〇曜から風が強まる」、
          逆は「弱まる」。続かないときは、WIND_WINDY 以上の日を「〇曜は風が強め」
  うねり  見せる枠（朝優先）のうねりの向きが火曜と金曜で違えば「向きが変わる」、周期が PERIOD_STEP 秒以上伸びれば「周期が長くなる」
  SCORE   その日の最大 SCORE が 55 以上の日
  2文目は 風 → うねりの向き → 周期 → SCORE の順で最初に当てはまるもの1つ
ほかにおすすめの日
  ベストの日以外で、見せる枠の SCORE が GOOD（55）以上、または NEAR_MIN（45）以上かつベストとの差が NEAR（10）点以内の日
"""
from __future__ import annotations

import statistics

GOOD = 55
NEAR = 10
NEAR_MIN = 45
FLAT_M = 0.25        # 大きさの最大と最小の差がこれ未満なら「変化なし」（m）
NEAR_TOP = 0.15      # 最大からこれ以内の日は「同じくらい大きい日」（m）
WIND_STEP = 2.5      # 風が強まった・弱まったとみなす差（m/s）
WIND_STRONG = 5.0    # 強まった後の風速がこれ以上のときだけ「強まる」と言う（m/s）
WIND_WINDY = 8.0     # 1日だけ風が強い日を「〇曜は風が強め」と言う下限（m/s。threads_daily の「強め」と同じ）
PERIOD_STEP = 3      # 周期が長くなったとみなす差（秒）


# 表示はアプリ・リールの画面と同じ区分名（reel.html の sizeLabel）、読み上げは narration_scenes.size_words と同じ言い回し
_LABELS = ("スネ・ヒザ", "モモ・コシ", "ハラ・ムネ", "カタ・アタマ", "オーバーヘッド")
_SPOKEN = ("すねからひざくらい", "ももから腰くらい", "腹から胸くらい", "肩から頭くらい", "頭オーバー")


def _size_index(m_surf: float) -> int:
    cm = int(m_surf * 10 + 0.5) * 10  # 表示する小数1桁の値で区分（narration_scenes.size_words と同じ）
    return 0 if cm < 50 else 1 if cm < 90 else 2 if cm < 130 else 3 if cm < 170 else 4


def _size_short(m_surf: float) -> str:
    return _LABELS[_size_index(m_surf)]


def _size_spoken(m_surf: float) -> str:
    return _SPOKEN[_size_index(m_surf)]


def day_stats(P: dict, keys: list[str], surf_m) -> dict:
    """日ごとの {size（m）, label, score, wind（m/s）, swell, per}。surf_m は narration_scenes.surf_m を渡す。"""
    out = {}
    for k in keys:
        slots = P["days"][k]
        pick = (P.get("picks") or {}).get(k) or max(slots, key=lambda x: x["score"])
        size = max(surf_m(x["h"], x.get("per")) for x in slots)
        out[k] = {
            "size": round(size, 1), "label": _size_short(size),
            "score": max(x["score"] for x in slots),
            "wind": round(statistics.mean(x.get("wms") or 0 for x in slots), 1),
            "swell": pick.get("swell") or "", "per": round(pick.get("per") or 0),
        }
    return out


def size_sentence(st: dict, keys: list[str], dayj: dict, spoken: bool = False) -> str:
    """大きさの推移の1文。表示（spoken=False）は「火曜（もも〜腰）から上がって、金曜がいちばん大きい（腹〜胸）」の形、
    読み上げは括弧を使わない形。"""
    d = lambda k: dayj[k] + "曜"  # noqa: E731
    W = (lambda k: _size_spoken(st[k]["size"])) if spoken else (lambda k: f"（{_size_short(st[k]['size'])}）")  # noqa: E731
    s = [st[k]["size"] for k in keys]
    first, last = keys[0], keys[-1]
    # 差が小さいか、どの日も同じサイズ区分なら「変化なし」（「前後は小さめ」と言っても区分が同じだと伝わらない）
    if max(s) - min(s) < FLAT_M or len({_size_short(x) for x in s}) == 1:
        m = statistics.mean(s)
        if spoken:  # 「火〜金」は読み上げで崩れるので「火曜から金曜まで」
            return f"{d(first)}から{d(last)}まで、ずっと{_size_spoken(m)}で、大きな変化はなし"
        return f"{dayj[first]}〜{dayj[last]}はずっと{_size_short(m)}で、大きな変化はなし"
    p = keys[s.index(max(s))]
    q = keys[s.index(min(s))]
    # 最大との差が NEAR_TOP 以内の日が2日以上あれば、ピークを1日に決めつけない
    big = [k for k in keys if st[k]["size"] >= max(s) - NEAR_TOP]
    if len(big) >= 2 and q not in big:
        days = ("と" if spoken else "・").join(d(k) for k in big)
        if spoken:
            return f"{days}が大きく{W(p)}、{d(q)}はいったん小さくなる" if keys.index(big[0]) < keys.index(q) < keys.index(big[-1]) \
                else f"{days}が大きく{W(p)}、{d(q)}がいちばん小さい"
        return f"{days}が大きく{W(p)}、{d(q)}がいちばん小さい{W(q)}"
    if spoken:
        if p == last and q == first:
            return f"{d(first)}から上がって、{d(last)}は{W(last)}"
        if p == first and q == last:
            return f"{d(first)}がいちばん大きく{W(first)}、{d(last)}にかけて下がる"
        if p == last:
            return f"{d(q)}にいったん下がり、{d(last)}がいちばん大きく{W(last)}"
        if p == first:
            return f"{d(first)}がいちばん大きく{W(first)}、{d(q)}がいちばん小さい"
        return f"{d(p)}がピークで{W(p)}、前後は小さめ"
    if p == last and q == first:
        return f"{d(first)}{W(first)}から上がって、{d(last)}がいちばん大きい{W(last)}"
    if p == first and q == last:
        return f"{d(first)}がいちばん大きく{W(first)}、{d(last)}にかけて下がる{W(last)}"
    if p == last:
        return f"{d(q)}にいったん下がり{W(q)}、{d(last)}がいちばん大きい{W(last)}"
    if p == first:
        return f"{d(first)}がいちばん大きく{W(first)}、{d(q)}がいちばん小さい{W(q)}"
    return f"{d(p)}がピーク{W(p)}、前後は小さめ"


def second_sentence(st: dict, keys: list[str], dayj: dict) -> str | None:
    """風 → うねりの向き → 周期 の順で、最初に当てはまる変化を1つ。無ければ None。"""
    w = [st[k]["wind"] for k in keys]
    # 強まる・弱まるは、その日から最後の日まで続くときだけ言う（1日だけ強い日は「〇曜は風が強め」）
    for i in range(1, len(keys)):
        if min(w[i:]) - w[0] >= WIND_STEP and w[i] >= WIND_STRONG:
            return f"{dayj[keys[i]]}曜から風が強まる（{w[i]:.0f}m/s前後）"
    if w[0] >= WIND_STRONG:
        for i in range(1, len(keys)):
            if w[0] - max(w[i:]) >= WIND_STEP:
                return f"{dayj[keys[i]]}曜から風が弱まる"
    top = max(range(len(keys)), key=lambda i: w[i])
    if w[top] >= WIND_WINDY and w[top] - min(w) >= WIND_STEP:
        return f"{dayj[keys[top]]}曜は風が強め（{w[top]:.0f}m/s前後）"
    a, b = st[keys[0]]["swell"], st[keys[-1]]["swell"]
    if a and b and a != b:
        return f"うねりの向きは{a}から{b}に変わる"
    pa, pb = st[keys[0]]["per"], st[keys[-1]]["per"]
    if pb - pa >= PERIOD_STEP:
        return f"うねりの周期が長くなる（{pa}秒→{pb}秒）"
    return None


def score_sentence(st: dict, keys: list[str], dayj: dict) -> str:
    good = [k for k in keys if st[k]["score"] >= GOOD]
    if good:
        return f"SCORE 55以上は{'・'.join(dayj[k] for k in good)}"
    top = max(keys, key=lambda k: st[k]["score"])
    return f"SCORE 55以上の日はなし（最高は{dayj[top]}曜の{st[top]['score']}）"


def also_days(picks: dict, keys: list[str], best_key: str) -> list[str]:
    """ベスト以外で「この日もいい」日。"""
    b = picks[best_key]["score"]
    return [k for k in keys if k != best_key
            and (picks[k]["score"] >= GOOD or (picks[k]["score"] >= NEAR_MIN and b - picks[k]["score"] <= NEAR))]


def when_words(k: str, s: dict, dayj: dict, spoken: bool = False) -> str:
    """「水曜の朝」「木曜の午後1時ごろ」（読み上げ）／「水曜 朝7時〜」（表示）。"""
    h = int(s["t"][:2])
    if spoken:
        if s.get("morning"):
            return f"{dayj[k]}曜の朝"
        return f"{dayj[k]}曜の" + ("正午ごろ" if h == 12 else f"午後{h - 12}時ごろ" if h > 12 else f"午前{h}時ごろ")
    return f"{dayj[k]}曜 {'朝' if s.get('morning') else ''}{h}時〜"


def build_trend(P: dict, keys: list[str], dayj: dict, best_key: str, surf_m) -> tuple[dict, list[str]]:
    """(trend, also)。trend = {days, size, size_say, second, score, lines, say, caption}"""
    st = day_stats(P, keys, surf_m)
    size = size_sentence(st, keys, dayj)
    size_say = size_sentence(st, keys, dayj, spoken=True)
    second = second_sentence(st, keys, dayj)
    score = score_sentence(st, keys, dayj)
    also = also_days(P["picks"], keys, best_key)
    trend = {
        "days": st, "size": size, "second": second, "score": score,
        # 画面の要約（2行まで）
        "lines": [size, second or score],
        # 読み上げ（1〜2文）。SCORE の文は読まない（一覧で見せている）
        "say": f"今週の流れは、{size_say}。" + (f"{second.split('（')[0]}。" if second else ""),
        "caption": "今週の流れ: " + "。".join(x for x in (size, second, score) if x) + "。",
    }
    return trend, also
