# 용어사전 기반 RAG (backend 추가 기능)

STT 결과에 섞인 도메인 용어 오인식(예: 결재선 → "결제선")을 **용어사전에 근거가 있을 때만** 고치고, 검색된 용어의 정의를 넣어 통화의 유형·요지·조치를 분석한다. 조회·분석 전용이다. 통화를 저장하거나 고치지 않고, 기존 API 1~12의 형식도 바꾸지 않았다.

용어는 두 가지 방법으로 찾는다.
- **어휘 검색**: 정확 일치와 자모 trigram 퍼지(pg_trgm). 교정과 분석에 쓴다.
- **의미 검색**(선택): 임베딩, Gemini + pgvector. 고객이 용어를 직접 말하지 않아도("낸 돈 돌려받고 싶어요" → 환불) 정의를 찾는다. **분석에만 쓰고 교정에는 쓰지 않는다.**

- API: `POST /api/rag/analyze`
- 코드: `app/rag/`, `app/routers/rag.py`
- 데이터·SQL·평가: `rag/` (이 폴더)
- 시험: `tests/test_rag_*.py`

## 구조

```
요청 transcript
  └ service.prepare      NFC 정규화 + mask_text (이후 모든 단계는 마스킹된 글만 쓴다)
  └ semantic_query       [DB 연결 밖, 선택] 고객 발화 조각을 임베딩(Gemini RETRIEVAL_QUERY)
  └ retriever.search     [DB 연결 안] 정확 일치 + 자모 trigram 퍼지 (+ pgvector 코사인 의미 검색) → retrieved
  └ corrector.correct    [DB 연결 밖] 1단계 규칙(정확 일치한 오인식만) + 2단계 LLM(퍼지 후보만, 선택)
  └ analyzer.analyze     [DB 연결 밖] 교정된 글 + 용어 정의 → category, customer_question, action_taken, follow_up_needed
응답 {mode, corrected_transcript, corrections, retrieved, analysis}
```

| 파일 | 역할 |
|---|---|
| `app/rag/text.py` | 정규화, 자모 분해, pg_trgm과 같은 trigram, 조사·하다 활용 판단, 200자 문장 자르기 |
| `app/rag/glossary.py` | CSV 읽기와 검사(표기 충돌, 짧은 오인식 표기 거부, 유형 값) |
| `app/rag/ingest.py` | CSV → DB 적재(멱등) |
| `app/rag/retriever.py` | `Retriever` 인터페이스, `PgTrgmRetriever`(운영), `MemoryRetriever`(DB 없는 시험·평가) |
| `app/rag/corrector.py` | 교정 1·2단계 |
| `app/rag/analyzer.py` | 분석(유형 기준은 ③ `05_GenAI.xaml`에서 옮김) |
| `app/rag/llm.py` | OpenAI 호환 호출(`chat_ai.py`와 같은 방식) |
| `app/rag/embedder.py` | 임베딩(`GeminiEmbedder`, 시험용 `FakeEmbedder`), 대화 조각 나누기, 용어 문서 글 |
| `app/rag/service.py` | 처리 흐름 |
| `rag/schema_rag.sql` | 테이블과 색인 |
| `rag/schema_rag_vector.sql` | 용어 임베딩 테이블(pgvector, 선택) |
| `rag/glossary_seed.csv` | 용어 54개 |
| `rag/eval/` | 평가 도구와 가짜 평가 데이터 |

## 설계 선택과 이유

### 1. 배열 대신 표기 테이블(`glossary_surfaces`)로 검색한다
`glossary_terms`에는 `aliases`, `misrecognitions` 배열을 그대로 둔다(사람이 읽는 원본). 검색은 ingest가 만든 `glossary_surfaces`(표기마다 한 행)에서 한다.
- GIN trgm 색인은 `text[]`에 바로 걸 수 없다.
- 배열을 이어 붙인 보조 컬럼은 어느 표기가 걸렸는지 알 수 없다. 문자열이 길어져 유사도도 낮게 나온다.
- 표기 테이블은 표기마다 점수와 종류(term/alias/misrecognition)를 알 수 있다. `surface_norm UNIQUE`로 한 표기가 두 용어에 걸리는 충돌을 DB가 막는다.

