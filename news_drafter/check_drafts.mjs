#!/usr/bin/env node
// ==========================================================================
//  下書きの機械チェック（LLM を使わない。news_plan.md 2-4「機械チェック」）
//
//  node check_drafts.mjs extract <claude -p の出力 JSON>
//      … claude -p --output-format json の結果から、構造化出力（structured_output か result の JSON）を取り出す
//  node check_drafts.mjs check <drafts.json> <materials.json> <facts.json> <published.json>
//      … 各下書きを検査し、API に送る形（article と checks）にする。ok=false は送らない
//  node check_drafts.mjs summary <checked.json>
//      … 件数と見送りの理由のコードだけを1行で出す（公開リポジトリの Actions のログ用。題・本文・出典は出さない）
//  node check_drafts.mjs selftest
//
//  出典は、集めた候補（materials.json。Worker が RSS から集めたもの）からだけ作る。
//  下書き係（LLM）が書いた URL・題は使わない（candidate_ids で候補を指すだけ）。
//
//  見送り（ok=false）にするもの
//    - 元の文章（候補の題・要約・本文・根拠の抜き書き）と20字以上同じ文字列が続く
//    - 事実の文（fact.text）が元の文章を写していて、記事がその文と20字以上同じ（写しが事実を通って入るのを防ぐ）
//    - 本文が 200字未満・1200字超、candidate_ids が候補に無い、公開済みの記事と同じ出典、WSL・JPSA
//  確認に回すための印（checks。API が #wave-hack-news-review に回す）
//    - numbers_unmatched: 本文の数字のうち、事実・候補のどこにも無いもの
//    - notes: 英語の発表がもとの記事（訳になっていないかは機械で判定できないので、ISA を含め英語は全部確認へ）、
//             字数の外れ、強い言葉
//    - person_centric / image_needs_check: 下書きの申告
// ==========================================================================
import { readFileSync } from "node:fs";

const OVERLAP = 20;
const BANNED = /衝撃|まさか|速報[!！]|まとめ|驚愕|神回|ヤバ|絶対/;

export function extract(raw) {
  const j = typeof raw === "string" ? JSON.parse(raw) : raw;
  if (j && typeof j.structured_output === "object" && j.structured_output) return j.structured_output;
  if (j && typeof j.result === "string") {
    const m = j.result.match(/```(?:json)?\s*([\s\S]*?)```/);
    return JSON.parse(m ? m[1] : j.result);
  }
  return j;
}

const norm = (s) => String(s ?? "").normalize("NFKC").replace(/\s+/g, "").toLowerCase();
const numbersIn = (s) => (String(s).normalize("NFKC").match(/\d+(?:[.,]\d+)?/g) ?? []).map((x) => x.replace(/,/g, ""));

/** a の中で、b と n 字以上同じ文字列が続く最初の箇所 */
export function longestOverlap(a, b, n = OVERLAP) {
  const A = norm(a);
  const B = norm(b);
  if (A.length < n || B.length < n) return null;
  const grams = new Set();
  for (let i = 0; i + n <= B.length; i++) grams.add(B.slice(i, i + n));
  for (let i = 0; i + n <= A.length; i++) {
    const g = A.slice(i, i + n);
    if (grams.has(g)) return g;
  }
  return null;
}

const hostOf = (u) => {
  try {
    return new URL(u).hostname.toLowerCase();
  } catch {
    return "";
  }
};
const isEnglish = (c) => c.lang === "en" || c.feed === "isa";

