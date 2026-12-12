#!/usr/bin/env python3
"""候補を選び、発表ページの本文をスクリプトが取ってくる（Claude にはネットも files も触らせないため）。

  python3 fetch_sources.py <candidates.json> <published.json> <out.json> [--max 12]

- 候補（wavehack-news Worker の /internal/news/candidates）から、公開済みの記事と同じ出典 URL のものを除き、新しい順に --max 件
- 発表ページの本文は、決めたドメインだけから取る（下の ALLOWED）。WSL（worldsurfleague.com）はどんな形でも取らない
  リダイレクトでほかのドメインへ飛ぶ場合も取らない。https だけ。1ページ 2MB・20秒まで
- 取れなければ RSS の題と要約だけを材料にする（ISA の記事ページは確認画面で読めないことが多い）
- 出力: {"candidates": [{id, feed, publisher, title, url, published_at, summary, page_text, page_status, lang}]}
外部ライブラリ不要。発表ページが取れない（GitHub Actions の runner から断られる等）ときも落ちずに、題と要約だけで進む。
"""
from __future__ import annotations

import html
import json
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

# 本文を自動で読むドメイン: 規約で報道利用が認められている PR TIMES と気象庁、
# 利用規約が無く robots.txt で記事ページを許可している団体サイト（波乗りジャパン＝NSA、Surfrider Foundation Japan。
# news_sources_research.md 2-1・2-6。2026-12-12 追加）。
# 波乗りジャパンは RSS に本文が無い（content:encoded も空）ので、ここで読まないと材料が題だけになる。
# ISA は今までどおり RSS（Worker）で検知するだけ（記事ページは確認画面で読めないことが多い）
ALLOWED = ("prtimes.jp", "jma.go.jp", "naminori-japan.org", "surfrider.jp")
BLOCKED = ("worldsurfleague.com", "jpsa.com")
UA = "WaveHackNewsBot/1.0 (+https://wavehack.surf/about)"
MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 6000


def host_ok(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    h = (u.hostname or "").lower().rstrip(".")
    if u.scheme != "https" or not h:
        return False
    if any(h == b or h.endswith("." + b) for b in BLOCKED):
        return False
    return any(h == a or h.endswith("." + a) for a in ALLOWED)


class _NoOffsiteRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not host_ok(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect to a domain that is not allowed", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_NoOffsiteRedirect())


# NUL などの制御文字（改行・タブ以外）。PR TIMES の題に NUL が混じることがある（2026-12 に確認）
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean(s) -> str:
    return _CTRL_RE.sub("", s) if isinstance(s, str) else s


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg|header|footer|nav|form)[^>]*>.*?</\1>", " ", raw)
    m = re.search(r"(?is)<(article|main)[^>]*>(.*?)</\1>", raw)
    body = m.group(2) if m else raw
    body = re.sub(r"(?i)<br\s*/?>|</p>|</h\d>|</li>", "\n", body)
    text = html.unescape(re.sub(r"<[^>]+>", " ", body))
    text = re.sub(r"[ \t　]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return clean(text).strip()[:MAX_TEXT]


def fetch_text(url: str, opener=None) -> tuple[str, str]:
    if not host_ok(url):
        return "", "skipped_domain"
    try:
        req = urllib.request.Request(url, headers={"user-agent": UA, "accept": "text/html"})
        with (opener or _opener).open(req, timeout=20) as r:
            if not host_ok(r.geturl()):
                return "", "skipped_redirect"
            raw = r.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                return "", "too_large"
            charset = r.headers.get_content_charset() or "utf-8"
            return html_to_text(raw.decode(charset, errors="replace")), "ok"
    except urllib.error.HTTPError as e:
        return "", f"http_{e.code}"
    except Exception as e:  # noqa: BLE001 — 取れなければ RSS の要約だけで進める
        return "", f"error_{type(e).__name__}"


def lang_of(text: str) -> str:
    letters = re.findall(r"[A-Za-z]", text)
    kana_kanji = re.findall(r"[぀-ヿ一-鿿]", text)
    return "en" if len(letters) > 3 * max(1, len(kana_kanji)) else "ja"


def main(argv: list[str]) -> int:
    cands = json.load(open(argv[1], encoding="utf-8")).get("candidates", [])
    published = json.load(open(argv[2], encoding="utf-8")).get("articles", [])
    limit = int(argv[argv.index("--max") + 1]) if "--max" in argv else 12
    done = {u for a in published for u in (a.get("source_urls") or [])}
    def blocked(url: str) -> bool:
        h = (urlparse(url).hostname or "").lower()
        return any(h == b or h.endswith("." + b) for b in BLOCKED)

    # 公開済みと同じ出典・WSL/JPSA は材料にしない（本文を取るかどうかは fetch_text が ALLOWED で決める）
    picked = [c for c in cands if c.get("url") and c["url"] not in done and not blocked(c["url"])]
    picked.sort(key=lambda c: c.get("published_at") or c.get("collected_at") or "", reverse=True)
    out = []
    for c in picked[:limit]:
        text, status = fetch_text(c["url"])
        out.append({**{k: clean(c.get(k)) for k in ("id", "feed", "publisher", "title", "url", "published_at", "summary", "group")},
                    "page_text": text, "page_status": status,
                    "lang": lang_of(f"{c.get('title', '')} {c.get('summary', '')} {text[:500]}")})
    json.dump({"candidates": out}, open(argv[3], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # ログには件数と取得結果のコードだけ（題・URL は出さない。Actions のログは公開リポジトリで誰でも見られる）
    statuses: dict[str, int] = {}
    for x in out:
        statuses[x["page_status"]] = statuses.get(x["page_status"], 0) + 1
    codes = ", ".join(f"{k}={v}" for k, v in sorted(statuses.items()))
    print(f"[fetch_sources] 候補 {len(cands)} 件 → 材料 {len(out)} 件（本文あり {sum(1 for x in out if x['page_text'])}"
          f"{'。本文の取得: ' + codes if codes else ''}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
