"""Threads（@wavehack_jp）にサーファーの「あるある」をテキストで出す（threads-aruaru.yml、月・水・金 20:00 JST）。

本文は人が書き（social/manual/aruaru-*.json）、ideas_agent.py --from-file で検査して wavehack-api に送る
（kind=aruaru）。Slack #wave-hack-instagram の承認カードで［許可］したものだけを、許可の古い順に1本ずつ出す。
本文は API の script.scenes[0].say（Slack の［編集］で直した文もここに入る）。

投稿の条件（本番）:
  - 月・水・金。--deadline（既定 22:30 JST）を過ぎたら出さない。--not-before（既定 20:00 JST）より前ならそこまで待つ
  - 今日（JST）すでに aruaru を出していれば何もしない（API の posted_at）。許可済みが無ければ何もしない
  - 投稿の直前に本文をもう一度検査する（Slack の編集でリンク等が入った場合）。不合格なら /failed にして飛ばす
  - THREADS_ARUARU_ENABLED=='true' と THREADS_ACCESS_TOKEN があるときだけ投稿。失敗したら 60 秒後に1回だけ再試行し、
    それでも駄目なら Slack に知らせる（その回は approved のまま残り、次の回にもう一度試す）
  - 投稿の前に自分の最近の投稿の1行目を見て、同じ1行目があれば投稿せず投稿済みとして記録する（記録だけ失敗した回の二重投稿防止）
  - 投稿後に許可済みの残りが1本以下になったら Slack に「在庫が少ない」と知らせる（残り2本以上→1本になったとき1回。
    残り0本になったときは、補充した1本を出して0本になった場合だけ知らせる）

  python social/aruaru.py [--dry-run] [--not-before 20:00] [--deadline 22:30]
環境変数: WAVEHACK_API_URL / WAVEHACK_CRON_SECRET / THREADS_ACCESS_TOKEN / THREADS_ARUARU_ENABLED / SLACK_BOT_TOKEN
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import edu_rules as R  # noqa: E402
import slack_files  # noqa: E402
import threads_posts as T  # noqa: E402
from social_api import SocialApi  # noqa: E402

JST = timezone(timedelta(hours=9))
KIND = "aruaru"
SERIES = "あるある"
TOPIC_TAG = "サーフィン"
POST_DAYS = (0, 2, 4)  # 月・水・金
MIN_CHARS = 30
MAX_CHARS = 200
LOW_STOCK = 1

# 公式・宣伝っぽい語（一人のサーファーのつぶやきにする）
BANNED_WORDS = ("みんな", "皆さん", "皆様", "みなさん", "フォローして", "フォローしてね", "保存して", "いいねして", "シェアして",
                "拡散", "コメントで教えて", "プロフィール", "プロフ", "DM", "Wave Hack", "WAVE HACK", "wavehack",
                "ウェーブハック", "アプリ", "ダウンロード", "公式")
LINK_RE = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|jp|net|surf|io|me|co)\b", re.I)
TAG_RE = re.compile(r"[#＃]\S")


def log(*a) -> None:
    print(*a, flush=True)


# ---------------------------------------------------------------- 本文の検査
def check_text(text: str) -> list[str]:
    """不合格の理由の一覧（空なら合格）。"""
    errs: list[str] = []
    t = (text or "").strip()
    n = len(t)
    if n < MIN_CHARS:
        errs.append(f"本文が短い（{n}字。{MIN_CHARS}字以上）")
    if n > MAX_CHARS:
        errs.append(f"本文が長い（{n}字。{MAX_CHARS}字以内）")
    if T.tlen(t) > T.MAX_LEN:
        errs.append(f"Threads の上限（{T.MAX_LEN}字）を超える")
    for w in BANNED_WORDS:
        if w.lower() in t.lower():
            errs.append(f"「{w}」は使わない（公式・宣伝っぽい）")
    if LINK_RE.search(t):
        errs.append("リンクは入れない")
    if TAG_RE.search(t):
        errs.append("ハッシュタグは入れない（トピックは投稿時に付ける）")
    if re.search(r"<[^>]+>", t):
        errs.append("タグ（<b> など）は入れない")
    return errs


def lint(text: str) -> list[str]:
    """AI っぽい言い回しの警告（edu と同じ辞書）。"""
    return R.lint_style(text or "")


def idea_text(idea: dict) -> str:
    """ファイルのネタ（text か script.scenes[0].say）か API のネタから本文を取る。"""
    if isinstance(idea.get("text"), str):
        return idea["text"].strip()
    scenes = (idea.get("script") or {}).get("scenes") or []
    say = scenes[0].get("say") if scenes and isinstance(scenes[0], dict) else ""
    return (say or "").strip()


def to_api_idea(idea: dict) -> tuple[dict, list[str]]:
    """ファイルの1本を API に送る形にする。(送る形, 不合格の理由)。言い回しの警告は review_notes に載せる。"""
    title = str(idea.get("title") or "").strip()
    text = idea_text(idea)
    errs = ([] if title else ["title がありません"]) + check_text(text)
    style = lint(text)
    notes = [f"機械検査 合格（ファイルから送信、{len(text)}字、LLM のレビューなし）"]
    if str(idea.get("review_notes") or "").strip():
        notes.append(str(idea["review_notes"]).strip())
    if style:
        notes.append("言い回しの注意: " + " / ".join(style))
    out = {"kind": KIND, "title": title, "pitch": str(idea.get("pitch") or ""),
           "script": {"series": SERIES, "title": title, "scenes": [{"kind": "text", "say": text}]},
           "sources": [], "review_notes": "\n".join(notes)}
    return out, errs


# ---------------------------------------------------------------- 状態
def jst_date(iso: str | None) -> date | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(JST).date()
    except ValueError:
        return None


def posted_on(ideas: list[dict], day: date) -> dict | None:
    return next((i for i in ideas if i.get("status") == "posted" and jst_date(i.get("posted_at")) == day), None)


def approved(ideas: list[dict]) -> list[dict]:
    """許可済み（古い承認順。API の next と同じ並び）。"""
    rows = [i for i in ideas if i.get("status") == "approved"]
    return sorted(rows, key=lambda i: (i.get("decided_at") is None, i.get("decided_at") or "", i.get("id") or 0))


def low_stock_notice(ideas_before: list[dict], posted: dict) -> str | None:
    """投稿後の在庫の知らせ（出さないなら None）。ideas_before は投稿前の一覧。"""
    left = len(approved(ideas_before)) - 1
    if left > LOW_STOCK:
        return None
    if left == LOW_STOCK:
        return f"Threads あるある: 許可済みの在庫が残り{left}本です。次のネタを用意して Slack で許可してください。"
    # 残り0本: 前回の投稿で「残り1本」を知らせ済みのはず。前回の投稿のあとに許可した1本を出した場合だけ知らせる
    prev = max((i.get("posted_at") or "" for i in ideas_before if i.get("status") == "posted"), default="")
    if prev and (posted.get("decided_at") or "") <= prev:
        return None
    return "Threads あるある: 許可済みの在庫がなくなりました。次のネタを用意して Slack で許可してください。"


def enabled() -> bool:
    return (os.environ.get("THREADS_ARUARU_ENABLED", "").strip().lower() == "true"
            and bool(os.environ.get("THREADS_ACCESS_TOKEN", "").strip()))


def at(day: date, hm: str) -> datetime:
    h, m = (int(x) for x in hm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=JST)


def gh_summary(text: str) -> None:
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


# ---------------------------------------------------------------- 投稿
def publish(text: str, retry_after: int = T.RETRY_AFTER_SEC) -> tuple[str | None, str]:
    """(投稿 id か "posted"（既に出ていた）, 失敗の理由)。失敗なら id は None。"""
    head = T.first_line(text)
    reason = ""
    for attempt in (1, 2):
        try:
            th = T.Threads()
            if head and head in th.recent_heads():
                log("同じ1行目の投稿が既にあるので出さない（投稿済みとして記録する）:", head)
                return "posted", ""
            tid = th.publish_text(text, TOPIC_TAG)
            log("Threads published", tid)
            return tid, ""
        except Exception as e:  # noqa: BLE001
            reason = T._sanitized(e)[:300]
            log(f"::warning::Threads への投稿に失敗（{attempt}/2）:", reason)
            if attempt == 1:
                time.sleep(retry_after)
    return None, reason


def permalink(tid: str) -> str:
    if not tid or tid == "posted":
        return ""
    try:
        return str(T.Threads()._req("GET", tid, {"fields": "permalink"}).get("permalink") or "")
    except Exception as e:  # noqa: BLE001  リンクが取れなくても投稿の記録は続ける
        log("::warning::permalink を取れませんでした:", T._sanitized(e)[:200])
        return ""


def run(api: SocialApi, now: datetime, dry: bool, not_before: str = "20:00", deadline: str = "22:30",
        sleep=time.sleep, retry_after: int = T.RETRY_AFTER_SEC) -> int:
    today = now.date()
    ideas = api.list_ideas(500, kind=KIND)
    stock = approved(ideas)
    log(f"aruaru: 許可済み {len(stock)}本 / 全 {len(ideas)}本")

    if dry:
        if not stock:
            log("許可済みのあるあるがありません（本番なら何もしない）")
            return 0
        idea = api.get_idea(stock[0]["id"])
        text = idea_text(idea)
        errs = check_text(text)
        log(f"===== 次に出す: id={idea['id']}『{idea.get('title')}』{len(text)}字 / topic_tag={TOPIC_TAG}"
            f"{'' if not errs else ' / 不合格: ' + '・'.join(errs)}")
        log(text)
        gh_summary(f"### 次に出す: {idea.get('title')}（許可済み {len(stock)}本）\n\n```\n{text}\n```\n")
        done = posted_on(ideas, today)
        if done:
            log(f"（今日は投稿済み: id={done['id']}）")
        return 0

    if today.weekday() not in POST_DAYS:
        log("月・水・金以外なので出さない")
        return 0
    if now >= at(today, deadline):
        log(f"{deadline} JST を過ぎたので出さない")
        return 0
    if posted_on(ideas, today):
        log("今日の分は投稿済み")
        return 0
    if not stock:
        log("許可済みのあるあるがないので何もしない")
        return 0
    if not enabled():
        log("THREADS_ARUARU_ENABLED が true でない（またはトークンなし）ので投稿しない")
        return 0

    start = at(today, not_before)
    if now < start:
        wait = (start - now).total_seconds()
        log(f"{not_before} JST まで {wait / 60:.0f} 分待つ")
        sleep(wait)
        # 待っている間に別の起動が出していないか確かめ直す
        ideas = api.list_ideas(500, kind=KIND)
        if posted_on(ideas, today):
            log("今日の分は投稿済み")
            return 0

    # 本文に問題がある回は飛ばして次へ（最大で在庫の数まで）
    for _ in range(len(approved(ideas))):
        idea = api.next_idea(KIND)
        if not idea:
            log("許可済みのあるあるがないので何もしない")
            return 0
        text = idea_text(idea)
        errs = check_text(text)
        if not errs:
            break
        log(f"::warning::id={idea['id']} の本文が検査で不合格:", " / ".join(errs))
        api.failed(idea["id"], "投稿前の検査で不合格: " + " / ".join(errs))  # API が Slack のスレッドに知らせる
        ideas = api.list_ideas(500, kind=KIND)
    else:
        return 0

    log(f"id={idea['id']}『{idea.get('title')}』{len(text)}字")
    log(text)
    tid, reason = publish(text, retry_after)
    if tid is None:
        slack_files.notify(f"Threads あるあるの投稿失敗: 『{idea.get('title')}』/ {reason}（許可済みのまま、次の回にもう一度試します）")
        return 0
    api.posted(idea["id"], "" if tid == "posted" else tid, permalink(tid))
    msg = low_stock_notice(ideas, idea)
    if msg:
        slack_files.notify(msg)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Threads にサーファーのあるあるを出す（月・水・金 20:00 JST）")
    ap.add_argument("--dry-run", action="store_true", help="投稿せず、次に出す本文と在庫を表示する")
    ap.add_argument("--not-before", default="20:00", help="この時刻（JST）より前なら待ってから出す")
    ap.add_argument("--deadline", default="22:30", help="この時刻（JST）を過ぎたら出さない")
    a = ap.parse_args()
    return run(SocialApi(), datetime.now(JST), a.dry_run, a.not_before, a.deadline)


if __name__ == "__main__":
    raise SystemExit(main())