export function checkDraft(d, { materials, facts, published }) {
  const fail = [];
  const codes = []; // 見送りの理由のコード（公開リポジトリのログに出すのはこちらだけ。fail は元の文章を含むことがある）
  const notes = [];
  const no = (code, msg) => {
    codes.push(code);
    fail.push(msg);
  };
  const ids = Array.isArray(d.candidate_ids) ? d.candidate_ids : [];
  const cands = ids.map((id) => materials.find((c) => c.id === id)).filter(Boolean);
  if (!ids.length || cands.length !== ids.length) no("unknown_candidate", "集めた候補に無い candidate_ids");
  const topic = (facts.topics ?? []).find((t) => (t.candidate_ids ?? []).some((id) => ids.includes(id)));
  const sourceText = [...cands.flatMap((c) => [c.title, c.summary, c.page_text]), ...(topic?.facts ?? []).map((f) => f.source_quote)].join("\n");
  // 事実の文のうち、元の文章を写しているもの（それと同じ文を記事が持っていたら写しとみなす）
  const copiedFacts = (topic?.facts ?? []).filter((f) => longestOverlap(f.text, sourceText)).map((f) => f.text);
  const factText = [sourceText, ...(topic?.facts ?? []).map((f) => f.text), topic?.event?.name, topic?.event?.dates, topic?.event?.place].join("\n");
  const body = String(d.body_md ?? "");
  const all = `${d.title}\n${d.summary}\n${body}`;

  const ov = longestOverlap(all, sourceText) ?? longestOverlap(all, copiedFacts.join("\n"));
  if (ov) no("overlap", `元の文章と${OVERLAP}字以上同じ（「${ov}」）`);
  const len = [...body.replace(/\s/g, "")].length;
  if (len < 200 || len > 1200) no("length", `本文の字数 ${len}`);
  else if (len < 300 || len > 700) notes.push(`本文の字数 ${len}（目安 300〜700）`);
  if (BANNED.test(all)) notes.push(`強い言葉（「${all.match(BANNED)[0]}」）`);
  if (/https?:\/\/|\]\(/.test(body)) no("url_in_body", "本文にリンク・URL");
  if (cands.some(isEnglish)) notes.push("英語の発表がもとの記事（訳した文章になっていないか、事実の取り違えが無いかを確認）");

  for (const c of cands) {
    const h = hostOf(c.url);
    if (h.endsWith("worldsurfleague.com")) no("wsl", "WSL の出典");
    if (h.endsWith("jpsa.com")) no("jpsa", "JPSA の出典（了承前）");
  }
  const publishedUrls = new Set((published.articles ?? []).flatMap((a) => a.source_urls ?? []));
  if (cands.some((c) => publishedUrls.has(c.url))) no("already_published", "公開済みの記事と同じ出典");

  const known = new Set(numbersIn(factText));
  const unmatched = [...new Set(numbersIn(all).filter((x) => !known.has(x)))];

  // 出典は候補から（URL・題・日時は RSS のまま。発表元の名前だけ、PR TIMES 全体のフィードなら会社名を添える）
  const sources = cands.map((c) => ({
    // prtimes-news は PR TIMES のニュース用サイトマップ（wavehack-news Worker、2026-12-12 追加）。全体 RSS と同じ扱い
    publisher: (c.feed === "prtimes" || c.feed === "prtimes-news") && topic?.org_name ? `${topic.org_name}（PR TIMES）` : c.publisher,
    title: c.title,
    url: c.url,
    published_at: c.published_at ?? null,
    link: "article",
  }));

  return {
    ok: fail.length === 0,
    fail,
    fail_codes: [...new Set(codes)],
    article: {
      slug: d.slug,
      kind: "quote",
      section: d.section,
      category: d.category,
      title: d.title,
      summary: d.summary,
      body_md: body,
      sources,
      spots: [],
      author: "Wave Hack 編集部",
    },
    checks: {
      numbers_unmatched: unmatched,
      person_centric: d.person_centric === true || topic?.person_centric === true,
      image_needs_check: d.image_needs_check === true || topic?.image_needs_check === true,
      notes,
    },
  };
}

