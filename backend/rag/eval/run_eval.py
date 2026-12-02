"""RAG 교정 평가. 적용 전(stt)과 적용 후(교정)를 비교한 마크다운 리포트를 만든다.

    cd backend
    python -m rag.eval.run_eval --data rag/eval/sample_eval.jsonl --out <리포트.md>
    python -m rag.eval.run_eval --data ... --synth jamo --seed 7 --rate 0.5   # stt 없는 행에 합성 오류
    python -m rag.eval.run_eval --data ... --db       # DB(pg_trgm) 검색기 사용(기본은 CSV 메모리 검색기)
    python -m rag.eval.run_eval --data ... --llm      # RAG_AI_* 설정이 있으면 교정 2단계·유형 분류에 LLM 사용
    python -m rag.eval.run_eval --data ... --embed    # RAG_EMBED_* 설정이 있으면 의미 검색도(어휘만과 비교)

입력 JSONL 한 줄: {"id": "...", "gold": "정답 대화", "stt": "STT 결과(없으면 합성)", "category": "정답 유형(선택)",
                  "terms": ["이 대화에 필요한 사전 용어", ...](선택)}
stt 가 gold 와 같은 행은 '대조군'(오류 없음)이다. 대조군에서 바뀐 글자는 모두 과교정이다.
terms 가 있는 행으로 용어 검색 적중률(어휘만 vs 어휘+의미)을 잰다. 빈 목록이면 의미 검색 오탐만 센다.
가짜 개인정보로 직접 만든 데이터만 쓴다. 실제 상담·음성은 넣지 않는다.
"""
import argparse
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path

from app import config
from app.rag import analyzer, corrector, service
from app.rag import llm as llm_mod
from app.rag.embedder import Embedder, EmbedUnavailable, get_embedder
from app.rag.glossary import load_csv
from app.rag.retriever import MemoryRetriever, semantic_query
from app.rag.text import normalize

from . import metrics, synth

DEFAULT_GLOSSARY = Path(__file__).resolve().parent.parent / "glossary_seed.csv"


def load_rows(path) -> list[dict]:
    rows = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            r = json.loads(line)
            if not r.get("id") or not r.get("gold"):
                raise ValueError(f"{n}행: id 와 gold 가 필요합니다.")
            rows.append(r)
    return rows


RETRY_STATUS = (429, 503)          # 분당 한도 초과, 일시 장애. 이 둘만 기다렸다 다시 부른다


def patient(fn, max_tries: int = 8, max_wait: float = 65.0, sleep=time.sleep):
    """평가용: 429(분당 한도)·503(일시 장애)이면 서버가 알려 준 만큼(없으면 10초) 기다렸다가 다시 부른다. 다른 오류는 그대로 올린다.
    무료 키는 분당 토큰 한도가 낮아(Groq 8,000) 이렇게 하지 않으면 실패가 오답으로 섞인다."""
    def call(system, user):
        for i in range(max_tries):
            try:
                return fn(system, user)
            except llm_mod.LlmUnavailable as e:
                if e.status not in RETRY_STATUS or i == max_tries - 1:
                    raise
                sleep(min(max_wait, (e.retry_after or 10.0) + 0.5))
    return call


class PatientEmbedder(Embedder):
    """평가용: 임베딩 429·503 은 기다렸다 다시 부른다."""

    def __init__(self, inner: Embedder, max_tries: int = 8, max_wait: float = 65.0, sleep=time.sleep):
        self.inner, self.model, self.dim = inner, inner.model, inner.dim
        self.max_tries, self.max_wait, self.sleep = max_tries, max_wait, sleep

    def _retry(self, fn, texts):
        for i in range(self.max_tries):
            try:
                return fn(texts)
            except EmbedUnavailable as e:
                if e.status not in RETRY_STATUS or i == self.max_tries - 1:
                    raise
                self.sleep(min(self.max_wait, (e.retry_after or 10.0) + 0.5))

    def embed_documents(self, texts):
        return self._retry(self.inner.embed_documents, texts)

    def embed_queries(self, texts):
        return self._retry(self.inner.embed_queries, texts)


