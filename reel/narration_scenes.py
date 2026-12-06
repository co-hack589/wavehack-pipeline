"""リールの4シーンそれぞれに合わせたナレーションを、予報データから定型で組み立てて Aoede の声で音声化する。
シーンごとに別ファイルにすることで、各シーンの頭で再生でき、映像とズレない。
音声化の方式（Cloud TTS / Gemini TTS）と認証は narration.py を参照。"""
from __future__ import annotations

import json, math, os, shutil, sys
sys.path.insert(0, os.path.dirname(__file__))
from narration import backend, cloud_available, speak, speak_cloud, speak_local  # noqa: E402
import reel_mode as RM  # noqa: E402

DAYJ = {k: v + "曜" for k, v in RM.DAYJ.items()}

def jtime(t: str) -> str:
    h = int(t[:2])
    return "正午" if h == 12 else f"午後{h - 12}時" if h > 12 else f"午前{h}時"

# アプリの waveSizeLabel (src/app/_shared/wave-size.ts) と同じ式・閾値。
# 予報のうねり(m)×周期の倍率 = 割れる波の大きさの目安で区分する。
_PF = [(6, 0.8), (8, 1.05), (10, 1.5), (12, 1.65), (14, 1.8)]

def surf_m(m: float, per: float | None = None) -> float:
    if not per or per <= 0:
        return m
    if per <= _PF[0][0]:
        return m * _PF[0][1]
    for (t0, f0), (t1, f1) in zip(_PF, _PF[1:]):
        if per <= t1:
            return m * (f0 + (f1 - f0) * (per - t0) / (t1 - t0))
    return m * _PF[-1][1]

# 読み上げ用の言い回し
def size_words(m: float, per: float | None = None) -> str:
    cm = math.floor(surf_m(m, per) * 10 + 0.5) * 10  # JS の Math.round と同じ丸め。 表示する小数1桁の値で区分（数字と区分を揃える）
    if cm < 50: return "すねからひざくらい"
    if cm < 90: return "ももから腰くらい"
    if cm < 130: return "腹から胸くらい"
    if cm < 170: return "肩から頭くらい"
    return "頭オーバー"

def lines_weekday(P: dict) -> list[str]:
    """月曜の平日版（火〜金）。シーン1=4日の一覧（ベストと、ほかにおすすめの日）、2=今週の流れ、
    3=いちばん良い日の1時間ごと、4=うねりと風。
    潮は尺が伸びるので読まない（潮回りだけシーン3で1回）。"""
    data = {"mode": RM.WEEKDAY, "keys": list(P["days"])}
    key, s = RM.best_of(data, P)
    size = size_words(s["h"], s.get("per"))
    when = f"{DAYJ[key]}の朝、{jtime(s['t'])}ごろ" if s.get("morning") else f"{DAYJ[key]}の{jtime(s['t'])}ごろ"
    tide = (P.get("tides") or {}).get(key, {}).get("name")
    also = ""
    if P.get("also"):
        import weekday_trend as WT
        # 1日なら時間帯まで（「水曜の朝もおすすめです。」）、2日以上は曜日だけ（尺を伸ばしすぎない）
        if len(P["also"]) == 1:
            also = WT.when_words(P["also"][0], P["picks"][P["also"][0]], RM.DAYJ, spoken=True) + "もおすすめです。"
        else:
            also = "、".join(RM.DAYJ[k] + "曜" for k in P["also"]) + "もおすすめです。"
    trend = (P.get("trend") or {}).get("say") or ""
    return [
        f"今週の平日の{P['name']}。いちばん良さそうなのは{when}です。" + also,
        trend,
        # エリアのおすすめ地点数は読まない（キャプションにある。今週の流れを足したぶん尺を40秒前後に抑える）
        f"{DAYJ[key]}は{size}のサイズ。" + (f"潮回りは{tide}です。" if tide else ""),
        f"うねりは{s['swell']}から周期{round(s['per'])}秒、風は{s['wms']:.0f}メートルの{s['wind']}です。",
    ]