### 2. 퍼지 비교는 "자모로 풀고 공백을 뺀 키"로 한다
pg_trgm은 음절 단위로 trigram을 만들어서 짧은 한국어 단어의 한 글자 오류에 약하다. 로컬 PostgreSQL 16(`en_US.utf8`)에서 측정한 값은 다음과 같다.

| 비교 | similarity |
|---|---|
| `결제선` / `결재선` (음절 그대로) | 0.14 |
| `ㄱㅕㄹㅈㅔㅅㅓㄴ` / `ㄱㅕㄹㅈㅐㅅㅓㄴ` (자모) | 0.50 |

STT 띄어쓰기가 들쭉날쭉해서 공백도 비교 키에서 뺀다("세금 계산써" → 세금계산서). 키는 `text.jamo_key`이고, DB에는 `surface_jamo`로 저장한다.
- **가정**: pg_trgm이 한글 호환 자모를 단어 글자로 본다. 이는 DB locale에 달렸다. ingest가 `show_trgm`으로 확인하고, 아니면 경고를 낸다.

### 3. 오인식 표기의 문맥 문법: `앞 [바꿀 구간] 뒤`
"결제", "기한", "자녀"는 그 자체로 정상 단어다. 그래서 이런 말이 들어간 오인식은 문맥을 붙여서만 넣는다.

| CSV 값 | 일치 조건 | 바뀌는 것 |
|---|---|---|
| `결제선` | "결제선"(+조사) | 전체 → 결재선 |
| `단계 [결제자]` | "단계 결제자" | "결제자"만 → 결재자 |
| `[기한]할 때` | "기한할 때" | "기한"만 → 기안 |

### 4. 과교정을 막는 장치
1. 규칙 교정은 **정확히 일치한 오인식 표기**만 바꾼다. 퍼지 후보는 LLM이 후보 목록 안에서 고를 때만 바뀐다.
2. 정확 일치의 경계 규칙
   - 시작은 어절 경계여야 한다("미결제선" ✗).
   - 끝은 경계, 조사, 하다·되다 활용이어야 한다("결제선금" ✗, "결제선을"·"수정발행하면" ✓).
   - 문맥이 붙은 쪽은 문맥이 조건이다.
3. 긴 표기를 먼저 고르고 겹치는 짧은 표기는 버린다. 정상 용어가 먼저 자리를 차지하면 그 안의 오인식 표기는 바꾸지 않는다.
4. CSV 검사에서 다음을 거부한다.
   - 오인식 표기가 다른 용어의 표준 표기·별칭과 같은 경우
   - 공백 없는 오인식 표기가 3자 미만인 경우
5. 퍼지에서 다음은 후보에서 뺀다.
   - "맞는 표기 + 덧붙은 글자"(결제자 → 결제)
   - "표기의 앞부분"(요금 → 요금표)
   - 화자 표시 `[고객]`, `[상담원]` 안
6. 의미 검색 결과는 교정에 쓰지 않는다.
7. LLM 응답은 다음 조건을 모두 맞춘 항목만 쓴다.
   - `id`가 보낸 구간 번호다.
   - `to`가 그 구간의 후보 용어다.
   - 나머지 항목은 버린다. 실패하면 규칙 결과만 쓴다.

### 5. 개인정보
- 요청 글을 처음에 `mask_text`로 가리고, 이후 검색, LLM, 응답에는 마스킹된 글만 쓴다.
- `corrections[].pos`는 마스킹된 글 기준 위치다.
- 로그에는 건수와 상태만 남긴다(`RAG 분석 mode=... 검색=... 의미검색=ok(1) 교정=...`).
- 임베딩 API에도 마스킹된 고객 발화만 보낸다.
  - **Gemini 무료 티어는 보낸 내용을 Google이 서비스 개선에 쓸 수 있다**(약관 확인 필요, **가정**).
  - 무료 티어에는 가짜 데이터만 보내고, 실제 통화에는 유료 티어나 다른 제공처를 쓴다.