def _cat(text, res, llm):
    return (analyzer.analyze(text, res, llm=llm).analysis or {}).get("category")


def evaluate(rows, terms, retriever, *, synth_mode="none", seed=42, rate=1.0, use_llm=False, llm=None,
             embedder=None, analysis=True, verify=True) -> dict:
    rng = random.Random(seed)
    out, injected = [], []
    for r in rows:
        gold = service.prepare(r["gold"])
        if r.get("stt") is not None:
            stt, inj = service.prepare(r["stt"]), None
        elif synth_mode != "none":
            stt, inj = synth.inject(gold, terms, rng, synth_mode, rate)
            injected.append((r["id"], inj))
        else:
            continue
        res_lex = retriever.search(stt)                          # 어휘 검색만
        sq = semantic_query(stt, embedder) if embedder else None
        res = retriever.search(stt, sq) if sq is not None else res_lex   # 어휘 + 의미 검색
        corr = corrector.correct(stt, res, use_llm=use_llm, llm=llm, verify=verify)
        item = {"id": r["id"], "gold": gold, "stt": stt, "fixed": corr.text, "control": stt == gold,
                "corrections": corr.corrections, "llm_failed": corr.llm_failed, "category": r.get("category"),
                "fuzzy": len(res.fuzzy), "injected": inj,
                # 주입한 오류마다 검색 단계에서 맞는 용어로 걸렸는지(정확 또는 퍼지). 임계값 조정에 쓴다
                "inj_found": [any(h.term == src and normalize(new) in normalize(h.matched_text)
                                  for h in res.exact + res.fuzzy) for src, new in (inj or [])],
                "gold_terms": r.get("terms"), "sem_status": res.semantic_status,
                "sem_terms": [h.term for h in res.semantic],
                "ret_lex": {h.term for h in res_lex.top(retriever.top_k)},
                "ret_all": {h.term for h in res.top(retriever.top_k)}}
        if use_llm and analysis and r.get("category"):
            item["cat_before"] = _cat(stt, res_lex, llm)                    # 교정 전, 어휘 검색만
            item["cat_after"] = _cat(corr.text, res, llm)                   # 교정 후, (켜져 있으면) 의미 검색 포함
            if embedder:
                item["cat_after_lex"] = _cat(corr.text, res_lex, llm)       # 교정 후, 의미 검색 없이(효과 비교)
        out.append(item)
    return {"items": out, "injected": injected}


