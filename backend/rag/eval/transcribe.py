"""녹음 원고(정답) + 음성 -> Groq Whisper STT -> 평가용 JSONL.

    cd backend
    python -m rag.eval.transcribe --scripts <원고.md> --audio-dir <음성 폴더> --out <결과.jsonl> --dry-run  # 짝 확인만
    python -m rag.eval.transcribe --scripts <원고.md> --audio-dir <음성 폴더> --out <결과.jsonl>
    python -m rag.eval.run_eval --data <결과.jsonl> --llm --embed            # 그다음 평가

원고 형식(마크다운):
    ## R01 — 정답 유형: 질의 / 용어: 결재선, 결재자
    상담원: 네, 고객센터입니다.
    고객: 결재선을 바꾸고 싶어요.
- 음성 파일은 원고 id 와 같은 이름(R01.wav, R01.mp3, R01.m4a)으로 둔다.
- 음성·원고·결과는 저장소 밖에 둔다(음성은 커밋 금지). 자체 제작 음성과 가짜 개인정보만 쓴다.
- 결과 행: {id, gold, gold_tagged, stt, category, terms, stt_engine}
  gold 는 화자 표시 없는 발화(Whisper 는 화자를 나누지 않으므로 같은 조건으로 비교), gold_tagged 는 참고용.
- 키는 RAG_AI_API_KEY(Groq)를 쓴다. 로그·화면에는 글 내용 없이 id 와 글자 수만 남긴다.
- 이미 stt 가 있는 id 는 다시 부르지 않는다(중간에 멈춰도 이어서 돈다).

정답이 segments.json 으로 있는 합성 시험 음성(통화음성_샘플)은 --segments-dir 로 읽는다:
    python -m rag.eval.transcribe --segments-dir <폴더> --audio-dir <같은 폴더> --out <결과.jsonl>
  {id, type(정답 유형), segments: [{role: agent|customer, text}]} 를 읽는다. 정답 용어가 없으므로 terms 는 넣지 않는다.
"""
import argparse
import json
import mimetypes
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Optional

from app import config
from app.services.chat_parser import CATEGORIES

AUDIO_EXT = (".wav", ".mp3", ".m4a")
MAX_BYTES = 25 * 1024 * 1024            # Groq 음성 파일 한도(무료 기준, 가정). 넘으면 건너뛴다
_HEAD = re.compile(r"^##\s*(R\d+)\s*[—-]\s*정답 유형:\s*([^/]+?)\s*/\s*용어:\s*(.*)$")
_LINE = re.compile(r"^(상담원|고객)\s*:\s*(.+)$")


class ScriptError(ValueError):
    pass


def parse_scripts(md: str) -> list[dict]:
    rows, cur = [], None
    for n, raw in enumerate(md.splitlines(), 1):
        line = raw.strip()
        m = _HEAD.match(line)
        if m:
            cat = m.group(2).strip()
            if cat not in CATEGORIES:
                raise ScriptError(f"{n}행: 정답 유형은 {', '.join(CATEGORIES)} 중 하나여야 합니다: {cat}")
            terms_raw = re.sub(r"\(.*?\)", "", m.group(3)).strip()
            terms = [] if terms_raw in ("", "없음") else [t.strip() for t in terms_raw.split(",") if t.strip()]
            cur = {"id": m.group(1), "category": cat, "terms": terms, "turns": []}
            rows.append(cur)
            continue
        m = _LINE.match(line)
        if m and cur is not None:
            cur["turns"].append((m.group(1), m.group(2).strip()))
    out, seen = [], set()
    for r in rows:
        if r["id"] in seen:
            raise ScriptError(f"원고 id 가 중복됩니다: {r['id']}")
        seen.add(r["id"])
        if not r["turns"]:
            raise ScriptError(f"{r['id']}: 대화 줄(상담원: / 고객:)이 없습니다.")
        out.append({"id": r["id"], "category": r["category"], "terms": r["terms"],
                    "gold": " ".join(t for _, t in r["turns"]),
                    "gold_tagged": " ".join(f"[{s}] {t}" for s, t in r["turns"])})
    return out


_ROLE = {"agent": "상담원", "customer": "고객"}


def parse_segments(obj: dict) -> dict:
    """합성 시험 음성의 segments.json 한 개 -> 평가 행(terms 없음)."""
    cat = (obj.get("type") or "").strip()
    if cat not in CATEGORIES:
        raise ScriptError(f"{obj.get('id')}: 정답 유형이 5개 밖입니다: {cat}")
    segs = [(_ROLE.get(s.get("role"), s.get("role")), (s.get("text") or "").strip()) for s in obj.get("segments") or []]
    segs = [(r, t) for r, t in segs if t]
    if not obj.get("id") or not segs:
        raise ScriptError(f"{obj.get('id')}: id 나 segments 가 없습니다.")
    row = {"id": obj["id"], "category": cat, "gold": " ".join(t for _, t in segs),
           "gold_tagged": " ".join(f"[{r}] {t}" for r, t in segs)}
    if isinstance(obj.get("terms"), list):              # 정답 용어가 있으면 넘긴다(없으면 용어 지표에서 빠진다)
        row["terms"] = [str(t) for t in obj["terms"]]
    return row


