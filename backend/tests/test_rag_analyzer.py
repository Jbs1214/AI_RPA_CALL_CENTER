"""분석기 시험(DB 없음, 가짜 LLM). 유형 5개 밖 값, 재시도, 자르기, 마스킹."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app.rag import analyzer
from app.rag import llm as llm_mod
from app.rag.retriever import MemoryRetriever

SEED = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"
OK = {"category": "질의", "customer_question": "결재선 변경 방법 문의", "action_taken": "메뉴 경로 안내",
      "follow_up_needed": False}


def seq(*responses, calls=None):
    it = iter(responses)

    def f(system, user):
        if calls is not None:
            calls.append(user)
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r
    return f


def test_ok_first_try():
    calls = []
    o = analyzer.analyze("[고객] 결재선 바꾸고 싶어요", llm=seq(OK, calls=calls))
    assert o.reason == "ok" and o.attempts == 1 and len(calls) == 1
    assert o.analysis == {**OK, "needs_review": False}


def test_category_outside_retries_then_other():
    calls = []
    o = analyzer.analyze("대화", llm=seq({**OK, "category": "문의"}, {**OK, "category": "불만, 질의"}, calls=calls))
    assert len(calls) == 2 and analyzer.RETRY_NOTE in calls[1]
    assert o.analysis["category"] == "기타 문의" and o.analysis["needs_review"] is True
    assert o.reason == "category_fallback"


def test_category_fixed_on_retry():
    o = analyzer.analyze("대화", llm=seq({**OK, "category": "교육내용"}, {**OK, "category": "교육 내용"}))
    assert o.analysis["category"] == "교육 내용" and o.attempts == 2 and o.analysis["needs_review"] is False


def test_invalid_json_twice_gives_none():
    o = analyzer.analyze("대화", llm=seq(None, {"category": "질의"}))       # 두 번째도 필수 항목 없음
    assert o.analysis is None and o.reason == "invalid_output"


def test_unavailable_no_retry():
    calls = []
    o = analyzer.analyze("대화", llm=seq(llm_mod.LlmUnavailable("timeout"), OK, calls=calls))
    assert o.analysis is None and o.reason == "unavailable" and len(calls) == 1


def test_disabled(monkeypatch):
    monkeypatch.setattr(llm_mod.config, "RAG_AI_ENABLED", False)
    assert analyzer.analyze("대화").reason == "disabled"
    assert analyzer.analyze("대화", llm=seq(OK), use_llm=False).analysis is None


def test_trim_newline_and_200():
    long = "첫 문장입니다.\n" + "가" * 250
    o = analyzer.analyze("대화", llm=seq({**OK, "customer_question": long, "action_taken": None,
                                         "follow_up_needed": "true"}))
    a = o.analysis
    assert a["customer_question"] == "첫 문장입니다." and a["action_taken"] == "" and a["follow_up_needed"] is True


def test_follow_up_bad_type_is_invalid():
    o = analyzer.analyze("대화", llm=seq({**OK, "follow_up_needed": "maybe"}, {**OK, "follow_up_needed": 1}))
    assert o.analysis is None


def test_output_masked():
    o = analyzer.analyze("대화", llm=seq({**OK, "customer_question": "010-1234-5678 로 회신 요청"}))
    assert o.analysis["customer_question"] == "010-****-5678 로 회신 요청"


def test_prompt_has_definitions_and_masked_dialog():
    t = "[고객] 결재선 바꾸고 싶어요 010-1234-5678"
    r = MemoryRetriever.from_csv(SEED).search(t)
    calls = []
    analyzer.analyze(t, retrieval=r, llm=seq(OK, calls=calls))
    assert "- 결재선: 전자결재 문서가 거쳐 가는 결재자 순서" in calls[0]
    assert "010-****-5678" in calls[0] and "1234" not in calls[0]
    assert "불만 > 교육 내용 > 건의 > 질의 > 기타 문의" in analyzer.SYSTEM
