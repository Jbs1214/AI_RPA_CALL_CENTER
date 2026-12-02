"""설정. 모두 환경변수(.env)에서 읽는다. 비밀키를 코드에 쓰지 않는다."""
import os
from pathlib import Path


def _load_env_file() -> None:
    """작업 폴더의 .env 를 읽어 환경변수에 넣는다(이미 있는 환경변수가 우선)."""
    p = Path(os.environ.get("ENV_FILE", ".env"))
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k, v)


_load_env_file()


def _s(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _b(name: str, default: bool = False) -> bool:
    v = _s(name)
    return default if v == "" else v.lower() in ("1", "true", "yes", "on")


def _n(name: str, default: float) -> float:
    try:
        return float(_s(name) or default)
    except ValueError:
        return default


DATABASE_URL = _s("DATABASE_URL", "postgresql://callcenter:callcenter@localhost:5432/callcenter")
STORAGE_DIR = Path(_s("STORAGE_DIR", "./recordings"))
MAX_UPLOAD_MB = int(_n("MAX_UPLOAD_MB", 100))
# 올릴 수 있는 확장자. 서버가 내용을 확인할 수 있는 wav, mp3, m4a 안에서만 줄일 수 있다
ALLOWED_EXT = ["." + e.strip().lower().lstrip(".") for e in _s("ALLOWED_EXT", "wav,mp3,m4a").split(",") if e.strip()]
CONFIDENCE_THRESHOLD = _n("CONFIDENCE_THRESHOLD", 0.7)
API_KEY = _s("API_KEY")                      # 비어 있으면 키 검사를 하지 않는다
CORS_ORIGINS = [o.strip() for o in (_s("CORS_ORIGINS") or "*").split(",") if o.strip()]

CHAT_AI_ENABLED = _b("CHAT_AI_ENABLED", False)
CHAT_AI_API_KEY = _s("CHAT_AI_API_KEY")
CHAT_AI_BASE_URL = _s("CHAT_AI_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
CHAT_AI_MODEL = _s("CHAT_AI_MODEL", "openai/gpt-oss-20b")   # Groq 무료 모델은 바뀔 수 있다(콘솔에서 확인)
CHAT_AI_TIMEOUT_SEC = _n("CHAT_AI_TIMEOUT_SEC", 8)

ORCH_ENABLED = _b("ORCH_ENABLED", False)
ORCH_BASE_URL = _s("ORCH_BASE_URL").rstrip("/")
ORCH_IDENTITY_URL = _s("ORCH_IDENTITY_URL").rstrip("/")
ORCH_CLIENT_ID = _s("ORCH_CLIENT_ID")
ORCH_CLIENT_SECRET = _s("ORCH_CLIENT_SECRET")
ORCH_SCOPE = _s("ORCH_SCOPE", "OR.Jobs OR.Execution OR.Folders OR.Machines")
ORCH_FOLDER_ID = _s("ORCH_FOLDER_ID")
ORCH_RELEASE_KEY = _s("ORCH_RELEASE_KEY")
ORCH_START_STRATEGY = _s("ORCH_START_STRATEGY", "ModernJobsCount")
ORCH_TIMEOUT_MIN = int(_n("ORCH_TIMEOUT_MIN", 30))
# 봇 PC에서 접속되는 서버 주소. 기본값을 두지 않는다: 비어 있으면 Job 시작이 502로 바로 실패해 설정 누락을 알 수 있다
PUBLIC_BASE_URL = _s("PUBLIC_BASE_URL").rstrip("/")

# 용어사전 기반 RAG(추가 기능, backend/rag/README.md). 꺼져 있으면 /api/rag/* 는 503 이다
RAG_ENABLED = _b("RAG_ENABLED", False)
RAG_AI_ENABLED = _b("RAG_AI_ENABLED", False)          # 퍼지 후보 교정(2단계)과 분석에 LLM 을 쓴다
RAG_AI_API_KEY = _s("RAG_AI_API_KEY")
RAG_AI_BASE_URL = _s("RAG_AI_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
RAG_AI_MODEL = _s("RAG_AI_MODEL", "openai/gpt-oss-20b")
RAG_AI_TIMEOUT_SEC = _n("RAG_AI_TIMEOUT_SEC", 15)
RAG_AI_REASONING_EFFORT = _s("RAG_AI_REASONING_EFFORT")   # 추론 모델(gpt-oss 등)만: low|medium|high. 비우면 보내지 않는다
# LLM 교정 후보의 소리 거리 상한: 바꿀 구간과 용어(표준 표기·별칭)의 음절 수가 같고 자모 편집 거리가 이 값 이하인
# 후보만 LLM 에 보낸다. 2 는 평가 데이터에서 고른 시작값(가정, rag/README.md). 음수면 검사하지 않는다
RAG_AI_MAX_JAMO_EDIT = int(_n("RAG_AI_MAX_JAMO_EDIT", 2))
RAG_TOP_K = int(_n("RAG_TOP_K", 10))
RAG_SIM_THRESHOLD = _n("RAG_SIM_THRESHOLD", 0.5)       # 자모 trigram 유사도. 0.5 는 시작값(가정), 평가로 조정한다
RAG_MAX_TRANSCRIPT_CHARS = int(_n("RAG_MAX_TRANSCRIPT_CHARS", 20000))

# 의미 검색(임베딩, 선택). 용어 정의를 분석기에 더 넣을 때만 쓰고 교정에는 쓰지 않는다. pgvector 와 rag/schema_rag_vector.sql 필요
RAG_EMBED_ENABLED = _b("RAG_EMBED_ENABLED", False)
RAG_EMBED_API_KEY = _s("RAG_EMBED_API_KEY")
RAG_EMBED_BASE_URL = _s("RAG_EMBED_BASE_URL", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
RAG_EMBED_MODEL = _s("RAG_EMBED_MODEL", "gemini-embedding-001")
RAG_EMBED_DIM = int(_n("RAG_EMBED_DIM", 768))           # schema_rag_vector.sql 의 vector(768) 과 같아야 한다
RAG_EMBED_MIN_SIM = _n("RAG_EMBED_MIN_SIM", 0.65)       # 코사인 유사도 하한. 시작값(가정), 평가로 조정한다
RAG_EMBED_TOP_K = int(_n("RAG_EMBED_TOP_K", 5))
RAG_EMBED_TIMEOUT_SEC = _n("RAG_EMBED_TIMEOUT_SEC", 10)
RAG_EMBED_MAX_CHUNKS = int(_n("RAG_EMBED_MAX_CHUNKS", 20))   # 대화를 나눈 조각 중 임베딩할 최대 개수

# 챗봇 과거 통화 검색(RAG, 선택). 임베딩은 RAG_EMBED_*, 답변 생성은 RAG_AI_* 를 쓴다.
# rag/schema_rag_calls.sql 적용과 python -m app.rag.call_index 색인이 필요하다. 꺼져 있으면 챗봇은 예전과 같다
RAG_CHAT_ENABLED = _b("RAG_CHAT_ENABLED", False)
RAG_CHAT_TOP_K = int(_n("RAG_CHAT_TOP_K", 5))            # 찾아서 LLM 에 넣을 통화 수(응답 items 도 최대 이만큼)
RAG_CHAT_MIN_SIM = _n("RAG_CHAT_MIN_SIM", 0.7)          # 질문과 통화 요약의 코사인 유사도 하한(가정). rag/README.md 평가: 정답 0.72 이상, 관계없는 질문 0.69 이하