### 6. 의미 검색(임베딩) 설계
- **목적**: 고객이 용어를 직접 말하지 않을 때도 분석기에 맞는 정의를 넣는다. 오인식은 소리가 비슷한 문제라 임베딩으로 고치지 않는다.
- **용어 문서**: "용어: 정의 (다른 이름: 별칭) 예: 예문"을 `RETRIEVAL_DOCUMENT`로 임베딩해 `glossary_embeddings`에 저장한다. 오인식 표기는 넣지 않는다.
- **질문**: 대화 전체가 아니라 `[고객]` 발화를 조각으로 나눠 `RETRIEVAL_QUERY`로 임베딩한다(최대 20조각). 표시가 없으면 문장 단위로 나눈다. 고객이 요구한 내용으로 유형을 정하기 때문이다.
- **차원과 거리**
  - 768차원을 쓴다. pgvector HNSW 색인은 2000차원까지만 지원하고, 768은 Google이 권하는 크기 중 하나다.
  - 거리는 코사인이다. 768차원 벡터는 정규화되어 있지 않다(길이 약 0.58). 코사인은 길이와 상관없다.
- **결과 고르기**
  - 어휘로 이미 걸린 용어는 빼고, 유사도 `RAG_EMBED_MIN_SIM`(0.65) 이상만 `RAG_EMBED_TOP_K`(5)개 남긴다.
  - `retrieved`에 `match_type: "semantic"`, `kind: "definition"`으로 나온다.
- **실패 처리**: 임베딩 실패(429, 503, 키 없음)나 테이블 없음이면 의미 검색만 빼고 응답한다. 상태는 로그 `의미검색=off|ok|failed|not_ready`로 남는다.
- **연결 순서**: 임베딩 호출은 DB 연결을 열기 전에 끝낸다.

## 실행

### 1) 테이블과 용어 적재
- 새 DB: `docker compose up`을 하면 `03_schema_rag.sql`이 처음 한 번 실행된다.
- 이미 있는 DB에는 직접 적용한다(여러 번 실행해도 안전하다):

```bash
psql "$DATABASE_URL" -f rag/schema_rag.sql
psql "$DATABASE_URL" -f rag/schema_rag_vector.sql   # 의미 검색을 쓸 때만(pgvector 필요)
```

- 의미 검색은 DB에 pgvector 확장이 있어야 한다.
- compose의 db 이미지는 `pgvector/pgvector:pg16`이다. 같은 PG16이라 기존 데이터 볼륨을 그대로 쓸 수 있다고 **가정**했다. 운영 DB에서 이미지를 바꾸기 전에 백업(`deploy/backup.*`)을 먼저 한다.

적재는 멱등이다. 다시 돌려도 중복이 생기지 않는다. 내용이 같으면 `updated_at`도 바뀌지 않는다.

```bash
cd backend
python -m app.rag.ingest rag/glossary_seed.csv --dry-run   # 검사만
python -m app.rag.ingest rag/glossary_seed.csv
python -m app.rag.ingest rag/glossary_seed.csv --embed     # + 용어 임베딩(RAG_EMBED_ENABLED, RAG_EMBED_API_KEY 필요)
# docker: docker compose exec api python -m app.rag.ingest rag/glossary_seed.csv --embed
```

- `--embed`는 내용(용어, 정의, 별칭, 예문)과 모델·차원이 바뀐 용어만 다시 임베딩한다.
  - 처음에는 54개를 한 번에 부른다. 다시 돌리면 0개를 부른다.
  - 사용 중지된 용어의 임베딩은 지운다.

- CSV에서 뺀 용어는 지우지 않고 `active=false`로 둔다.
- 검색용 표기는 매번 다시 만든다.