def lines(P: dict) -> list[str]:
    if "picks" in P:  # 平日版（build_reel_data.py --mode weekday だけが picks を持つ）
        return lines_weekday(P)
    key, s = max(((k, x) for k in ("sat", "sun") for x in P["days"][k]), key=lambda kx: kx[1]["score"])
    other = "sun" if key == "sat" else "sat"
    o = max(P["days"][other], key=lambda x: x["score"])
    good = sum(1 for m in P["members"] if (m[key] or 0) >= 55)
    area = P["group"].replace("・", "")
    size = size_words(s["h"], s.get("per"))
    both = abs(o["h"] - s["h"]) < 0.3
    return [
        (f"今週末の{area}エリアは、{len(P['members'])}地点中{good}地点がおすすめ。" if good
         else f"今週末の{area}エリアは、全体的に穏やかなコンディション。"),  # 「0地点がおすすめ」と言わない
        f"{P['name']}は{'土日とも' if both else DAYJ[key] + 'が'}{size}のサイズ。ベストは{DAYJ[key]}の{jtime(s['t'])}です。",
        f"うねりは{s['swell']}から、周期{round(s['per'])}秒。風は{s['wms']:.0f}メートルの{s['wind']}です。",
    ]

# 誘導の一言は全地点共通。1回だけ音声化して使い回す
CTA_TEXT = "詳しくはプロフィールのリンクから、ウェーブハックでチェックしてね！"
CTA_FILE = "common_cta.wav"

