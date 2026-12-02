"""교정기 시험(DB 없음). 과교정 방지, 긴 표기 우선, LLM 응답 검사, LLM 실패 시 규칙 결과로 대체."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app.rag import corrector
from app.rag import llm as llm_mod
from app.rag.glossary import parse_rows
from app.rag.retriever import MemoryRetriever

SEED = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"


def row(term, aliases="", mis=""):
    return {"term": term, "aliases": aliases, "misrecognitions": mis, "definition": "", "related_categories": "",
            "example": "", "source": "assumed", "active": "true"}


R = MemoryRetriever(parse_rows([row("결재선", "", "결제선"), row("결재자", "", "단계 [결제자]|결제자 일괄변경"),
                                row("기안", "", "[기한]할 때"), row("결제"), row("세금계산서", "", "세금 개산서")]),
                    threshold=0.5)


def run(t, **kw):
    return corrector.correct(t, R.search(t), **kw)


def test_rule_basic_and_pos():
    o = run("음 결제선을 바꿔요")
    assert o.text == "음 결재선을 바꿔요"
    assert [c.public() for c in o.corrections] == [
        {"from": "결제선", "to": "결재선", "term_id": 1, "pos": 2, "method": "rule"}]


def test_no_overcorrection_without_dictionary_basis():
    t = "결제 금액이 이상하고 기한이 지났어요. 결제자 정보와 기안서도 확인해 주세요."
    o = run(t)
    assert o.text == t and o.corrections == []           # 정상 단어(결제, 기한)와 문맥 없는 표기는 그대로


def test_context_only_core_changes():
    o = run("2 단계 결제자를 정해요. 기한할 때 첨부")
    assert o.text == "2 단계 결재자를 정해요. 기안할 때 첨부"
    assert [(c.from_text, c.to) for c in o.corrections] == [("결제자", "결재자"), ("기한", "기안")]


def test_context_guards_replace_word_boundary():
    # 앞·뒤 문맥이 있으면 그쪽 어절 경계는 보지 않는다(문맥이 조건이다)
    o = run("2단계 결제자 지정, 기한할 때마다")
    assert o.text == "2단계 결재자 지정, 기안할 때마다"


def test_verb_tail_allowed():
    assert run("결제선하고 결제선했는데 결제선금").text == "결재선하고 결재선했는데 결제선금"


def test_longer_surface_wins():
    # '결제자 일괄변경'(긴 표기, 전체를 바꿈)이 '단계 [결제자]'보다 먼저 선택된다
    o = run("단계 결제자 일괄변경")
    assert len(o.corrections) == 1 and o.corrections[0].from_text == "결제자 일괄변경"
    assert o.text == "단계 결재자"


def test_rule_only_when_llm_disabled(monkeypatch):
    monkeypatch.setattr(llm_mod.config, "RAG_AI_ENABLED", False)
    o = run("결제선과 세금 게산서 문의")
    assert o.text == "결재선과 세금 게산서 문의"                     # 퍼지 후보는 규칙 단계에서 바꾸지 않는다
    assert o.llm_used is False and o.llm_failed is False


def _fake(resp=None, exc=None, seen=None):
    def f(system, user):
        if seen is not None:
            seen.append(user)
        if exc:
            raise exc
        return resp
    return f


def test_llm_applies_only_whitelisted():
    t = "결제선과 세금 게산서 문의"
    seen = []
    o = run(t, llm=_fake({"corrections": [{"id": 1, "to": "세금계산서"}]}, seen=seen))
    assert o.text == "결재선과 세금계산서 문의" and o.llm_used
    assert [c.method for c in o.corrections] == ["rule", "llm"]
    assert "후보: 세금계산서" in seen[0]


def test_llm_bad_values_dropped():
    t = "결제선과 세금 게산서 문의"
    bad = {"corrections": [{"id": 1, "to": "전혀 다른 말"}, {"id": 9, "to": "세금계산서"}, {"id": True, "to": "세금계산서"},
                           {"id": 1, "to": None}, "x"]}
    o = run(t, llm=_fake(bad))
    assert o.text == "결재선과 세금 게산서 문의" and o.llm_used        # 후보 밖·범위 밖 값은 버린다


def test_llm_failure_falls_back_to_rule():
    t = "결제선과 세금 게산서 문의"
    for f in (_fake(exc=llm_mod.LlmUnavailable("timeout")), _fake(exc=RuntimeError("x")), _fake(None),
              _fake({"wrong": 1})):
        o = run(t, llm=f)
        assert o.text == "결재선과 세금 게산서 문의" and o.llm_failed and not o.llm_used


def test_llm_not_called_without_fuzzy_or_flag():
    seen = []
    run("결제선 문의", llm=_fake({"corrections": []}, seen=seen))           # 퍼지 후보 없음
    run("세금 게산서", use_llm=False, llm=_fake({"corrections": []}, seen=seen))
    assert seen == []


def test_llm_receives_masked_text_only():
    seen = []
    t = "세금 게산서 문의 010-1234-5678"
    run(t, llm=_fake({"corrections": []}, seen=seen))
    assert "010-****-5678" in seen[0] and "1234" not in seen[0]   # 문맥 창 안의 전화번호도 가려서 보낸다


def test_seed_observed_list_roundtrip():
    # 커밋 dc36520 의 Replace 목록과 같은 결과가 나와야 한다
    t = "결제선 수정, 2 단계 결제자, 결제자 일괄 지정, 기한 올릴 때, 기한할 때, 기한자가 회수, 자녀 연차, 다운테크, 가란 물류"
    o = corrector.correct(t, MemoryRetriever.from_csv(SEED).search(t), use_llm=False)
    assert o.text == "결재선 수정, 2 단계 결재자, 결재자 일괄 지정, 기안 올릴 때, 기안할 때, 기안자가 회수, 잔여 연차, 다온테크, 가람물류"


def test_llm_http_error_carries_status_only(monkeypatch, caplog):
    import io, urllib.error, urllib.request
    monkeypatch.setattr(llm_mod.config, "RAG_AI_ENABLED", True)
    monkeypatch.setattr(llm_mod.config, "RAG_AI_API_KEY", "test-key-should-not-be-logged")

    def boom(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"retry-after": "7"}, io.BytesIO(b"{}"))
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    try:
        llm_mod.chat_json("s", "대화 원문")
        raise AssertionError("예외가 나야 한다")
    except llm_mod.LlmUnavailable as e:
        assert (e.status, e.retry_after) == (429, 7.0)
    logs = " ".join(r.getMessage() for r in caplog.records)
    assert "429" in logs and "test-key" not in logs and "대화 원문" not in logs