def summarize(items, terms) -> dict:
    """코퍼스 값(행별 분자 합 / 분모 합)과 교정 동작 집계."""
    fns = {"cer": metrics.char_counts, "wer": metrics.word_counts,
           "recall": lambda g, h: metrics.term_recall_counts(g, h, terms)}
    s = {}
    for name, fn in fns.items():
        for key in ("stt", "fixed"):
            pairs = [fn(it["gold"], it[key]) for it in items]
            num, den = sum(p[0] for p in pairs), sum(p[1] for p in pairs)
            s[f"{name}_{key}"] = (num / den) if den else (None if name == "recall" else 0.0)
    asked = [it for it in items if "cat_after" in it]
    # 분석이 실패한 행(LLM 오류, 형식 오류)은 오답으로 세지 않고 따로 센다. 정확도는 전·후 모두 성공한 행으로만 낸다
    cat = [it for it in asked if it["cat_before"] is not None and it["cat_after"] is not None]
    s["cat_asked"], s["cat_n"] = len(asked), len(cat)
    s["cat_fail_before"] = sum(it["cat_before"] is None for it in asked)
    s["cat_fail_after"] = sum(it["cat_after"] is None for it in asked)
    for key in ("before", "after"):
        s[f"cat_{key}"] = (sum(it[f"cat_{key}"] == it["category"] for it in cat) / len(cat)) if cat else None
    ctrl = [it for it in items if it["control"]]
    s["control_n"] = len(ctrl)
    s["control_changed"] = sum(len(it["corrections"]) for it in ctrl)
    s["worse_rows"] = sum(metrics.cer(it["gold"], it["fixed"]) > metrics.cer(it["gold"], it["stt"]) for it in items)
    s["corrections"] = sum(len(it["corrections"]) for it in items)
    s["by_method"] = {m: sum(c.method == m for it in items for c in it["corrections"]) for m in ("rule", "llm")}
    s["llm_failed"] = sum(it["llm_failed"] for it in items)
    # 교정 정확도: 정답과 맞춰 바꾼 자리의 정답이 그 용어(표준·별칭)인지. 대조군에서 바꾼 것은 모두 틀린 것이다
    forms = {t.term: {metrics._compact(t.term)} | {metrics._compact(a) for a in t.aliases} for t in terms}
    for m in ("rule", "llm"):
        n = ok = 0
        for it in items:
            for c in it["corrections"]:
                if c.method != m:
                    continue
                n += 1
                if not it["control"] and metrics.correction_ok(it["gold"], it["stt"], c.pos, c.end,
                                                               forms.get(c.to, {metrics._compact(c.to)})):
                    ok += 1
        s[f"fix_{m}_n"], s[f"fix_{m}_ok"] = n, ok
    s["fuzzy_total"] = sum(it["fuzzy"] for it in items)
    s["fuzzy_control"] = sum(it["fuzzy"] for it in ctrl)
    found = [f for it in items for f in it["inj_found"]]
    s["inj_n"], s["inj_found"] = len(found), sum(found)
    # 용어 검색 적중률: 정답 용어가 검색 결과(top_k)에 들어 있는 비율. 어휘만 vs 어휘+의미
    labeled = [it for it in items if it.get("gold_terms") is not None]
    gold_n = sum(len(it["gold_terms"]) for it in labeled)
    s["terms_rows"], s["terms_n"] = len(labeled), gold_n
    for key in ("lex", "all"):
        hit = sum(sum(t in it[f"ret_{key}"] for t in it["gold_terms"]) for it in labeled)
        s[f"terms_hit_{key}"] = (hit / gold_n) if gold_n else None
    s["sem_hits"] = sum(len(it["sem_terms"]) for it in labeled)
    s["sem_wrong"] = sum(sum(t not in it["gold_terms"] for t in it["sem_terms"]) for it in labeled)
    s["sem_status"] = {k: sum(it["sem_status"] == k for it in items) for k in ("off", "ok", "failed", "not_ready")}
    both = [it for it in asked if "cat_after_lex" in it and it["cat_after"] is not None
            and it["cat_after_lex"] is not None]
    s["cat_sem_n"] = len(both)
    s["cat_after_lex"] = (sum(it["cat_after_lex"] == it["category"] for it in both) / len(both)) if both else None
    s["cat_after_sem"] = (sum(it["cat_after"] == it["category"] for it in both) / len(both)) if both else None
    return s


def _p(v, pct=True):
    if v is None:
        return "N/A"
    return f"{v * 100:.2f}%" if pct else f"{v:.4f}"