### 2) 설정(`deploy/.env.example`)
| 키 | 기본값 | 설명 |
|---|---|---|
| `RAG_ENABLED` | false | 꺼져 있으면 `/api/rag/*`는 503 `RAG_DISABLED` |
| `RAG_AI_ENABLED` | false | 교정 2단계와 분석에 LLM 사용 |
| `RAG_AI_API_KEY` | (빈 값) | 비밀값. `.env`에만 둔다 |
| `RAG_AI_BASE_URL` | Groq | OpenAI 호환 주소 |
| `RAG_AI_MODEL` | openai/gpt-oss-20b | |
| `RAG_AI_TIMEOUT_SEC` | 15 | |
| `RAG_AI_REASONING_EFFORT` | (빈 값) | 추론 모델(gpt-oss 등)만. `low`면 분석 1회 토큰이 약 1,080 → 860 (아래 참고) |
| `RAG_TOP_K` | 10 | 응답 `retrieved` 개수(교정은 정확 일치 전체를 쓴다) |
| `RAG_SIM_THRESHOLD` | 0.5 | 자모 trigram 유사도 하한(**가정**, 아래 평가 참고) |
| `RAG_MAX_TRANSCRIPT_CHARS` | 20000 | 요청 글 최대 길이 |
| `RAG_EMBED_ENABLED` | false | 의미 검색 사용 |
| `RAG_EMBED_API_KEY` | (빈 값) | Gemini API 키(Google AI Studio). 비밀값, `.env`에만 둔다 |
| `RAG_EMBED_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | |
| `RAG_EMBED_MODEL` | gemini-embedding-001 | 바꾸면 `--embed`로 다시 적재해야 한다 |
| `RAG_EMBED_DIM` | 768 | `schema_rag_vector.sql`의 `vector(768)`과 같아야 한다 |
| `RAG_EMBED_MIN_SIM` | 0.65 | 코사인 유사도 하한(**가정**, 아래 평가 참고) |
| `RAG_EMBED_TOP_K` | 5 | 의미 검색 결과 최대 개수 |
| `RAG_EMBED_TIMEOUT_SEC` | 10 | |
| `RAG_EMBED_MAX_CHUNKS` | 20 | 임베딩할 대화 조각 최대 개수 |

### 3) API
```http
POST /api/rag/analyze
X-API-Key: (API_KEY 가 설정된 때만)
{"transcript": "[고객] 결제선을 바꾸고 싶어요 ...", "use_llm": true}
```
```json
{
  "mode": "rule",
  "corrected_transcript": "[고객] 결재선을 바꾸고 싶어요 ...",
  "corrections": [{"from": "결제선", "to": "결재선", "term_id": 1, "pos": 5, "method": "rule"}],
  "retrieved": [{"term_id": 1, "term": "결재선", "matched_text": "결제선", "match_type": "exact", "score": 1.0, "kind": "misrecognition"}],
  "analysis": null
}
```
- `mode`: 분석을 LLM이 만들었으면 `llm`, 아니면 `rule`이다(LLM 꺼짐·실패 시 `analysis`는 `null`).
- `method`(교정), `kind`(검색), `analysis.needs_review`(유형이 5개 밖이라 '기타 문의'로 바꿨을 때 true)는 요청 명세에 더한 항목이다.
- 의미 검색이 켜져 있으면 `retrieved`에 `{"match_type": "semantic", "kind": "definition", "matched_text": "(고객 발화 조각)", "score": 0.76}` 같은 항목이 더해진다. 응답 키는 같다.

| 오류 | 상태 |
|---|---|
| 빈 글, 길이 초과, transcript 없음 | 422 `VALIDATION_ERROR` |
| API 키 틀림(API_KEY 설정 시) | 401 `INVALID_API_KEY` |
| 기능 꺼짐 | 503 `RAG_DISABLED` |
| 테이블 없음 | 503 `GLOSSARY_NOT_READY` |
| DB 연결 불가 | 503 `DB_UNAVAILABLE`(기존 처리) |

### 4) 분석 규칙(③ 봇과 같다)
- **유형 기준**: 고객이 요구한 핵심 목적 하나로 정한다. 목적이 섞이면 불만 > 교육 내용 > 건의 > 질의 > 기타 문의 순서를 따른다.
- **유형 값 검사**: category가 5개 밖이거나 여러 개면 1회 재시도한다. 그래도 안 되면 `기타 문의`로 하고 `needs_review=true`를 붙인다.
- **형식 오류**: JSON이 아니거나 필수 항목 형식이 틀리면 1회 재시도한다. 그래도 안 되면 `analysis=null`이다. 연결 실패는 재시도하지 않는다.
- **요지·조치**: 줄바꿈을 지우고, 200자를 넘으면 200자 안의 마지막 문장 끝(`.?!`)에서 자른다. 문장 끝이 없으면 200자에서 자른다(FR-S07 해석, **가정**).

## 용어사전 관리

CSV 열: `term, aliases, misrecognitions, definition, related_categories, example, source, active` (배열 칸은 `|`로 나눈다)

- `source=observed` 7개 용어는 ③ 봇 커밋 dc36520(`05_GenAI.xaml`의 Replace 목록)에서 옮겼다. 결재선, 결재자, 기안, 기안자, 잔여 연차, 다온테크, 가람물류. 팀이 만든 시험 음성에서 실제로 나온 오류다.
- 나머지 47개는 `source=assumed`다.
  - 용어 출처: seed.sql, 문서, 요청 목록(환불, 수강 연장, UiPath, ChatGPT, API, RPA 등)
  - 오인식 표기: 발음 변형으로 **추정**했다. 현실성은 검증되지 않았다.
- **실제 오류로 바꾸는 방법**
  1. STT 결과와 정답을 비교해 나온 표기를 해당 행 `misrecognitions`에 넣고 `source=observed`로 바꾼다.
  2. 근거 없는 추정 표기는 뺀다.
  3. `--dry-run`으로 검사한 뒤 적재한다.
- 한 행의 `source`는 용어 단위다. 관측 표기와 추정 표기를 한 행에 섞지 않는다.

## 평가

```bash
cd backend
python -m rag.eval.run_eval --data rag/eval/sample_eval.jsonl --out report.md                       # 손으로 만든 stt만
python -m rag.eval.run_eval --data rag/eval/sample_eval.jsonl --synth dict --seed 42 --out report.md  # stt 없는 행에 사전 오류 주입
python -m rag.eval.run_eval --data rag/eval/sample_eval.jsonl --synth jamo --seed 7 --threshold 0.4   # 사전에 없는 자모 변형
#   --db  : pg_trgm 검색기 사용(기본은 CSV 메모리 검색기, 결과는 같다)
#   --llm : RAG_AI_* 설정이 있으면 교정 2단계와 유형 분류에 LLM 사용(없으면 유형 정확도 N/A)
#   --embed : RAG_EMBED_* 설정이 있으면 의미 검색도 하고 "어휘만"과 비교
```

- **평가 도구의 재시도**: 무료 한도 때문에 429(한도 초과)와 503(일시 장애)은 기다렸다가 다시 부른다(LLM과 임베딩 모두).
- **입력**: JSONL `{id, gold, stt, category, terms}`
  - `terms`는 그 대화에 필요한 사전 용어 정답이고, 선택 항목이다. 의미 검색 적중률을 재는 데 쓴다.
  - `stt == gold`인 행은 대조군이다. 대조군에서 바뀐 곳은 모두 과교정이다.
  - `stt`가 없는 행은 `--synth`로 오류를 만든다. 규칙, 시드, 주입 목록은 리포트에 남는다.
- **지표**
  - CER, WER: 공백·문장부호 정규화 후 코퍼스 편집 거리
  - 핵심 용어 재현율: 정답에 나온 사전 용어가 결과에도 나온 비율
  - 유형 정확도
  - 교정 동작: 대조군 과교정 수, 교정 후 나빠진 행, 퍼지 후보 수, 합성 오류 검색 적중

평가 데이터는 직접 만든 가짜 대화 36건이다.

| 행 | 건수 | 내용 |
|---|---|---|
| A | 8 | 사전 오류(관측 7개 용어 포함) |
| B | 6 | 사전에 없는 변형 |
| C | 5 | 오류 없는 대조군 |
| D | 5 | `stt` 없음(합성용) |
| S | 12 | 용어를 직접 말하지 않는 대화, 정답 용어 있음, 오류 없음 |

### 현재 결과(36건, 2026-12-02, LLM 없이 규칙만)

| 실행 | CER 전 → 후 | WER 전 → 후 | 용어 재현율 전 → 후 | 대조군 과교정 |
|---|---|---|---|---|
| `--synth dict --seed 42` | 3.56% → 0.38% | 10.38% → 1.28% | 32.76% → 93.10% | 0 |
| `--synth jamo --seed 7` | 3.69% → 1.25% | 9.29% → 3.83% | 29.31% → 68.97% | 0 |

jamo 실행에서 줄어든 오류는 손으로 만든 행(A·B)의 사전 오류를 규칙으로 고친 것이다. 합성 자모 오류(D행)는 퍼지 후보로만 잡히고, LLM이 없으면 고쳐지지 않는다.

임계값별 결과(`--synth jamo`, 시드 1~5, 합성 오류 17개):

| 임계값 | 합성 오류를 맞는 용어로 찾음 | 대조군 퍼지 후보 |
|---|---|---|
| 0.3 | 16~17/17 | 12 |
| 0.4 | 14~15/17 | 3 |
| 0.5 | 10~13/17 | 0 |
| 0.6 | 5~8/17 | 0 |

- 기본값 0.5에서는 대조군 후보가 0개다. 0.4로 낮추면 찾는 오류가 늘지만 대조군 후보도 생긴다.
- 퍼지 후보는 LLM이 켜져 있을 때만 교정에 쓰인다. 그래서 이 표는 "LLM에게 물어볼 후보를 얼마나 잘 고르는가"를 보여 준다.
- 실제 STT 데이터로 다시 재야 한다.

### LLM을 켠 결과(Groq `openai/gpt-oss-20b`, 2026-12-02, `--synth jamo --seed 7 --llm`)

이 표는 S행을 넣기 전 데이터 24건과 화자 표시 수정 전 코드로 잰 값이다. 지금 데이터로는 다시 재지 않았다.

| 설정 | CER 전 → 후 | 용어 재현율 전 → 후 | 교정(규칙/LLM) | 유형 정확도 전 → 후 | 대조군 과교정 |
|---|---|---|---|---|---|
| 규칙만(비교용) | 6.17% → 2.60% | 43.90% → 69.51% | 21/0 | N/A | 0 |
| LLM, 기본 추론 | 6.17% → 0.87% | 43.90% → 91.46% | 21/18 | 91.67% → 87.50% | 0 |
| LLM, `reasoning_effort=low` | 6.17% → 0.87% | 43.90% → 91.46% | 21/18 | 95.83% → 91.67% | 0 |
| 같은 설정 다시 실행 | 같음 | 같음 | 21/18 | 95.83% → 95.83% | 0 |

- LLM 교정 2단계는 사전에 없는 변형 18개를 후보 용어 안에서 고쳤다(결재썬→결재선, 가상계쫘→가상계좌 등). 대조군 과교정은 0건이고, 교정 후 나빠진 행도 없었다.
- 유형 정확도는 교정 전후 차이가 1건(4.17%p) 안에서 실행마다 달라졌다. temperature 0이어도 결과가 매번 같지 않다. 늘 틀린 행은 B06 하나다("관리자 가이드 PDF 요청" → 정답 교육 내용, 모델 답 질의).
  - 이 가짜 대화는 유형이 분명해서 교정이 유형 분류에 주는 효과를 보기 어렵다. 유형이 헷갈리는 실제 통화로 다시 재야 한다.
- `low`로 바꿔도 교정 결과는 같았고 유형 정확도는 같거나 나았다. 토큰이 줄어 무료 한도에 덜 걸리므로 `low`를 권한다.
- 무료 키는 분당 토큰 한도가 8,000이다(분석 1회 약 1,000토큰). 평가 중 429가 46~51번 났다.
  - 평가 도구는 Retry-After만큼 기다렸다가 다시 부른다. 한 번 실행하는 데 4~5분 걸린다.
  - API는 기다리지 않고 바로 규칙 모드로 대체한다. 그래서 한도에 걸리면 `mode: "rule"`, `analysis: null`이 돌아온다.
- 유형 분석이 실패한 행은 오답으로 세지 않는다. 리포트의 "유형 분석 실패" 줄에 따로 센다.

### 의미 검색 결과(Gemini `gemini-embedding-001` 768차원, 2026-12-02)

`--embed --llm --db` (36건 중 `stt`가 있는 31건, LLM은 `reasoning_effort=low`):

| 지표 | 어휘만 | 어휘 + 의미 |
|---|---|---|
| 정답 용어 적중률(S행 12건, 정답 용어 13개) | 0% (0/13) | **100% (13/13)** |
| 유형 정확도(교정 후, 양쪽 분석이 모두 성공한 30건) | 96.67% | 96.67% |

- 의미 검색 결과 19개 중 정답 외 용어는 6개였다. 결재자, 계약 갱신, 납기, 보상, 대시보드, API로 대부분 관련 있는 말이다.
- "잘못 건 전화"(S11)는 아무 용어도 잡지 않았다. 최고 점수가 0.607로 하한 0.65보다 낮았다.
- **유형 분류에 대한 효과는 이 데이터로는 보이지 않는다.**
  - S02는 "수강 연장" 정의가 들어가 질의 → 교육 내용으로 맞아졌다.
  - B06은 반대로 교육 내용 → 질의로 틀렸다. B06은 이전 실행에서도 늘 틀리던 행이다.
  - 가짜 대화는 유형이 분명해서 정의가 없어도 거의 맞힌다.
- 교정 결과, 대조군 과교정 0건, 메모리와 DB(pgvector) 검색 결과가 같은 것도 확인했다.

유사도 하한별 결과(같은 임베딩으로 하한만 바꿔 계산, 이 실행은 503으로 1건이 빠져 최대 12/13):

| `RAG_EMBED_MIN_SIM` | 정답 용어 적중 | 정답 외 용어 |
|---|---|---|
| 0.60 | 12/13 | 25 |
| **0.65** | **12/13** | **6** |
| 0.70 | 7/13 | 1 |
| 0.75 | 2/13 | 0 |

- 뜻이 맞는 쌍은 대체로 0.67~0.77, 관계없는 쌍은 0.51~0.61이 나왔다. 0.70만 돼도 정답의 절반 가까이를 놓친다.
- Gemini 무료 키도 429와 503이 난다. API는 이때 의미 검색만 빼고 응답한다.

### 직접 녹음한 음성으로 평가하기(Groq Whisper)

정답이 있는 실제 STT 결과를 얻는 방법이다. 원고를 보고 녹음하면 원고가 정답이 된다.

```bash
cd backend
python -m rag.eval.transcribe --scripts <원고.md> --audio-dir <음성 폴더> --out <결과.jsonl> --dry-run  # 원고·음성 짝 확인
python -m rag.eval.transcribe --scripts <원고.md> --audio-dir <음성 폴더> --out <결과.jsonl>            # STT
python -m rag.eval.run_eval --data <결과.jsonl> --llm --embed
```

- **원고 형식**: `## R01 — 정답 유형: 질의 / 용어: 결재선, 결재자` 아래에 `상담원: …`, `고객: …` 줄을 쓴다.
- **음성 파일**: `R01.wav`처럼 원고 id와 같은 이름으로 둔다(wav, mp3, m4a).
- **보관**: 원고, 음성, 결과는 **저장소 밖**에 둔다. 음성은 커밋하지 않는다. 자체 제작 음성과 가짜 개인정보만 쓴다.
- **STT 호출**: Groq `whisper-large-v3`를 쓰고, 키는 `RAG_AI_API_KEY`를 쓴다.
  - 원래 파일 이름은 보내지 않는다.
  - 429와 503은 기다렸다가 다시 부른다.
  - 이미 변환한 id는 다시 부르지 않는다.