function selftest() {
  const assert = (c, m) => {
    if (!c) throw new Error(m);
  };
  const materials = [
    { id: "c1", feed: "prtimes", lang: "ja", publisher: "PR TIMES", title: "滋賀・草津「WAVE PARK BIWAKO」最新型サーフィン用プール導入に伴う設計高度化のため工事着手時期を見直し", summary: "開業を2030年7月に変更", page_text: "", url: "https://prtimes.jp/main/html/rd/p/1.html", published_at: "2026-11-24T06:00:00Z" },
    { id: "c2", feed: "isa", lang: "en", publisher: "ISA（国際サーフィン連盟）", title: "Australia Sweeps 2026 ISA World Surfing Games", summary: "Australia claims gold across the board", page_text: "", url: "https://isasurf.org/news/aus/", published_at: null },
  ];
  const facts = {
    topics: [
      { candidate_ids: ["c1"], org_name: "株式会社JPF", facts: [{ text: "開業予定は2030年7月", source_quote: "2030年7月の開業を目指す" }, { text: "着工期限は2028年7月15日", source_quote: "2028年7月15日まで" }] },
      { candidate_ids: ["c2"], facts: [{ text: "オーストラリアが団体で金", source_quote: "Australia claims gold" }] },
    ],
  };
  const ctx = (over = {}) => ({ materials, facts, published: { articles: [] }, ...over });
  const base = {
    candidate_ids: ["c1"],
    slug: "wave-park-biwako-2030",
    section: "domestic",
    category: "国内・施設",
    title: "WAVE PARK BIWAKO の開業は2030年に",
    summary: "運営会社が開業の予定を変えると発表しました。",
    body_md: "滋賀県草津市で計画中のウェーブプールについて、運営会社は開業の予定を2030年7月にすると発表しました。".repeat(4),
    sources: [{ publisher: "偽", title: "偽", url: "https://evil.example/x" }],
  };
  const ok = checkDraft(base, ctx());
  assert(ok.ok, JSON.stringify(ok.fail));
  assert(ok.article.sources.length === 1 && ok.article.sources[0].url === materials[0].url, "出典は候補から（LLM の URL は使わない）");
  assert(ok.article.sources[0].publisher === "株式会社JPF（PR TIMES）", "PR TIMES は会社名を添える");
  const viaSitemap = checkDraft(base, ctx({ materials: materials.map((m) => (m.id === "c1" ? { ...m, feed: "prtimes-news" } : m)) }));
  assert(viaSitemap.ok && viaSitemap.article.sources[0].publisher === "株式会社JPF（PR TIMES）", "PR TIMES のサイトマップも会社名を添える");
  assert(ok.checks.numbers_unmatched.length === 0, "数字は事実にある");
  assert(!ok.checks.notes.some((x) => x.includes("英語")), "日本語の発表は英語の注記なし");
  const wrongNum = checkDraft({ ...base, body_md: base.body_md + "定員は500人です。" }, ctx());
  assert(wrongNum.checks.numbers_unmatched.includes("500"), "事実に無い数字");
  const copied = checkDraft({ ...base, body_md: base.body_md + "最新型サーフィン用プール導入に伴う設計高度化のため工事着手時期を見直し" }, ctx());
  assert(!copied.ok && copied.fail[0].includes("20字以上"), "写した文章は見送り");
  assert(copied.fail_codes.join() === "overlap", "見送りの理由のコード");
  const sum = summarize({ drafts: [ok, copied, wrongNum] });
  assert(sum.includes("下書き 3 件") && sum.includes("送れる 2 件") && sum.includes("overlap=1") && !sum.includes("設計高度化"), "summary は件数とコードだけ");
  // 事実の文が元の文を写していて、記事がその文を使っていたら見送り
  const facts2 = { topics: [{ candidate_ids: ["c1"], facts: [{ text: "最新型サーフィン用プール導入に伴う設計高度化のため見直す", source_quote: "" }] }] };
  const viaFacts = checkDraft({ ...base, body_md: base.body_md + "最新型サーフィン用プール導入に伴う設計高度化のため見直すとのことです。" }, ctx({ facts: facts2 }));
  assert(!viaFacts.ok, "事実を通った写しも見送り");
  const unknown = checkDraft({ ...base, candidate_ids: ["zzz"] }, ctx());
  assert(!unknown.ok, "候補に無い id は見送り");
  const dup = checkDraft(base, ctx({ published: { articles: [{ source_urls: ["https://prtimes.jp/main/html/rd/p/1.html"] }] } }));
  assert(!dup.ok, "公開済みと同じ出典は見送り");
  const en = checkDraft({ ...base, candidate_ids: ["c2"], body_md: "オーストラリアが団体で金メダルを取りました。".repeat(12) }, ctx());
  assert(en.ok && en.checks.notes.some((x) => x.includes("英語")), "英語（ISA）の発表は確認へ");
  const link = checkDraft({ ...base, body_md: base.body_md + "詳しくは https://prtimes.jp/ へ。" }, ctx());
  assert(!link.ok, "本文に URL は見送り");
  assert(extract({ structured_output: { drafts: [] } }).drafts.length === 0, "structured_output");
  assert(extract({ result: '```json\n{"drafts":[1]}\n```' }).drafts.length === 1, "result の JSON");
  console.log("check_drafts selftest: ok");
}

/** 件数と見送りの理由のコードだけの1行（題・本文・出典・元の文章は入れない） */
export function summarize(checked) {
  const ds = checked.drafts ?? [];
  const okN = ds.filter((d) => d.ok).length;
  const codes = {};
  for (const d of ds) for (const c of d.fail_codes ?? []) codes[c] = (codes[c] ?? 0) + 1;
  const sent = ds.filter((d) => d.ok);
  const marks = {
    numbers: sent.filter((d) => (d.checks?.numbers_unmatched ?? []).length).length,
    person: sent.filter((d) => d.checks?.person_centric).length,
    image: sent.filter((d) => d.checks?.image_needs_check).length,
    notes: sent.filter((d) => (d.checks?.notes ?? []).length).length,
  };
  const why = Object.entries(codes).map(([k, v]) => `${k}=${v}`).join(", ");
  return `下書き ${ds.length} 件 / 送れる ${okN} 件 / 見送り ${ds.length - okN} 件${why ? `（${why}）` : ""}` +
    ` / 確認の印（送れるもののうち）: 数字 ${marks.numbers}・個人 ${marks.person}・画像 ${marks.image}・注記 ${marks.notes}`;
}

const [cmd, ...args] = process.argv.slice(2);
if (cmd === "extract") {
  process.stdout.write(JSON.stringify(extract(readFileSync(args[0], "utf8")), null, 1));
} else if (cmd === "check") {
  const drafts = JSON.parse(readFileSync(args[0], "utf8")).drafts ?? [];
  const materials = JSON.parse(readFileSync(args[1], "utf8")).candidates ?? [];
  const facts = JSON.parse(readFileSync(args[2], "utf8"));
  const published = JSON.parse(readFileSync(args[3], "utf8"));
  const out = drafts.map((d) => checkDraft(d, { materials, facts, published }));
  process.stdout.write(JSON.stringify({ drafts: out }, null, 1));
} else if (cmd === "summary") {
  console.log(summarize(JSON.parse(readFileSync(args[0], "utf8"))));
} else if (cmd === "selftest") {
  selftest();
} else if (cmd) {
  console.error(`unknown command: ${cmd}`);
  process.exit(2);
}
