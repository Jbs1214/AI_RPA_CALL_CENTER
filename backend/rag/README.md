# 용어사전 기반 RAG (backend 추가 기능)

STT 결과에 섞인 도메인 용어 오인식(예: 결재선 → "결제선")을 **용어사전에 근거가 있을 때만** 고치고, 검색된 용어의 정의를 넣어 통화의 유형·요지·조치를 분석한다. 조회·분석 전용이다. 통화를 저장하거나 고치지 않고, 기존 API 1~12의 형식도 바꾸지 않았다.

- API: `POST /api/rag/analyze`
- 코드: `app/rag/`, `app/routers/rag.py`
- 데이터·SQL·평가: `rag/` (이 폴더)
- 시험: `tests/test_rag_*.py`

## 구조

```
요청 transcript
  └ service.prepare      NFC 정규화 + mask_text (이후 모든 단계는 마스킹된 글만 쓴다)
  └ retriever.search     [DB 연결 안] 정확 일치 + 자모 trigram 퍼지  → retrieved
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
| `app/rag/service.py` | 처리 흐름 |
| `rag/schema_rag.sql` | 테이블과 색인 |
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
5. 퍼지에서 "맞는 표기 + 덧붙은 글자"(결제자 → 결제)는 후보에서 뺀다.
6. LLM 응답은 다음 조건을 모두 맞춘 항목만 쓴다.
   - `id`가 보낸 구간 번호다.
   - `to`가 그 구간의 후보 용어다.
   - 나머지 항목은 버린다. 실패하면 규칙 결과만 쓴다.

### 5. 개인정보
- 요청 글을 처음에 `mask_text`로 가리고, 이후 검색, LLM, 응답에는 마스킹된 글만 쓴다.
- `corrections[].pos`는 마스킹된 글 기준 위치다.
- 로그에는 건수와 상태만 남긴다(`RAG 분석 mode=... 검색=... 교정=...`).

## 실행

### 1) 테이블과 용어 적재
- 새 DB: `docker compose up`을 하면 `03_schema_rag.sql`이 처음 한 번 실행된다.
- 이미 있는 DB에는 직접 적용한다(여러 번 실행해도 안전하다):

```bash
psql "$DATABASE_URL" -f rag/schema_rag.sql
```

적재는 멱등이다. 다시 돌려도 중복이 생기지 않는다. 내용이 같으면 `updated_at`도 바뀌지 않는다.

```bash
cd backend
python -m app.rag.ingest rag/glossary_seed.csv --dry-run   # 검사만
python -m app.rag.ingest rag/glossary_seed.csv
# docker: docker compose exec api python -m app.rag.ingest rag/glossary_seed.csv
```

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
```

- **입력**: JSONL `{id, gold, stt, category}`
  - `stt == gold`인 행은 대조군이다. 대조군에서 바뀐 곳은 모두 과교정이다.
  - `stt`가 없는 행은 `--synth`로 오류를 만든다. 규칙, 시드, 주입 목록은 리포트에 남는다.
- **지표**
  - CER, WER: 공백·문장부호 정규화 후 코퍼스 편집 거리
  - 핵심 용어 재현율: 정답에 나온 사전 용어가 결과에도 나온 비율
  - 유형 정확도
  - 교정 동작: 대조군 과교정 수, 교정 후 나빠진 행, 퍼지 후보 수, 합성 오류 검색 적중

### 현재 결과(가짜 데이터 24건, 2026-12-02, LLM 없이 규칙만)

| 실행 | CER 전 → 후 | WER 전 → 후 | 용어 재현율 전 → 후 | 대조군 과교정 |
|---|---|---|---|---|
| `--synth dict --seed 42` | 5.49% → 0.58% | 19.14% → 2.00% | 46.34% → 95.12% | 0 |
| `--synth jamo --seed 7` | 6.17% → 2.60% | 16.00% → 8.00% | 43.90% → 69.51% | 0 |

