"""평가 지표·합성 주입·리포트 시험(DB 없음)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import random

import pytest

from app.rag.glossary import load_csv
from app.rag.retriever import MemoryRetriever
from rag.eval import metrics, run_eval, synth

BASE = pathlib.Path(__file__).resolve().parent.parent
SEED = BASE / "rag" / "glossary_seed.csv"
DATA = BASE / "rag" / "eval" / "sample_eval.jsonl"
TERMS = load_csv(SEED)


def test_levenshtein():
    assert metrics.levenshtein("kitten", "sitting") == 3
    assert metrics.levenshtein("", "abc") == 3
    assert metrics.levenshtein(["a", "b"], ["a", "b"]) == 0


def test_cer_wer_normalize_space_and_punct():
    assert metrics.cer("결재선을 바꿔요.", "결재선을  바꿔요") == 0.0           # 공백·문장부호 차이는 오류가 아니다
    assert metrics.cer("결재선", "결제선") == pytest.approx(1 / 3)
    assert metrics.wer("결재선을 바꿔요", "결제선을 바꿔요") == pytest.approx(1 / 2)
    assert metrics.cer("", "아무거나") == 0.0


def test_term_recall():
    hit, n = metrics.term_recall_counts("결재선과 결재선, API", "결제선과 결재선, API", TERMS)
    assert (hit, n) == (2, 3)
    assert metrics.term_recall_counts("용어 없음", "용어 없음", TERMS) == (0, 0)


def test_synth_dict_reproducible_and_reversible():
    gold = "결재선을 바꾸려면 기안 올릴 때 설정하나요"
    a = synth.inject(gold, TERMS, random.Random(1), "dict", 1.0)
    b = synth.inject(gold, TERMS, random.Random(1), "dict", 1.0)
    assert a == b and a[0] != gold                                       # 같은 시드면 같은 결과
    assert ("결재선", "결제선") in a[1] and ("기안", "기한") in a[1]


def test_synth_rate_zero_and_jamo():
    gold = "세금계산서 발행"
    assert synth.inject(gold, TERMS, random.Random(3), "dict", 0.0) == (gold, [])
    stt, inj = synth.inject(gold, TERMS, random.Random(3), "jamo", 1.0)
    assert len(inj) == 1 and inj[0][0] == "세금계산서" and stt != gold and len(stt) == len(gold)


def test_evaluate_sample_controls_unchanged():
    rows = run_eval.load_rows(DATA)
    res = run_eval.evaluate(rows, TERMS, MemoryRetriever(TERMS, threshold=0.5), synth_mode="dict", seed=42)
    s = run_eval.summarize(res["items"], TERMS)
    assert s["control_n"] >= 5 and s["control_changed"] == 0               # 과교정 없음
    assert s["worse_rows"] == 0
    assert s["cer_fixed"] < s["cer_stt"] and s["recall_fixed"] > s["recall_stt"]
    assert s["cat_after"] is None                                        # LLM 없이는 유형 정확도 N/A
    md = run_eval.report(res, s, {"now": "t", "data": "d", "glossary": "g", "n_terms": len(TERMS), "threshold": 0.5,
                                  "synth": "dict", "seed": 42, "rate": 1.0, "retriever": "메모리", "llm": "안 씀"})
    assert "| CER (낮을수록 좋음) |" in md and "## 합성 주입 기록" in md and "순환" in md


def test_evaluate_category_with_fake_llm():
    rows = [{"id": "x", "gold": "결재선 바꾸고 싶어요", "stt": "결제선 바꾸고 싶어요", "category": "질의"}]

    def fake(system, user):
        if "corrections" in system:
            return {"corrections": []}
        dialog = user.split("[대화]", 1)[1]                              # 참고 용어 부분이 아니라 대화만 본다
        return {"category": "질의" if "결재선" in dialog else "기타 문의", "customer_question": "문의",
                "action_taken": "", "follow_up_needed": False}
    res = run_eval.evaluate(rows, TERMS, MemoryRetriever(TERMS), use_llm=True, llm=fake)
    s = run_eval.summarize(res["items"], TERMS)
    assert (s["cat_before"], s["cat_after"]) == (0.0, 1.0)


def test_sample_data_has_no_real_phone():
    import re
    for r in run_eval.load_rows(DATA):
        for v in (r["gold"], r.get("stt") or ""):
            for m in re.findall(r"01\d-\d{4}-\d{4}", v):
                assert m == "010-1234-5678"                               # 문서 예시와 같은 가짜 번호만


def test_patient_waits_on_429_only():
    from app.rag import llm as llm_mod
    calls, waits = [], []

    def flaky(system, user):
        calls.append(1)
        if len(calls) < 3:
            raise llm_mod.LlmUnavailable("http", 429, 2.0)
        return {"ok": True}
    assert run_eval.patient(flaky, sleep=waits.append)("s", "u") == {"ok": True}
    assert len(calls) == 3 and waits == [2.5, 2.5]                      # Retry-After + 0.5초

    def down(system, user):
        raise llm_mod.LlmUnavailable("http", 500)
    with pytest.raises(llm_mod.LlmUnavailable):                           # 429 가 아니면 기다리지 않는다
        run_eval.patient(down, sleep=waits.append)("s", "u")
    assert len(waits) == 2


def test_failed_analysis_not_counted_as_wrong():
    rows = [{"id": "a", "gold": "결재선 문의", "stt": "결재선 문의", "category": "질의"},
            {"id": "b", "gold": "환불 요청", "stt": "환불 요청", "category": "불만"}]
    from app.rag import llm as llm_mod

    def fake(system, user):
        if "환불" in user.split("[대화]", 1)[-1]:
            raise llm_mod.LlmUnavailable("http", 429)                      # b 는 분석 실패
        return {"category": "질의", "customer_question": "문의", "action_taken": "", "follow_up_needed": False}
    res = run_eval.evaluate(rows, TERMS, MemoryRetriever(TERMS), use_llm=True, llm=fake)
    s = run_eval.summarize(res["items"], TERMS)
    assert s["cat_asked"] == 2 and s["cat_n"] == 1 and s["cat_after"] == 1.0
    assert s["cat_fail_before"] == 1 and s["cat_fail_after"] == 1


def test_synth_does_not_touch_speaker_tags():
    gold = "[상담원] 네 [고객] 상담원 연결이요"
    stt, inj = synth.inject(gold, TERMS, random.Random(1), "dict", 1.0)
    assert stt.startswith("[상담원] 네 [고객] ") and len(inj) == 1      # 내용의 '상담원'만 바뀐다


def test_patient_embedder_retries_429_503_only():
    from app.rag.embedder import EmbedUnavailable, FakeEmbedder
    waits = []

    class Flaky(FakeEmbedder):
        def __init__(self, errors):
            super().__init__(dim=4)
            self.errors = list(errors)

        def embed_queries(self, texts):
            if self.errors:
                raise self.errors.pop(0)
            return super().embed_queries(texts)
    pe = run_eval.PatientEmbedder(Flaky([EmbedUnavailable("http", 429, 1.0), EmbedUnavailable("http", 503)]),
                                  sleep=waits.append)
    assert len(pe.embed_queries(["가나다"])) == 1 and waits == [1.5, 10.5]
    with pytest.raises(EmbedUnavailable):
        run_eval.PatientEmbedder(Flaky([EmbedUnavailable("http", 400)]), sleep=waits.append).embed_queries(["a"])


def test_terms_hit_lexical_vs_semantic():
    from app.rag.embedder import FakeEmbedder, doc_text
    refund = next(t for t in TERMS if t.term == "환불")
    chunk = "낸 돈 다시 받고 싶어요"
    others = {doc_text(t.term, t.definition, t.aliases, t.example): [0, 1, 0] for t in TERMS if t.term != "환불"}
    emb = FakeEmbedder(dim=3, overrides={**others, doc_text(refund.term, refund.definition, refund.aliases,
                                                             refund.example): [1, 0, 0], chunk: [1, 0, 0.1]})
    rows = [{"id": "s", "gold": f"[고객] {chunk}", "stt": f"[고객] {chunk}", "terms": ["환불"]}]
    res = run_eval.evaluate(rows, TERMS, MemoryRetriever(TERMS, embedder=emb), embedder=emb)
    s = run_eval.summarize(res["items"], TERMS)
    assert (s["terms_hit_lex"], s["terms_hit_all"]) == (0.0, 1.0) and s["sem_wrong"] == 0


def test_correction_ok():
    gold = "지금 2단계 결재자가 팀장님으로"
    stt = "지금 부산계 결제자가 팀장님으로"
    i = stt.find("결제자")
    assert metrics.correction_ok(gold, stt, i, i + 3, {"결재자"})
    j = stt.find("부산계")
    assert not metrics.correction_ok(gold, stt, j, i + 3, {"결재자"})       # '부산계 결제자'를 통째로 바꾸면 '2단계'가 지워진다
    g3, s3 = "결재자를 일괄로 바꿀 수", "결제자를 일발로 바꿀 수"
    assert not metrics.correction_ok(g3, s3, 0, 7, {"결재자"})                 # 말을 지운 교정은 틀린 것
    g2, s2 = "담당자가 오늘 중으로", "상담자가 오늘 중으로"
    assert not metrics.correction_ok(g2, s2, 0, 3, {"상담원", "상담사"})      # 정답은 담당자 -> 틀린 교정
    assert metrics.correction_ok("유아이패스에서", "UI-CAS에서", 0, 6, {"uipath", "유아이패스"})   # 별칭도 맞다


def test_summary_fix_accuracy():
    from app.rag.corrector import Correction
    items = [{"gold": "결재선 변경", "stt": "결제선 변경", "fixed": "결재선 변경", "control": False,
              "corrections": [Correction("결제선", "결재선", 1, 0, 3, "rule")], "llm_failed": False,
              "fuzzy": 0, "inj_found": [], "sem_terms": [], "sem_status": "off"},
             {"gold": "상담자 분", "stt": "상담자 분", "fixed": "상담원 분", "control": True,
              "corrections": [Correction("상담자", "상담원", 2, 0, 3, "llm")], "llm_failed": False,
              "fuzzy": 1, "inj_found": [], "sem_terms": [], "sem_status": "off"}]
    s = run_eval.summarize(items, TERMS)
    assert (s["fix_rule_ok"], s["fix_rule_n"], s["fix_llm_ok"], s["fix_llm_n"]) == (1, 1, 0, 1)   # 대조군 교정은 틀림


def test_correction_ok_inside_merged_replace_block():
    # 정렬이 'PT API'와 '에이피아이'를 한 덩어리로 묶어도 '채집 PT'->ChatGPT 는 맞은 교정이다
    stt = "네, 맞습니다 채집 PT API를 연결해서"
    gold = "네, 맞습니다. 챗지피티 에이피아이를 연결해서"
    i = stt.find("채집 PT")
    assert metrics.correction_ok(gold, stt, i, i + 5, {"chatgpt", "챗지피티", "챗gpt"})