def find_audio(audio_dir: Path, rid: str) -> Optional[Path]:
    for ext in AUDIO_EXT:
        p = audio_dir / f"{rid}{ext}"
        if p.is_file():
            return p
    return None


def multipart(fields: dict, file_field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
                 f"Content-Type: {ctype}\r\n\r\n".encode("utf-8") + data + b"\r\n")
    parts.append(f"--{b}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={b}"


class TranscribeError(Exception):
    def __init__(self, reason, status=None, retry_after=None):
        super().__init__(reason)
        self.status, self.retry_after = status, retry_after


def transcribe(path: Path, model: str, timeout: float = 120.0) -> str:
    # 파일 이름은 서버에 보내지 않는다(id 만 쓴 일반 이름으로 보낸다)
    body, ctype = multipart({"model": model, "language": "ko", "temperature": "0", "response_format": "json"},
                            "file", "audio" + path.suffix.lower(), path.read_bytes())
    req = urllib.request.Request(config.RAG_AI_BASE_URL + "/audio/transcriptions", data=body, method="POST",
                                 headers={"Content-Type": ctype, "Authorization": "Bearer " + config.RAG_AI_API_KEY,
                                          "User-Agent": "callcenter-backend/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))["text"].strip()
    except urllib.error.HTTPError as e:
        ra = e.headers.get("retry-after") if e.headers else None
        raise TranscribeError("http", e.code, float(ra) if ra and ra.replace(".", "", 1).isdigit() else None) from None
    except Exception as e:
        raise TranscribeError(type(e).__name__) from None


def transcribe_patient(path: Path, model: str, tries: int = 6, sleep=time.sleep) -> str:
    for i in range(tries):
        try:
            return transcribe(path, model)
        except TranscribeError as e:
            if e.status not in (429, 503) or i == tries - 1:
                raise
            sleep(min(65.0, (e.retry_after or 10.0) + 0.5))


def load_done(out: Path) -> dict:
    if not out.is_file():
        return {}
    done = {}
    for line in out.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            if r.get("stt"):
                done[r["id"]] = r
    return done


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="녹음 원고 + 음성 -> Groq Whisper -> 평가용 JSONL")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--scripts", help="녹음 원고(마크다운)")
    src.add_argument("--segments-dir", help="정답 segments.json 이 있는 폴더(합성 시험 음성)")
    ap.add_argument("--audio-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default="whisper-large-v3")
    ap.add_argument("--dry-run", action="store_true", help="원고와 음성 짝만 확인하고 STT 는 부르지 않는다")
    a = ap.parse_args(argv)
    try:
        if a.scripts:
            scripts = parse_scripts(Path(a.scripts).read_text(encoding="utf-8"))
        else:
            scripts = [parse_segments(json.loads(p.read_text(encoding="utf-8")))
                       for p in sorted(Path(a.segments_dir).glob("*_segments.json"))]
    except ScriptError as e:
        print(f"원고 형식 오류: {e}", file=sys.stderr)
        return 1
    audio_dir, out = Path(a.audio_dir), Path(a.out)
    done = load_done(out)
    pairs = [(s, find_audio(audio_dir, s["id"])) for s in scripts]
    for s, p in pairs:
        state = "이미 변환됨" if s["id"] in done else ("음성 없음" if p is None else
                                                    ("25MB 초과, 건너뜀" if p.stat().st_size > MAX_BYTES else p.name))
        print(f"{s['id']}: {s['category']}, 용어 {len(s.get('terms') or [])}개, 정답 {len(s['gold'])}자 -> {state}")
    if a.dry_run:
        return 0
    if not config.RAG_AI_API_KEY:
        print("RAG_AI_API_KEY(Groq) 가 필요합니다.", file=sys.stderr)
        return 1
    rows = []
    for s, p in pairs:
        if s["id"] in done:
            rows.append(done[s["id"]])
            continue
        if p is None or p.stat().st_size > MAX_BYTES:
            continue
        try:
            stt = transcribe_patient(p, a.model)
        except TranscribeError as e:
            print(f"{s['id']}: STT 실패({e.status or e})", file=sys.stderr)
            continue
        rows.append({**s, "stt": stt, "stt_engine": f"groq/{a.model}"})
        print(f"{s['id']}: STT {len(stt)}자")
        out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    print(f"저장: {out} ({len(rows)}건)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
