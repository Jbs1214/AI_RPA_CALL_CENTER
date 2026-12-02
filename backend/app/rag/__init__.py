"""용어사전 기반 RAG(추가 기능). 조회·분석 전용이며 통화 데이터를 저장하거나 고치지 않는다.

- text.py: 정규화, 자모 분해, trigram, 조사, 문장 자르기 (순수 함수)
- glossary.py: 용어사전 CSV 읽기와 검사 (순수 함수)
- ingest.py: CSV -> DB 적재 (python -m app.rag.ingest <csv>)
- retriever.py: 사전 검색 (정확 일치 + 자모 trigram 퍼지)
- corrector.py: 오인식 교정 (규칙 1단계 + 선택 LLM 2단계)
- analyzer.py: 유형·요지·조치·후속조치 분석 (LLM)
- service.py: 위 단계를 묶은 처리 흐름 (API 가 부른다)
"""