def report(result, summary, meta) -> str:
    s = summary
    L = ["# RAG 교정 평가 리포트", "",
         f"- 실행: {meta['now']}", f"- 데이터: `{meta['data']}` (평가 {len(result['items'])}건, 대조군 {s['control_n']}건)",
         f"- 용어사전: `{meta['glossary']}` (용어 {meta['n_terms']}개)",
         f"- 검색기: {meta['retriever']}, 유사도 임계값 {meta['threshold']}",
         f"- 합성 주입: {meta['synth']} (seed {meta['seed']}, rate {meta['rate']})",
         f"- LLM: {meta['llm']}",
         f"- 의미 검색: {meta.get('embed', '안 씀')}", "",
         "## 적용 전후 비교", "",
         "| 지표 | 적용 전 (STT) | 적용 후 (교정) | 변화 |", "|---|---|---|---|"]
    for label, a, b, lower_better in (("CER (낮을수록 좋음)", s["cer_stt"], s["cer_fixed"], True),
                                      ("WER (낮을수록 좋음)", s["wer_stt"], s["wer_fixed"], True),
                                      ("핵심 용어 재현율", s["recall_stt"], s["recall_fixed"], False),
                                      (f"유형 분류 정확도 (전·후 모두 분석된 {s['cat_n']}건)", s["cat_before"],
                                       s["cat_after"], False)):
        diff = "N/A" if a is None or b is None else f"{(b - a) * 100:+.2f}%p"
        L.append(f"| {label} | {_p(a)} | {_p(b)} | {diff} |")
    if s["terms_rows"]:
        L += ["", f"## 용어 검색 (정답 용어가 있는 {s['terms_rows']}건, 정답 용어 {s['terms_n']}개)", "",
              "| 지표 | 어휘만 | 어휘 + 의미 | 변화 |", "|---|---|---|---|"]
        a, b = s["terms_hit_lex"], s["terms_hit_all"]
        diff = "N/A" if a is None or b is None else f"{(b - a) * 100:+.2f}%p"
        L.append(f"| 정답 용어 적중률 | {_p(a)} | {_p(b)} | {diff} |")
        if s["cat_sem_n"]:
            d = f"{(s['cat_after_sem'] - s['cat_after_lex']) * 100:+.2f}%p"
            L.append(f"| 유형 정확도(교정 후, {s['cat_sem_n']}건) | {_p(s['cat_after_lex'])} | {_p(s['cat_after_sem'])} | {d} |")
        L += ["", f"- 의미 검색 결과 {s['sem_hits']}개 중 정답 용어가 아닌 것: {s['sem_wrong']}개",
              "- 의미 검색 상태(행 수): " + ", ".join(f"{k} {v}" for k, v in s["sem_status"].items() if v)]
    L += ["", "## 교정 동작", "",
          f"- 교정 수: {s['corrections']} (규칙 {s['by_method']['rule']}, LLM {s['by_method']['llm']})",
          f"- 대조군(오류 없는 글)에서 바뀐 곳: {s['control_changed']} (0 이어야 한다)",
          f"- 교정 정확도(정답 대조): 규칙 {s['fix_rule_ok']}/{s['fix_rule_n']}, LLM {s['fix_llm_ok']}/{s['fix_llm_n']}",
          f"- 교정 후 CER 이 나빠진 행: {s['worse_rows']}",
          f"- LLM 실패로 규칙만 쓴 행: {s['llm_failed']}",
          f"- 유형 분석 실패(정확도에서 뺌): 적용 전 {s['cat_fail_before']}건, 적용 후 {s['cat_fail_after']}건"
          f" / 분석 요청 {s['cat_asked']}건",
          f"- 퍼지 후보: 전체 {s['fuzzy_total']}개, 대조군 {s['fuzzy_control']}개 (대조군 후보는 LLM 이 켜지면 과교정 위험이 있는 곳)",
          f"- 합성 오류 중 검색 단계에서 맞는 용어로 걸린 것: {s['inj_found']}/{s['inj_n']}"
          + (f" ({s['inj_found'] / s['inj_n'] * 100:.1f}%)" if s['inj_n'] else ""), "",
          "## 행별 결과", "", "| id | 대조군 | CER 전 → 후 | 유형 정답: 전 → 후 | 교정 | 의미 검색 |",
          "|---|---|---|---|---|---|"]
    for it in result["items"]:
        fx = ", ".join(f"{c.from_text}→{c.to}({c.method})" for c in it["corrections"]) or "-"
        cat = "-"
        if "cat_after" in it:
            mark = lambda v: (v or "실패") + ("" if v == it["category"] else " ✗")
            cat = f"{it['category']}: {mark(it['cat_before'])} → {mark(it['cat_after'])}"
            if "cat_after_lex" in it:
                cat += f" (의미 검색 없이 {mark(it['cat_after_lex'])})"
        sem = ", ".join(it["sem_terms"]) or "-"
        if it.get("gold_terms") is not None:
            sem += f" / 정답: {', '.join(it['gold_terms']) or '없음'}"
        L.append(f"| {it['id']} | {'예' if it['control'] else ''} | {_p(metrics.cer(it['gold'], it['stt']))} → "
                 f"{_p(metrics.cer(it['gold'], it['fixed']))} | {cat} | {fx} | {sem} |")
    if result["injected"]:
        L += ["", "## 합성 주입 기록", "", f"규칙: {meta['synth']}, seed {meta['seed']}, rate {meta['rate']}", ""]
        for rid, inj in result["injected"]:
            L.append(f"- {rid}: " + (", ".join(f"{a}→{b}" for a, b in inj) or "주입 없음"))
    L += ["", "## 해석할 때 주의", "",
          "- 데이터는 직접 만든 가짜 대화다. 실제 STT 오류 분포를 대표하지 않는다.",
          "- 합성 dict 모드는 같은 사전에서 오류를 뽑으므로 규칙 교정 성능이 실제보다 높게 나온다(순환).",
          "- 핵심 용어 재현율은 정답에 나온 사전 용어(표준 표기·별칭)가 결과에도 나온 비율이다.", ""]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RAG 교정 평가")
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", help="리포트 경로(없으면 화면에 출력)")
    ap.add_argument("--glossary", default=str(DEFAULT_GLOSSARY))
    ap.add_argument("--synth", choices=["none", "dict", "jamo"], default="none")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--rate", type=float, default=1.0)
    ap.add_argument("--threshold", type=float, default=None)
    ap.add_argument("--db", action="store_true")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--embed", action="store_true", help="의미 검색도 한다(RAG_EMBED_ENABLED, RAG_EMBED_API_KEY 필요)")
    ap.add_argument("--no-analysis", action="store_true", help="LLM 유형 분석을 건너뛰고 교정만 잰다")
    ap.add_argument("--no-verify", action="store_true", help="교정 2단계 확인(heard)을 끈 이전 방식으로 잰다(비교용)")
    a = ap.parse_args(argv)
    terms = load_csv(a.glossary)
    rows = load_rows(a.data)
    use_llm = bool(a.llm and llm_mod.enabled())
    llm_fn = patient(llm_mod.chat_json) if use_llm else None
    th = config.RAG_SIM_THRESHOLD if a.threshold is None else a.threshold
    emb = None
    if a.embed:
        inner = get_embedder()
        if inner is None:
            print("의미 검색을 쓰려면 RAG_EMBED_ENABLED=true 와 RAG_EMBED_API_KEY 가 필요합니다.", file=sys.stderr)
            return 1
        emb = PatientEmbedder(inner)
    try:
        shown = Path(a.glossary).resolve().relative_to(Path.cwd()).as_posix()   # 리포트에 로컬 절대 경로를 남기지 않는다
    except ValueError:
        shown = Path(a.glossary).name
    meta = {"now": datetime.now().astimezone().isoformat(timespec="seconds"), "data": a.data, "glossary": shown,
            "n_terms": len(terms), "threshold": th, "synth": a.synth, "seed": a.seed, "rate": a.rate,
            "llm": (f"사용 ({config.RAG_AI_MODEL}" + (", 확인 단계 끔" if a.no_verify else "") + (f", reasoning_effort={config.RAG_AI_REASONING_EFFORT}"
                                                      if config.RAG_AI_REASONING_EFFORT else "") + ", 429 는 기다렸다 재시도)")
                   if use_llm else "안 씀 (유형 정확도 N/A)",
            "embed": (f"사용 ({emb.model}, {emb.dim}차원, 하한 {config.RAG_EMBED_MIN_SIM}, 상위 {config.RAG_EMBED_TOP_K}개)"
                      if emb else "안 씀")}
    if a.db:
        from app.db import connect
        from app.rag.retriever import PgTrgmRetriever
        with connect() as conn:
            meta["retriever"] = "DB(pg_trgm" + (", pgvector)" if emb else ")")
            result = evaluate(rows, terms, PgTrgmRetriever(conn, threshold=th), synth_mode=a.synth, seed=a.seed,
                              rate=a.rate, use_llm=use_llm, llm=llm_fn, embedder=emb,
                              analysis=not a.no_analysis, verify=not a.no_verify)
    else:
        meta["retriever"] = "메모리(CSV)"
        result = evaluate(rows, terms, MemoryRetriever(terms, embedder=emb, threshold=th), synth_mode=a.synth,
                          seed=a.seed, rate=a.rate, use_llm=use_llm, llm=llm_fn, embedder=emb,
                          analysis=not a.no_analysis, verify=not a.no_verify)
    md = report(result, summarize(result["items"], terms), meta)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
        print(f"리포트 저장: {a.out}")
    else:
        sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