- **정답 비교**: Whisper는 화자를 나누지 않는다. 그래서 정답도 화자 표시 없이 비교한다.
- **숫자**: 원고에 숫자로 적는다. STT가 숫자로 쓰기 때문에 "공일공…"처럼 한글로 적으면 맞게 들어도 오류로 잡힌다.
- **주의**: Whisper와 CLOVA(서비스에서 쓴 STT)는 오류 양상이 다르다. 결과는 "Whisper 기준"으로 읽는다.

### 해석할 때 주의
- 데이터는 직접 만든 가짜 대화다. 실제 오류 분포를 대표하지 않는다.
- `dict` 합성은 같은 사전에서 오류를 뽑는다. 그래서 규칙 교정 성능이 실제보다 높게 나온다(순환).
- `jamo` 합성(모음 ㅐ↔ㅔ 등, 예사소리↔된소리)이 실제 STT 오류와 닮았다는 근거는 없다(**가정**).
- LLM 결과는 모델 1개(gpt-oss-20b), 가짜 데이터 24건, 실행 3번으로 잰 것이다. 모델이나 프롬프트를 바꾸면 다시 재야 한다.
- 의미 검색의 S행은 내가 정답 용어를 정하고 만든 문장이다. 사전 정의와 표현이 비슷해 실제보다 잘 맞을 수 있다.

