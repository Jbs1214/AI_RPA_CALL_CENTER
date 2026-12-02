"""RAG 문자열 도구 시험(DB 없음)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app.rag import text


def test_jamo_decompose():
    assert text.to_jamo("결재선") == "ㄱㅕㄹㅈㅐㅅㅓㄴ"
    assert text.to_jamo("API 키") == "API ㅋㅣ"                     # 한글이 아닌 글자는 그대로


def test_trigrams_match_pg_rule():
    # pg_trgm: 단어마다 앞 공백 2개, 뒤 공백 1개
    assert text.trigrams("ab") == {"  a", " ab", "ab "}
    assert text.trigrams("a-b") == {"  a", " a ", "  b", " b "}      # 문장부호는 단어를 나눈다


def test_jamo_similarity_beats_syllable_for_one_char_error():
    syl = text.similarity("결제선", "결재선")
    jam = text.jamo_similarity("결제선", "결재선")
    assert syl < 0.2 and jam >= 0.5                               # 음절 trigram 은 한 글자 오류에 약하다
    assert text.jamo_similarity("결재선", "결재선") == 1.0
    assert text.jamo_similarity("결재선", "환불") < 0.2


def test_normalize():
    assert text.normalize("  UiPath \n 설치 ") == "uipath 설치"


def test_josa():
    assert text.rest_is_josa("") and text.rest_is_josa("을") and text.rest_is_josa("에서는")
    assert text.rest_is_josa("이에요")
    assert not text.rest_is_josa("금")                             # '결제선금' 같은 다른 단어
    assert text.rest_is_josa("하면") and text.rest_is_josa("됐는데")    # 명사 + 하다/되다 활용
    assert not text.rest_is_josa("자금")
    assert text.strip_josa("결재선을") == "결재선"
    assert text.strip_josa("키를") == "키를"                        # 남는 글자가 2자 미만이면 떼지 않는다


def test_trim_sentence():
    assert text.trim_sentence(None) is None
    assert text.trim_sentence(" 가\n나  다 ") == "가 나 다"            # 줄바꿈·연속 공백 제거
    s = "첫 문장입니다. " + "가" * 195 + ". 끝"
    out = text.trim_sentence(s, 200)
    assert out == "첫 문장입니다." and len(out) <= 200            # 200자 안의 마지막 문장 끝에서 자른다
    s2 = "가" * 250                                               # 문장 끝이 없으면 200자에서 자른다
    assert text.trim_sentence(s2) == "가" * 200
    s3 = "가" * 150 + "? " + "나" * 100
    assert text.trim_sentence(s3) == "가" * 150 + "?"


def test_sound_close():
    from app.rag.text import sound_close
    assert sound_close("결제자", "결재자", 2) and sound_close("인증시", "인증 키", 2)
    assert sound_close("교육자료", "교육 자료", 2)                     # 띄어쓰기만 다르다
    assert not sound_close("청구", "청구서", 2)                        # 글자를 덧붙이는 것은 오인식이 아니다
    assert not sound_close("교육 자격", "교육 자료", 2)                # 자모 3개 차이
    assert not sound_close("상담자", "상담원", 2)
    assert sound_close("상담자", "상담원", 3) and sound_close("청구", "청구서", -1)   # 상한 조절, 음수면 검사 안 함