def generate(points: list[dict], out_dir: str, cta_dir: str, names: list[str] | None = None) -> None:
    """シーン1〜3はポイントごとに音声化、4（誘導）は cta_dir の共通音声を使い回す。"""
    engine = backend()  # 1本のリール内で声の方式が混ざらないよう、誘導も同じ方式の音声を使う
    cta_path, cta_meta = f"{cta_dir}/common_cta_{engine}.wav", f"{cta_dir}/common_cta_{engine}.json"
    if engine == "gemini":  # 既存の Gemini 版はファイル名を変えずに使う
        cta_path, cta_meta = f"{cta_dir}/{CTA_FILE}", f"{cta_dir}/common_cta.json"
    if not (os.path.exists(cta_path) and os.path.exists(cta_meta) and json.load(open(cta_meta))["text"] == CTA_TEXT):
        json.dump({"text": CTA_TEXT, "seconds": round(speak(CTA_TEXT, cta_path), 2)}, open(cta_meta, "w"), ensure_ascii=False)
    cta = json.load(open(cta_meta))
    gemini_ok = True  # 音声化サービスが使えるか（名前は従来どおり。Cloud TTS のときも同じ意味）
    for P in points:
        if names and P["name"] not in names:
            continue
        prev = f"{out_dir}/{P['name']}_scenes.json"
        done = json.load(open(prev)) if os.path.exists(prev) else []
        texts = lines(P)
        meta, voice = [], engine
        try:
            if not gemini_ok:
                raise SystemExit(f"{engine} TTS は今回の実行では使用不可")
            for i, text in enumerate(texts, 1):
                out = f"{out_dir}/{P['name']}_s{i}.wav"
                if os.path.exists(out) and len(done) >= i and done[i - 1]["text"] == text and done[i - 1].get("voice", "gemini") == engine:
                    sec = done[i - 1]["seconds"]  # 同じ原稿の音声は作り直さない（再実行時）
                else:
                    sec = speak(text, out)
                meta.append({"text": text, "seconds": round(sec, 2), "file": out, "voice": engine})
                json.dump(meta, open(prev, "w"), ensure_ascii=False, indent=1)  # 途中経過も保存
            last = {"text": cta["text"], "seconds": cta["seconds"], "file": cta_path, "voice": engine}
        except SystemExit as e:
            gemini_ok = False
            # 1本のリール内で声が混ざらないよう、このポイントは誘導も含め全部代替の声で作り直す。
            # 代替は Cloud TTS（Autonoe）→ macOS Kyoko の順。Cloud TTS 自体が失敗したら Kyoko へ
            if engine != "gcloud" and cloud_available():
                print(P["name"], f"{engine} TTS 失敗 → Cloud TTS (Autonoe) で代替:", str(e)[:120], flush=True)
                try:
                    voice, meta = "gcloud", []
                    for i, text in enumerate(texts, 1):
                        out = f"{out_dir}/{P['name']}_s{i}.wav"
                        if os.path.exists(out) and len(done) >= i and done[i - 1]["text"] == text and done[i - 1].get("voice") == "gcloud":
                            sec = done[i - 1]["seconds"]
                        else:
                            sec = speak_cloud(text, out)
                        meta.append({"text": text, "seconds": round(sec, 2), "file": out, "voice": "gcloud"})
                    ccta = f"{out_dir}/common_cta_gcloud.wav"
                    if not os.path.exists(ccta):
                        speak_cloud(CTA_TEXT, ccta)
                    import wave
                    with wave.open(ccta) as w:
                        last = {"text": CTA_TEXT, "seconds": round(w.getnframes() / w.getframerate(), 2), "file": ccta, "voice": "gcloud"}
                    for i, m in enumerate(meta, 1):
                        print(P["name"], i, voice, f"{m['seconds']:.1f}s", m["text"], flush=True)
                    json.dump(meta + [last], open(prev, "w"), ensure_ascii=False, indent=1)
                    continue
                except SystemExit as e2:
                    print(P["name"], "Cloud TTS も失敗:", str(e2)[:120], flush=True)
            print(P["name"], "macOS Kyoko で代替を試みる", flush=True)
            # クラウド(Linux)には Kyoko が無い／REEL_NO_FALLBACK=1 なら声を混ぜない → このポイントは動画化しない
            if not shutil.which("say") or os.environ.get("REEL_NO_FALLBACK") == "1":
                if os.path.exists(prev):
                    os.remove(prev)
                print(P["name"], "代替音声なしのためスキップ", flush=True)
                continue
            voice, meta = "kyoko", []
            for i, text in enumerate(texts, 1):
                out = f"{out_dir}/{P['name']}_s{i}.wav"
                meta.append({"text": text, "seconds": round(speak_local(text, out), 2), "file": out, "voice": "kyoko"})
            kcta = f"{out_dir}/common_cta_kyoko.wav"
            if not os.path.exists(kcta):
                speak_local(CTA_TEXT, kcta)
            import wave
            with wave.open(kcta) as w:
                last = {"text": CTA_TEXT, "seconds": round(w.getnframes() / w.getframerate(), 2), "file": kcta, "voice": "kyoko"}
        for i, m in enumerate(meta, 1):
            print(P["name"], i, voice, f"{m['seconds']:.1f}s", m["text"], flush=True)
        json.dump(meta + [last], open(prev, "w"), ensure_ascii=False, indent=1)

def generate_silent(points: list[dict], out_dir: str, seconds: float = 3.0) -> None:
    """動作確認用: ナレーションの代わりに無音を置く（Gemini の枠を使わずに動画化まで試す）。"""
    import wave
    for P in points:
        meta = []
        for i, text in enumerate(lines(P) + [CTA_TEXT], 1):
            out = f"{out_dir}/{P['name']}_s{i}.wav"
            with wave.open(out, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
                w.writeframes(b"\x00\x00" * int(24000 * seconds))
            meta.append({"text": text, "seconds": seconds, "file": out, "voice": "silent"})
        json.dump(meta, open(f"{out_dir}/{P['name']}_scenes.json", "w"), ensure_ascii=False, indent=1)
        print(P["name"], "silent", flush=True)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="build_reel_data.py の出力")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--cta-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "voice"))
    ap.add_argument("--silent", action="store_true", help="無音で代用（動作確認用）")
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    os.makedirs(a.out_dir, exist_ok=True)
    if a.silent:
        points = json.load(open(a.data))["points"]
        generate_silent([p for p in points if not a.names or p["name"] in a.names], a.out_dir)
        raise SystemExit(0)
    generate(json.load(open(a.data))["points"], a.out_dir, a.cta_dir, a.names)