## 시험

```bash
cd backend
python -X utf8 -m pytest tests/test_rag_*.py -q
```

- DB와 키가 없어도 돈다. 의미 검색은 가짜 임베더(`FakeEmbedder`)로 시험한다.
- DB 의존 시험은 DB가 없으면 건너뛴다.
  - 적재 멱등성
  - pg_trgm 유사도와 Python 계산 일치
  - 실제 DB에서 calls 불변
  - pgvector 결과와 메모리 결과 일치
  - 임베딩 테이블이 없을 때 처리
- DB 시험은 트랜잭션을 되돌리거나 조회만 한다.

로컬 시험용 DB가 필요하면 다음과 같이 띄운다. compose의 db는 포트를 열지 않으므로 따로 띄운다.

```bash
docker run -d --name cc-rag-pgv -p 127.0.0.1:5432:5432 -e POSTGRES_DB=callcenter -e POSTGRES_USER=callcenter \
  -e POSTGRES_PASSWORD=<임의 값> pgvector/pgvector:pg16
for f in schema.sql seed.sql rag/schema_rag.sql rag/schema_rag_vector.sql; do
  docker exec -i cc-rag-pgv psql -U callcenter -d callcenter < $f
done
# .env (커밋하지 않음): DATABASE_URL=postgresql://callcenter:<임의 값>@localhost:5432/callcenter
python -m app.rag.ingest rag/glossary_seed.csv --embed
```

