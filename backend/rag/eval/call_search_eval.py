"""챗봇 과거 통화 검색 평가: 질문 -> 정답 통화를 찾는지, 관계없는 질문에는 아무것도 찾지 않는지.

    python -m rag.eval.call_search_eval --out <리포트.md>            # 가짜 임베더(글자 2-gram). 동작 확인용
    python -m rag.eval.call_search_eval --embed --out <리포트.md>    # Gemini(RAG_EMBED_*). 실제 값

데이터(rag/eval/call_search_sample.jsonl, 직접 만든 가짜):
- type=call: 통화 요약(유형, 고객 문의, 조치). call_search.call_doc 으로 임베딩한다(운영 색인과 같은 글).
- type=question: 질문과 정답 통화(gold). gold 가 빈 질문(N..)은 관계없는 질문이다. 아무것도 찾지 않아야 맞다.
- 질문은 통화 요약과 다른 말로 썼다(예: 통화 '결재선 순서 변경', 질문 '승인 순서 바꾸고 싶다는 문의').
비교: 키워드(질문의 낱말이 요약에 글자로 들어 있는 통화, 겹친 낱말 수 순) vs 의미 검색(코사인 유사도 순).
지표:
- 적중@1, 적중@k: 정답 통화가 1위 / 상위 k 안에 있는 질문 비율
- 재현율@k: 정답 통화 중 상위 k 안에 든 비율
- MRR: 첫 정답 순위의 역수 평균
- 하한별 표: 하한 이상만 남길 때 정답 질문의 적중@k 와 관계없는 질문에서 무언가 찾은 수(오탐)
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.rag.call_search import call_doc, search_memory
from app.rag.embedder import FakeEmbedder, get_embedder
from app.rag.text import WORD_RE, strip_josa

ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
STOP = {"문의", "어떻게", "처리했어", "안내했어", "대응했어", "처리", "사례", "알려줘", "요청은", "요청", "관련", "방법",
        "했어", "도와줬어", "뭐라고", "불만은", "불만", "문의는", "건은", "고객은", "고객한테", "항의는", "항의"}


def load(path):
    calls, qs = [], []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            (calls if r["type"] == "call" else qs).append(r)
    return calls, qs


def keyword_rank(question: str, calls: list[dict], k: int) -> list[str]:
    """질문 낱말(조사 떼고 2자 이상, 흔한 말 제외)이 통화 요약에 글자로 들어 있는 수로 순위를 매긴다."""
    words = {strip_josa(w) for w in WORD_RE.findall(question)} - STOP
    words = {w for w in words if len(w) >= 2}
    scored = []
    for c in calls:
        text = f"{c['customer_question']} {c['action_taken']}"
        n = sum(1 for w in words if w in text)
        if n:
            scored.append((-n, c["id"]))
    return [cid for _, cid in sorted(scored)[:k]]


def metrics(ranked: dict, qs: list[dict], k: int) -> dict:
    real = [q for q in qs if q["gold"]]
    h1 = hk = rr = found = total = 0
    for q in real:
        r = ranked[q["id"]][:k]
        g = set(q["gold"])
        h1 += bool(r[:1]) and r[0] in g
        hk += any(x in g for x in r)
        found += len(g & set(r))
        total += len(g)
        rr += next((1 / (i + 1) for i, x in enumerate(r) if x in g), 0.0)
    none = [q for q in qs if not q["gold"]]
    fp = sum(1 for q in none if ranked[q["id"]])
    n = len(real)
    return {"hit1": h1 / n, "hitk": hk / n, "recall": found / total, "mrr": rr / n, "fp": fp, "n_none": len(none)}


def evaluate(calls, qs, embedder, k=5, thresholds=(0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8)) -> dict:
    docs = embedder.embed_documents([call_doc(c["category"], c["customer_question"], c["action_taken"]) for c in calls])
    vecs = embedder.embed_queries([q["text"] for q in qs])
    pairs = list(zip([c["id"] for c in calls], docs))
    raw = {q["id"]: search_memory(v, pairs, k=k, min_sim=-1.0) for q, v in zip(qs, vecs)}
    kw = {q["id"]: keyword_rank(q["text"], calls, k) for q in qs}
    sem_all = {qid: [h.call_id for h in hs] for qid, hs in raw.items()}
    sweep = []
    for t in thresholds:
        cut = {qid: [h.call_id for h in hs if h.score >= t] for qid, hs in raw.items()}
        sweep.append((t, metrics(cut, qs, k)))
    top1 = {qid: (hs[0].call_id, round(hs[0].score, 3)) if hs else None for qid, hs in raw.items()}
    return {"keyword": metrics(kw, qs, k), "semantic": metrics(sem_all, qs, k), "sweep": sweep, "top1": top1,
            "kw_ranked": kw}


def report(res, qs, calls, a, model) -> str:
    pct = lambda x: f"{x * 100:.1f}%"
    kw, se = res["keyword"], res["semantic"]
    real_n = sum(1 for q in qs if q["gold"])
    lines = [
        "# 챗봇 과거 통화 검색 평가 리포트", "",
        f"- 실행: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 데이터: `{a.data}` (통화 {len(calls)}건, 질문 {real_n}개, 관계없는 질문 {len(qs) - real_n}개)",
        f"- 임베딩: {model}, 상위 k={a.k}", "",
        "## 키워드 vs 의미 검색(하한 없음)", "",
        "| 지표 | 키워드(글자 일치) | 의미 검색 |", "|---|---|---|",
        f"| 적중@1 | {pct(kw['hit1'])} | {pct(se['hit1'])} |",
        f"| 적중@{a.k} | {pct(kw['hitk'])} | {pct(se['hitk'])} |",
        f"| 재현율@{a.k} | {pct(kw['recall'])} | {pct(se['recall'])} |",
        f"| MRR | {kw['mrr']:.3f} | {se['mrr']:.3f} |",
        f"| 관계없는 질문에서 무언가 찾음 | {kw['fp']}/{kw['n_none']} | {se['fp']}/{se['n_none']} (하한 없음) |", "",
        "## 의미 검색 하한별", "",
        f"| 하한 | 적중@{a.k} | 적중@1 | 관계없는 질문 오탐 |", "|---|---|---|---|",
    ]
    for t, m in res["sweep"]:
        lines.append(f"| {t:.2f} | {pct(m['hitk'])} | {pct(m['hit1'])} | {m['fp']}/{m['n_none']} |")
    lines += ["", "## 질문별 1위(의미 검색)", "", "| 질문 | 정답 | 1위(유사도) | 키워드 1위 |", "|---|---|---|---|"]
    for q in qs:
        t1 = res["top1"][q["id"]]
        kw1 = (res["kw_ranked"][q["id"]] or ["-"])[0]
        lines.append(f"| {q['id']} {q['text']} | {', '.join(q['gold']) or '(없음)'} | "
                     f"{t1[0] + f' ({t1[1]})' if t1 else '-'} | {kw1} |")
    lines += ["", "## 해석할 때 주의", "",
              "- 통화와 질문 모두 직접 만든 가짜 데이터다. 질문을 일부러 다른 말로 써서 키워드 검색에 불리하다.",
              "- 통화 30건으로 작다. 실제 통화가 쌓이면 비슷한 통화가 많아져 하한과 k 를 다시 정해야 한다."]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="챗봇 과거 통화 검색 평가")
    ap.add_argument("--data", default=str(ROOT / "call_search_sample.jsonl"))
    ap.add_argument("--out", default=None)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--embed", action="store_true", help="Gemini 임베딩(RAG_EMBED_ENABLED, RAG_EMBED_API_KEY 필요)")
    a = ap.parse_args(argv)
    calls, qs = load(a.data)
    if a.embed:
        emb = get_embedder()
        if emb is None:
            print("RAG_EMBED_ENABLED=true 와 RAG_EMBED_API_KEY 가 필요합니다.", file=sys.stderr)
            return 1
        from .run_eval import PatientEmbedder
        emb, model = PatientEmbedder(emb), f"{emb.model} ({emb.dim}차원)"
    else:
        emb, model = FakeEmbedder(dim=256), "가짜(글자 2-gram, 동작 확인용)"
    res = evaluate(calls, qs, emb, k=a.k)
    text = report(res, qs, calls, a, model)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print("리포트 저장:", a.out)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