jamo 실행에서 줄어든 오류는 손으로 만든 행(A·B)의 사전 오류를 규칙으로 고친 것이다. 합성 자모 오류(D행)는 퍼지 후보로만 잡히고, LLM이 없으면 고쳐지지 않는다.

임계값별 결과(`--synth jamo`, 시드 1~5, 합성 오류 22개):

| 임계값 | 합성 오류를 맞는 용어로 찾음 | 대조군 퍼지 후보 |
|---|---|---|
| 0.3 | 22/22 | 3 |
| 0.4 | 19~20/22 | 1 |
| 0.5 | 15~18/22 | 0 |
| 0.6 | 6~8/22 | 0 |

- 기본값 0.5에서는 대조군 후보가 0개다. 0.4로 낮추면 찾는 오류가 늘지만 대조군 후보도 생긴다.
- 퍼지 후보는 LLM이 켜져 있을 때만 교정에 쓰인다. 그래서 이 표는 "LLM에게 물어볼 후보를 얼마나 잘 고르는가"를 보여 준다.
- 실제 STT 데이터로 다시 재야 한다.

### LLM을 켠 결과(Groq `openai/gpt-oss-20b`, 2026-12-02, `--synth jamo --seed 7 --llm`)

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

### 해석할 때 주의
- 데이터는 직접 만든 가짜 대화다. 실제 오류 분포를 대표하지 않는다.
- `dict` 합성은 같은 사전에서 오류를 뽑는다. 그래서 규칙 교정 성능이 실제보다 높게 나온다(순환).
- `jamo` 합성(모음 ㅐ↔ㅔ 등, 예사소리↔된소리)이 실제 STT 오류와 닮았다는 근거는 없다(**가정**).
- LLM 결과는 모델 1개(gpt-oss-20b), 가짜 데이터 24건, 실행 3번으로 잰 것이다. 모델이나 프롬프트를 바꾸면 다시 재야 한다.

## 시험

```bash
cd backend
python -X utf8 -m pytest tests/test_rag_*.py -q
```

- DB가 없어도 돈다. DB 의존 시험은 건너뛴다(적재 멱등성, pg_trgm 유사도와 Python 계산 일치, 실제 DB에서 calls 불변).
- DB 시험은 트랜잭션을 되돌리거나 조회만 한다.

로컬 시험용 DB가 필요하면 다음과 같이 띄운다. compose의 db는 포트를 열지 않으므로 따로 띄운다.

```bash
docker run -d --name cc-rag-pg -p 127.0.0.1:5432:5432 -e POSTGRES_DB=callcenter -e POSTGRES_USER=callcenter \
  -e POSTGRES_PASSWORD=<임의 값> postgres:16
for f in schema.sql seed.sql rag/schema_rag.sql; do docker exec -i cc-rag-pg psql -U callcenter -d callcenter < $f; done
# .env (커밋하지 않음): DATABASE_URL=postgresql://callcenter:<임의 값>@localhost:5432/callcenter
python -m app.rag.ingest rag/glossary_seed.csv
```

## 한계와 가정
- 임계값 0.5, 자모 키, 조사·하다 활용 목록은 휴리스틱이다. 가짜 데이터와 관측 7개 용어로만 확인했다.
- 정확 일치는 표기의 공백 위치까지 같아야 한다. 띄어쓰기만 다른 변형은 퍼지로 넘어간다.
  - 예: 표기가 "자녀 연차"면 "자녀연차"는 정확 일치가 아니다.
- 퍼지 후보는 LLM 없이는 고치지 않는다. 규칙 모드에서는 사전에 적힌 오인식만 고쳐진다.
- 검색은 요청마다 표기 목록 전체(현재 216개)를 읽는다. 사전이 수천 개로 커지면 캐시나 정확 일치용 Aho-Corasick이 필요하다.
- 임베딩·벡터 검색은 넣지 않았다. 붙이려면 `Retriever`를 상속해 `_fuzzy_scores`만 새로 구현하면 된다.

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