## 한계와 가정
- 임계값 0.5, 자모 키, 조사·하다 활용 목록은 휴리스틱이다. 가짜 데이터와 관측 7개 용어로만 확인했다.
- 정확 일치는 표기의 공백 위치까지 같아야 한다. 띄어쓰기만 다른 변형은 퍼지로 넘어간다.
  - 예: 표기가 "자녀 연차"면 "자녀연차"는 정확 일치가 아니다.
- 퍼지 후보는 LLM 없이는 고치지 않는다. 규칙 모드에서는 사전에 적힌 오인식만 고쳐진다.
- 검색은 요청마다 표기 목록 전체(현재 216개)를 읽는다. 사전이 수천 개로 커지면 캐시나 정확 일치용 Aho-Corasick이 필요하다.
- 의미 검색은 정의 문서 54개에 대한 검색이다. 과거 통화를 찾아 예시로 넣는 RAG는 아직 없다. 통화 데이터가 쌓이면 같은 `Retriever` 구조로 붙일 수 있다.
- 의미 검색 하한 0.65, 768차원, 고객 발화 조각 방식은 가짜 데이터로만 정했다(**가정**).
- Gemini 임베딩은 외부 호출이라 요청마다 시간이 더 걸리고(이 PC에서 고객 발화 2조각 기준 약 0.7초, 5회 측정), 무료 티어 한도에 걸릴 수 있다.

## 기존 저장 흐름에 연결하는 방법(제안, 구현하지 않음)

통화 저장은 두 곳이다. 둘 다 저장 직전에 `logic.prepare_analysis`를 부른다.
- API 1 `POST /api/calls`: `app/routers/calls.py`
- API 11 `PUT /api/calls/{id}/result`: `app/routers/recordings.py`

연결한다면 다음 순서를 권한다.
1. **권장안**: 저장값은 바꾸지 않고 `analysis_json`에 `rag` 키를 덧붙인다(`{"corrections": [...], "retrieved": [...]}`).
   - 웹 상세 화면이나 검토 화면에서 "용어 교정 제안"으로 보여 준다.
   - `analysis_json`은 자유 형식이라 계약 변경이 가장 작다.
2. 교정된 transcript를 저장하는 쪽으로 가려면 저장값 기준이 바뀐다. 먼저 통합본 7장을 고치고 ③·웹 담당과 맞춰야 한다(CLAUDE.md "하지 말 것").
3. 어느 쪽이든 저장 요청이 LLM을 기다리지 않게 한다. 규칙 교정만 동기로 하고, 분석은 따로 돌린다.
