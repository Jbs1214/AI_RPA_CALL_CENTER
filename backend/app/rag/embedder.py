"""임베딩(의미 검색, 선택 기능). 용어 정의를 분석기에 더 넣는 데만 쓰고, 교정에는 쓰지 않는다.

- Embedder: embed_documents(용어 글) / embed_queries(대화 조각). 둘을 나누는 것은 Gemini 가
  문서용(RETRIEVAL_DOCUMENT)과 질문용(RETRIEVAL_QUERY) 작업 유형을 따로 받기 때문이다.
- GeminiEmbedder: Gemini API batchEmbedContents. 마스킹된 글만 보낸다. 키·본문은 로그에 남기지 않는다.
  실패(키 없음, 시간 초과, 429 등)는 EmbedUnavailable 로 올리고, 호출한 쪽은 의미 검색 없이 진행한다.
- FakeEmbedder: 키 없는 시험용. 같은 글이면 같은 벡터(글자 2-gram 해시)를 낸다. 뜻을 이해하지는 못한다.
- query_chunks: 대화를 임베딩할 조각으로 나눈다. [고객] 표시가 있으면 고객 발화만, 없으면 문장 단위.
"""
import hashlib
import json
import logging
import math
import re
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Optional

from .. import config
from .text import hangul_len

log = logging.getLogger("rag_embed")

BATCH = 100                 # Gemini batchEmbedContents 한 번에 보내는 개수(가정: 100 이하)
MAX_CHUNK_CHARS = 500
MIN_CHUNK_CHARS = 4         # 이보다 짧은 조각("네", "감사합니다" 수준)은 임베딩하지 않는다


class EmbedUnavailable(Exception):
    def __init__(self, reason: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after


class Embedder(ABC):
    model: str = ""
    dim: int = 0

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    @abstractmethod
    def embed_queries(self, texts: list[str]) -> list[list[float]]: ...


class GeminiEmbedder(Embedder):
    def __init__(self, api_key: str, model: Optional[str] = None, dim: Optional[int] = None,
                 base_url: Optional[str] = None, timeout: Optional[float] = None):
        self.api_key = api_key
        self.model = model or config.RAG_EMBED_MODEL
        self.dim = dim or config.RAG_EMBED_DIM
        self.base_url = (base_url or config.RAG_EMBED_BASE_URL).rstrip("/")
        self.timeout = timeout or config.RAG_EMBED_TIMEOUT_SEC

    def _call(self, texts: list[str], task: str) -> list[list[float]]:
        out = []
        for i in range(0, len(texts), BATCH):
            part = texts[i:i + BATCH]
            body = {"requests": [{"model": f"models/{self.model}", "content": {"parts": [{"text": t}]},
                                  "taskType": task, "outputDimensionality": self.dim} for t in part]}
            req = urllib.request.Request(
                f"{self.base_url}/models/{self.model}:batchEmbedContents",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key,
                         "User-Agent": "callcenter-backend/1.0"},
                method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    vecs = [e["values"] for e in json.loads(r.read().decode("utf-8"))["embeddings"]]
            except urllib.error.HTTPError as e:
                log.warning("임베딩 호출 실패: HTTP %s", e.code)
                ra = e.headers.get("retry-after") if e.headers else None
                raise EmbedUnavailable("http", e.code, float(ra) if ra and ra.isdigit() else None) from None
            except Exception as e:
                log.warning("임베딩 호출 실패: %s", type(e).__name__)
                raise EmbedUnavailable(type(e).__name__) from None
            if len(vecs) != len(part) or any(len(v) != self.dim for v in vecs):
                log.warning("임베딩 응답 형식이 맞지 않음")
                raise EmbedUnavailable("bad_response")
            out += vecs
        return out

    def embed_documents(self, texts):
        return self._call(texts, "RETRIEVAL_DOCUMENT")

    def embed_queries(self, texts):
        return self._call(texts, "RETRIEVAL_QUERY")


class FakeEmbedder(Embedder):
    """시험용. overrides 에 글 -> 벡터를 넣으면 그 값을 쓴다(뜻이 같은 글을 흉내 낼 때)."""

    def __init__(self, dim: int = 64, overrides: Optional[dict] = None, fail: Optional[Exception] = None):
        self.model, self.dim = "fake", dim
        self.overrides = overrides or {}
        self.fail = fail
        self.calls: list[tuple[str, int]] = []

    def _vec(self, t: str) -> list[float]:
        if t in self.overrides:
            return list(self.overrides[t])
        v = [0.0] * self.dim
        s = re.sub(r"\s+", "", t)
        for i in range(len(s) - 1):
            h = int(hashlib.md5(s[i:i + 2].encode("utf-8")).hexdigest(), 16)
            v[h % self.dim] += 1.0
        return v

    def _run(self, texts, kind):
        self.calls.append((kind, len(texts)))
        if self.fail:
            raise self.fail
        return [self._vec(t) for t in texts]

    def embed_documents(self, texts):
        return self._run(texts, "doc")

    def embed_queries(self, texts):
        return self._run(texts, "query")


def get_embedder() -> Optional[Embedder]:
    if config.RAG_EMBED_ENABLED and config.RAG_EMBED_API_KEY:
        return GeminiEmbedder(config.RAG_EMBED_API_KEY)
    return None


def cosine(a, b) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def doc_text(term: str, definition: str = "", aliases=(), example: str = "") -> str:
    """용어 하나를 임베딩할 글. 오인식 표기는 넣지 않는다(뜻과 관계없는 잡음이다)."""
    s = f"{term}: {definition}".strip()
    if aliases:
        s += f" (다른 이름: {', '.join(aliases)})"
    if example:
        s += f" 예: {example}"
    return s


def to_pgvector(v) -> str:
    """pgvector 입력 글자. SQL 에는 바인딩 값으로 넣고 %s::vector 로 바꾼다."""
    return "[" + ",".join(f"{float(x):.7g}" for x in v) + "]"


def content_hash(model: str, dim: int, text: str) -> str:
    return hashlib.sha256(f"{model}|{dim}|{text}".encode("utf-8")).hexdigest()


_TURN = re.compile(r"\[(고객|상담원)\]")
_SENT = re.compile(r"[^.?!\n]+[.?!]?")


def query_chunks(text: str, max_chunks: Optional[int] = None) -> list[tuple[int, int, str]]:
    """(시작, 끝, 글) 목록. [고객]/[상담원] 표시가 있으면 고객 발화만 쓴다(고객이 요구한 내용으로 유형을 정하므로)."""
    limit = config.RAG_EMBED_MAX_CHUNKS if max_chunks is None else max_chunks
    spans = []
    marks = list(_TURN.finditer(text))
    if marks:
        for i, m in enumerate(marks):
            if m.group(1) != "고객":
                continue
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            spans.append((m.end(), end))
    else:
        spans = [(m.start(), m.end()) for m in _SENT.finditer(text)]
    out = []
    for a, b in spans:
        seg = text[a:b]
        lead = len(seg) - len(seg.lstrip())
        seg = seg.strip()
        if hangul_len(seg) < MIN_CHUNK_CHARS:
            continue
        a += lead
        seg = seg[:MAX_CHUNK_CHARS]
        out.append((a, a + len(seg), seg))
        if len(out) >= limit:
            break
    return out
