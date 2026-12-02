"""녹음 원고 읽기와 Groq Whisper 호출 시험(네트워크·음성 없음)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import io
import json
import urllib.error
import urllib.request

import pytest

from rag.eval import transcribe as T

MD = """# 원고
설명 줄은 무시한다.

## R01 — 정답 유형: 질의 / 용어: 결재선, 결재자
상담원: 네, 고객센터입니다.
고객: 결재선을 바꾸고 싶어요.

## R08 — 정답 유형: 기타 문의 / 용어: 없음
고객: 잘못 걸었네요.

## R05 — 정답 유형: 교육 내용 / 용어: 수강 연장 (일부만 직접 말함)
고객: 강의 기간 늘려 주세요.
"""


def test_parse_scripts():
    rows = T.parse_scripts(MD)
    assert [r["id"] for r in rows] == ["R01", "R08", "R05"]
    r1 = rows[0]
    assert r1["category"] == "질의" and r1["terms"] == ["결재선", "결재자"]
    assert r1["gold"] == "네, 고객센터입니다. 결재선을 바꾸고 싶어요."
    assert r1["gold_tagged"] == "[상담원] 네, 고객센터입니다. [고객] 결재선을 바꾸고 싶어요."
    assert rows[1]["terms"] == [] and rows[2]["terms"] == ["수강 연장"]     # 괄호 메모는 뺀다


def test_parse_scripts_errors():
    with pytest.raises(T.ScriptError):
        T.parse_scripts("## R01 — 정답 유형: 문의 / 용어: 없음\n고객: 가")      # 5개 밖 유형
    with pytest.raises(T.ScriptError):
        T.parse_scripts("## R01 — 정답 유형: 질의 / 용어: 없음\n")              # 대화 없음
    with pytest.raises(T.ScriptError):
        T.parse_scripts("## R01 — 정답 유형: 질의 / 용어: 없음\n고객: 가\n## R01 — 정답 유형: 질의 / 용어: 없음\n고객: 나")


def test_find_audio(tmp_path):
    (tmp_path / "R02.m4a").write_bytes(b"x")
    assert T.find_audio(tmp_path, "R02").name == "R02.m4a"
    assert T.find_audio(tmp_path, "R03") is None


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_transcribe_request(monkeypatch, tmp_path):
    p = tmp_path / "R01.wav"
    p.write_bytes(b"RIFFfake")
    seen = {}

    def fake(req, timeout):
        seen["url"], seen["ctype"], seen["body"] = req.full_url, req.get_header("Content-type"), req.data
        return _Resp(json.dumps({"text": " 결재선을 바꾸고 싶어요 "}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(T.config, "RAG_AI_BASE_URL", "https://api.groq.com/openai/v1")
    assert T.transcribe(p, "whisper-large-v3") == "결재선을 바꾸고 싶어요"
    assert seen["url"] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert seen["ctype"].startswith("multipart/form-data; boundary=")
    body = seen["body"]
    assert b'name="model"\r\n\r\nwhisper-large-v3' in body and b'name="language"\r\n\r\nko' in body
    assert b'filename="audio.wav"' in body and b"R01" not in body                # 원래 파일 이름은 보내지 않는다
    assert b"RIFFfake" in body


def test_transcribe_retries_429(monkeypatch, tmp_path):
    p = tmp_path / "R01.mp3"
    p.write_bytes(b"x")
    calls, waits = [], []

    def fake(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "x", {"retry-after": "3"}, io.BytesIO(b"{}"))
        return _Resp(json.dumps({"text": "됐다"}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert T.transcribe_patient(p, "m", sleep=waits.append) == "됐다" and waits == [3.5]

    def bad(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "x", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(urllib.request, "urlopen", bad)
    with pytest.raises(T.TranscribeError):
        T.transcribe_patient(p, "m", sleep=waits.append)


def test_draft_scripts_if_present():
    # 실제 원고 초안이 이 PC 에 있으면 형식이 맞는지만 본다(저장소에는 없다)
    draft = pathlib.Path.home() / "callcenter-data" / "recording_scripts_draft.md"
    if not draft.is_file():
        pytest.skip("원고 초안 없음")
    rows = T.parse_scripts(draft.read_text(encoding="utf-8"))
    from app.rag.glossary import load_csv
    names = {t.term for t in load_csv(pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv")}
    assert rows and all(set(r["terms"]) <= names for r in rows)


def test_parse_segments():
    obj = {"id": "call01_query", "type": "질의", "segments": [
        {"role": "agent", "text": "안녕하세요."}, {"role": "customer", "text": " 환불 되나요? "}, {"role": "agent", "text": ""}]}
    r = T.parse_segments(obj)
    assert r == {"id": "call01_query", "category": "질의", "gold": "안녕하세요. 환불 되나요?",
                 "gold_tagged": "[상담원] 안녕하세요. [고객] 환불 되나요?"}
    assert "terms" not in r                                                   # 정답 용어가 없으면 용어 지표에서 빠진다
    with pytest.raises(T.ScriptError):
        T.parse_segments({**obj, "type": "문의"})
    assert T.parse_segments({**obj, "terms": ["환불"]})["terms"] == ["환불"]
