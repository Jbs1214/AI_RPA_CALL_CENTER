"""RAG 용 LLM 호출(OpenAI 호환, 기본 Groq). app/services/chat_ai.py 와 같은 방식이다.
- 마스킹된 글만 보낸다(호출하는 쪽이 책임지고, service.py 가 맨 처음 mask_text 를 한다).
- 키·본문·응답은 로그에 남기지 않는다. 실패하면 예외 이름만 남긴다.
- 꺼져 있거나 연결·HTTP 오류면 LlmUnavailable(status, retry_after 포함), 응답이 JSON 객체가 아니면 None.
- 429(한도 초과)도 기다리지 않고 바로 LlmUnavailable 로 올린다. API 응답을 늦추지 않으려는 것이다(평가 도구는 기다렸다 다시 부른다).
  호출한 쪽은 LlmUnavailable 이면 다시 부르지 않고 규칙 결과로 대체하고, None 이면 1회 재시도할 수 있다.
"""
import json
import logging
import urllib.error
import urllib.request
from typing import Callable, Optional

from .. import config

log = logging.getLogger("rag_llm")

LlmFn = Callable[[str, str], Optional[dict]]


class LlmUnavailable(Exception):
    def __init__(self, reason: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(reason)
        self.status = status                 # HTTP 상태 코드(있을 때만)
        self.retry_after = retry_after       # 429 일 때 서버가 알려 준 대기 초


def _retry_after(headers) -> Optional[float]:
    try:
        return float(headers.get("retry-after")) if headers and headers.get("retry-after") else None
    except (TypeError, ValueError):
        return None


def enabled() -> bool:
    return bool(config.RAG_AI_ENABLED and config.RAG_AI_API_KEY)


def chat_json(system: str, user: str) -> Optional[dict]:
    if not enabled():
        raise LlmUnavailable("disabled")
    payload = {
        "model": config.RAG_AI_MODEL,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if config.RAG_AI_REASONING_EFFORT:
        payload["reasoning_effort"] = config.RAG_AI_REASONING_EFFORT
    req = urllib.request.Request(
        config.RAG_AI_BASE_URL + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + config.RAG_AI_API_KEY,
                 "User-Agent": "callcenter-backend/1.0"},   # 기본값(Python-urllib)은 Groq 앞단에서 403 으로 막힌다
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=config.RAG_AI_TIMEOUT_SEC) as r:
            data = json.loads(r.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        log.warning("RAG LLM 호출 실패: HTTP %s", e.code)
        raise LlmUnavailable("http", e.code, _retry_after(e.headers)) from None
    except Exception as e:
        log.warning("RAG LLM 호출 실패: %s", type(e).__name__)
        raise LlmUnavailable(type(e).__name__) from None
    try:
        obj = json.loads(content)
    except (TypeError, ValueError):
        log.warning("RAG LLM 응답이 JSON 이 아님")
        return None
    return obj if isinstance(obj, dict) else None
