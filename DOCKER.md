# Docker 기반 RAG 구성

채팅 UI에 사내 문서 검색(RAG)을 붙인 구성입니다. Ollama는 호스트에서 그대로 두고,
나머지 구성 요소를 컨테이너로 올립니다.

```
        브라우저 ── chat :3000 ──┬── Ollama :11434 (호스트, GPU)
                                 ├── embedding :8001  (BGE-M3, 질문 → 벡터)
                                 ├── qdrant :6333     (전문 지식 벡터 DB, Top-K 검색)
                                 ├── postgres :5433   (사용자·대화이력·문서·권한)
                                 └── searxng :8088    (사내 자료에 없을 때 웹 검색)

        data/inbox/*.pdf|hwp|docx ── ingest ── 추출·분할·벡터화 ──▶ qdrant + postgres
```

| 서비스 | 호스트 포트 | 설명 |
| --- | --- | --- |
| chat | 3000 | 기존 `server.py` + `rag.py` |
| embedding | 8001 | BGE-M3 dense(1024)+sparse |
| qdrant | 6333 / 6334 | 벡터 DB |
| postgres | **5433** → 5432 | 5432는 다른 컨테이너가 사용 중이라 5433으로 노출 |
| ingest | - | 문서 관리 API(:8002) + 배치 수집 |
| searxng | 8088 | 웹 검색 (자체 호스팅) |

## 처음 실행

```powershell
copy .env.example .env     # POSTGRES_PASSWORD 등을 수정
docker compose up -d --build
```

임베딩 컨테이너는 최초 기동 시 BGE-M3 가중치(약 2.2GB)를 내려받아 `hf-cache` 볼륨에 보관합니다.
완료되면 `docker compose ps`에서 `embedding`이 `healthy`가 됩니다.

```powershell
curl http://localhost:8001/health
```

## 문서 수집

### 화면에서 올리기 (권장)

http://localhost:3000/docs — 채팅 사이드바의 **문서 관리** 링크로도 갑니다.

- 드래그&드롭 또는 파일 선택으로 업로드하면 바로 색인이 시작됩니다.
- 상태(대기 중 · 처리 중 · 색인 완료 · 실패)와 청크 수가 2초마다 갱신됩니다.
- 실패한 문서는 오류 메시지와 함께 **다시 시도** 버튼이 나옵니다.
- **삭제**는 Qdrant 벡터, PostgreSQL 기록, 원본 파일을 함께 지웁니다.

업로드 API는 `ingest` 컨테이너(:8002)가 처리하고, 채팅 서버가 `/api/documents`로 프록시합니다.
파일당 기본 상한은 50MB이며 `.env`의 `UPLOAD_MAX_BYTES`로 조정합니다.

### 폴더에 넣고 일괄 수집

많은 양을 한 번에 넣을 때는 `data/inbox/`에 복사한 뒤 CLI를 씁니다.

```powershell
docker compose run --rm ingest python pipeline.py init      # 최초 1회: 컬렉션 생성
docker compose run --rm ingest python pipeline.py ingest
docker compose run --rm ingest python pipeline.py status
docker compose run --rm ingest python pipeline.py delete <문서ID>
```

- 지원 형식: PDF · HWP · HWPX · DOCX · PPTX · XLSX · TXT · MD
- 같은 내용(SHA-256 동일)은 다시 수집하지 않습니다.
- 추출 실패 건은 `documents.status = 'failed'`와 `error`에 기록되고 나머지는 계속 진행합니다.
- 파일 크기에 비해 추출된 글자가 너무 적으면 색인은 하되 화면에 경고를 표시합니다.

### 형식별 추출 방식

| 형식 | 가져오는 내용 |
| --- | --- |
| PDF | 텍스트 레이어. 글자가 거의 없는 페이지는 OCR로 다시 읽습니다 |
| PPTX | 슬라이드별 도형·그룹·표 텍스트와 발표자 노트 |
| XLSX | 시트별 행을 `셀 \| 셀` 형태로. 수식은 계산된 값 기준 |
| DOCX | 문단과 표 |
| HWP | OLE BodyText 레코드 직접 파싱 |
| HWPX | ZIP 안의 section XML |

## OCR (PaddleOCR)

스캔 PDF나 PPT를 이미지로 내보낸 PDF처럼 글자가 그림에 박힌 문서를 위해
PaddleOCR 한국어 모델을 씁니다. 페이지 단위로 판단해서, 텍스트가
`OCR_MIN_CHARS_PER_PAGE`(기본 80자)에 못 미치는 페이지만 렌더링해 인식합니다.
텍스트가 제대로 들어 있는 문서는 OCR을 거치지 않으므로 느려지지 않습니다.

최초 1회 인식 모델(약 20MB)을 내려받아 `paddle-cache` 볼륨에 보관합니다.

| 환경 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `OCR_ENABLED` | 1 | 0으로 끄면 텍스트 레이어만 사용 |
| `OCR_LANG` | korean | 인식 언어 |
| `OCR_MIN_CHARS_PER_PAGE` | 80 | 이 글자 수 미만인 페이지만 OCR |
| `OCR_MAX_PAGES` | 80 | 한 문서에서 OCR할 최대 페이지 수 |
| `OCR_MIN_CONFIDENCE` | 0.5 | 이 신뢰도 미만 인식 결과는 버림 |
| `OCR_USE_ANGLE_CLS` | 0 | 회전 보정. 켜면 짧은 한글 단어를 뒤집어 오인식하므로, 90/180도 돌아간 스캔본이 들어올 때만 1로 |

OCR은 CPU로 돌아갑니다. A4 한 페이지에 5~6초 정도 걸리므로 분량이 많으면 시간이 걸립니다.

인식 결과는 검출 박스를 세로 위치로 묶어 한 줄로 이어 붙입니다. 박스 단위로 두면
단어가 토막 나 검색 품질이 떨어집니다.

## 검색 동작

질문은 먼저 dense 코사인 유사도로 걸러집니다(`RAG_MIN_SCORE`, 기본 0.45).
임계값을 넘는 문서가 없으면 참고자료 없이 일반 답변을 하고, 넘으면 dense+sparse
하이브리드(RRF)로 상위 K개를 골라 프롬프트에 넣습니다.

측정값 기준으로 관련 질문은 0.46~0.65, 무관한 질문은 0.24~0.40에 분포합니다.
문서가 늘어난 뒤 엉뚱한 자료가 붙으면 임계값을 올리고, 있는 내용을 못 찾으면 낮추세요.

## 웹 검색 대체 (SearXNG)

사내 문서에서 근거를 찾지 못하면 웹 검색으로 넘어갑니다.

```
질문 -> Qdrant 검색 -+- 점수 >= 0.45 -> 사내 문서로 답변 [1][2]
                     +- 미만         -> SearXNG 검색 -> 상위 3건 본문 추출 -> 답변 (+출처 링크)
```

- 검색은 자체 호스팅 SearXNG가 담당하므로 API 키나 외부 계정이 필요 없습니다.
  다만 검색어 자체는 SearXNG가 구글·빙 등 상위 엔진으로 전달합니다.
  사내 질문이 외부로 나가면 안 되는 환경이라면 `WEB_SEARCH_ENABLED=0`으로 끄세요.
- 검색 결과 페이지를 직접 받아 trafilatura로 본문만 추출합니다. 메뉴·광고·푸터를
  걸러내지 않으면 모델이 엉뚱한 텍스트를 근거로 삼습니다.
- 받아오지 못한 페이지는 검색 요약문으로 대체하고, 한 곳이 막혀도 나머지로 답합니다.
- 답변 첫 줄에 "사내 자료가 아닌 웹 검색 결과입니다."를 붙이고 출처에 링크를 답니다.
- 검색 결과는 색인하지 않습니다. 반복해서 쓸 내용이라면 문서로 올리세요.

| 환경 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `WEB_SEARCH_ENABLED` | 1 | 0이면 웹 검색 없이 "확인된 자료가 없습니다"로 답합니다 |
| `WEB_TOP_K` | 5 | 본문까지 읽을 결과 수 |
| `WEB_CANDIDATES` | 10 | 본문 추출을 시도할 후보 수 |
| `WEB_MAX_CHARS` | 6000 | 페이지당 본문 길이 상한 |
| `SEARXNG_PORT` | 8088 | 검색 결과를 눈으로 확인할 때 쓰는 포트 |
| `WEB_SITE_MODE` | priority | priority(우선 노출) 또는 only(그 사이트만) |
| `WEB_SITE_FALLBACK` | 1 | only 모드에서 목록에 걸린 결과가 없을 때 다른 사이트를 쓸지 |

### 우선순위 사이트

`infra/web/sites.txt`에 도메인을 한 줄에 하나씩 적습니다. 위에 적을수록 먼저
노출되고, 서브도메인은 자동으로 포함됩니다(`nrf.re.kr`을 적으면
`webzine.nrf.re.kr`도 해당). 고친 뒤에는 `docker compose restart ingest`만 하면
됩니다. 환경 변수 `WEB_PRIORITY_SITES`에 쉼표로 적으면 파일보다 우선합니다.

두 가지 모드가 있습니다.

- **priority (기본)**: 목록에 걸린 결과를 앞으로 올리고, 나머지도 뒤에 남깁니다.
  "한국연구재단 연구비 정산 기한"을 검색하면 `nrf.re.kr`과 `law.go.kr`이
  1·2위로 올라오고, "파이썬 리스트와 튜플 차이"처럼 목록과 무관한 질문은
  원래 검색 순위를 그대로 씁니다.
- **only**: 목록에 있는 사이트만 씁니다. 사내 규정처럼 출처를 통제해야 할 때
  적합하지만, 일반 질문은 답을 찾지 못합니다(위 파이썬 질문은 0건).
  `WEB_SITE_FALLBACK=1`이면 목록에서 아무것도 안 걸렸을 때만 다른 사이트를 씁니다.

검색 응답은 체감 20~25초입니다(검색 3초 + 본문 수신 + 모델 생성).

### 검색 엔진

SearXNG 기본 설정은 general 범주에 duckduckgo와 google cse만 켜 둡니다. 이 둘이
CAPTCHA나 요청 제한에 걸리면 reddit 같은 특수 엔진 결과만 남아 답변 품질이
무너집니다. `infra/searxng/settings.yml`에서 bing, brave, qwant, yahoo, naver,
wikipedia를 함께 켜 두었습니다. 상태는 아래로 확인합니다.

```powershell
curl "http://localhost:8088/search?q=test&format=json" | ConvertFrom-Json |
  Select-Object -ExpandProperty unresponsive_engines
```

### 답변이 빈약할 때 확인할 것

1. **본문을 실제로 받았는지.** 검색 요약문은 100자 안팎이라 그것만 모이면
   모델이 답할 거리가 없습니다. reddit 등은 봇을 막아 본문이 비어 옵니다.
   본문을 받아낸 결과를 먼저 쓰고, 추출 길이가 `WEB_MIN_BODY_CHARS`(250자)에
   못 미치면 받지 못한 것으로 처리합니다.
2. **언어 설정.** `ko`로 묶으면 영어권 자료가 통째로 빠집니다. 기본값은 `auto`.
3. **질문 말끝.** "비교해줘", "알려줘" 같은 지시는 검색 키워드가 아니라서
   떼어낸 뒤 검색합니다.
4. **같은 사이트 중복.** 한 도메인당 한 건만 씁니다. 관점이 좁아지는 것을 막습니다.

| 환경 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `WEB_LANGUAGE` | auto | ko로 두면 영어 자료가 빠집니다 |
| `WEB_MIN_BODY_CHARS` | 250 | 이보다 짧으면 본문 추출 실패로 간주 |

긴 자료를 넣으면 소형 모델이 앞쪽 지시를 놓치고 영어로 답하는 일이 있어,
핵심 지시를 자료 뒤에 한 번 더 넣습니다.

## 동작 확인

```powershell
docker compose logs -f chat
```

브라우저에서 http://localhost:3000 접속 후 수집한 문서 내용을 질문하면,
`rag.py`가 dense+sparse 하이브리드 검색(RRF)으로 Top-K를 찾아 시스템 프롬프트에 넣고,
답변 스트림 앞에 `{"sources": [...]}` 이벤트로 근거 목록을 내려보냅니다.

RAG를 끄려면 `.env`에 `RAG_ENABLED=0`을 설정합니다.

## GPU로 임베딩 실행

```powershell
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build embedding
```

CUDA 휠을 받아 이미지가 수 GB 커집니다. RTX 4060(8GB) 기준으로 qwen3:4b와 동시 적재가 가능합니다.

## 데이터베이스 접속

```powershell
docker compose exec postgres psql -U qwen -d qwen
```

주요 테이블: `users`, `groups`, `user_groups`, `conversations`, `messages`,
`documents`, `document_chunks`, `document_permissions`.
벡터 본체는 Qdrant에, 원문 청크와 메타데이터는 PostgreSQL에 두고 `point_id`로 연결합니다.

## 정리

```powershell
docker compose down              # 컨테이너만 제거
docker compose down -v           # 볼륨(DB·벡터·모델 캐시)까지 삭제
```

## 응답 속도

측정값 (RTX 4060, qwen3:4b-instruct)

| 단계 | 시간 |
| --- | --- |
| 임베딩(BGE-M3, CPU) | 0.16~0.22초 |
| Qdrant 검색 2회 | 0.2~0.5초 |
| 모델 생성 | 75 tok/s |
| **사내 문서 답변 (전체)** | **2~5초** (첫 글자 0.8~2초) |
| **웹 검색 답변 (전체)** | **15~20초** (검색·본문 수신이 대부분) |

속도를 좌우하는 것은 모델 선택입니다.

- **추론형 모델(`qwen3:4b`)을 쓰면 답변마다 20~45초가 걸립니다.** 버려질 추론
  토큰을 1,400~2,300개 먼저 생성하기 때문입니다. `/no_think`나 `think:false`로
  막히지 않습니다. `think:false`는 오히려 추론을 태그 없이 본문에 섞어 보내
  걸러낼 수 없게 만듭니다.
- 그래서 기본 모델을 비추론 계열인 **`qwen3:4b-instruct`**로 둡니다. 같은 질문에
  추론 0자, 생성 토큰이 942개에서 89개로 줄어듭니다.
- `OLLAMA_NUM_PREDICT`는 추론 토큰까지 포함한 상한입니다. 추론형 모델에서 이
  값이 낮으면 추론 도중에 끊겨 답변이 통째로 비어 버립니다.
- `OLLAMA_KEEP_ALIVE`(기본 30m)로 모델을 메모리에 붙잡아 둡니다. 내려가면 다음
  질문에서 재적재로 몇 초를 잃습니다.

| 환경 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `QWEN_MODEL` | qwen3:4b-instruct | 추론형으로 바꾸면 느려집니다 |
| `OLLAMA_KEEP_ALIVE` | 30m | 모델 메모리 유지 시간 |
| `OLLAMA_NUM_CTX` | 16384 | 컨텍스트 길이. 웹 자료 5건이 들어가려면 넉넉해야 합니다 |
| `OLLAMA_NUM_PREDICT` | 4096 | 생성 상한(추론 토큰 포함) |

호스트에서 `localhost:8001`이나 `localhost:6333`을 직접 재면 Windows 포트
포워딩 때문에 2초 넘게 나옵니다. 컨테이너 사이 통신에는 그 오버헤드가 없으므로
실제 체감과 다릅니다.

## 검색 정확도

질문을 그대로 검색창에 넣으면 "비교해줘" 같은 말이 결과를 흐립니다. 로컬 모델로
검색어를 먼저 다듬고(실패하면 규칙 기반 정제로 폴백), 받아온 본문에서 질문과
관련된 대목만 추려 모델에 넣습니다.

```
"Z6ii vs. D500 AF 속도 차이 비교해줘."  ->  "Z6ii vs D500 AF 속도 차이"
```

재정렬은 임베딩이 아니라 어휘 겹침(IDF 가중)으로 합니다. CPU 임베딩은 청크당
0.5초가 들어 32청크에 16초가 걸리기 때문입니다. 고유명사와 수치가 많은 질문에는
어휘 방식으로 충분합니다. 한 도메인당 한 건만 쓰고, 최고 점수의 25%에 못 미치는
문서는 버립니다. 'vs'나 'af' 같은 두 글자 토큰이 엉뚱한 문서에 걸리기 때문입니다.

| 환경 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `WEB_REWRITE` | 1 | 검색어 재작성 |
| `WEB_RERANK` | 1 | 본문에서 관련 대목만 추리기 |
| `WEB_RERANK_BUDGET` | 14000 | 추려낸 본문 전체 분량 상한 |
| `WEB_RERANK_MIN_RATIO` | 0.25 | 최고 점수 대비 이 비율 미만이면 버림 |

## 이미지 입력

입력창에 캡처를 `Ctrl+V`로 붙여넣거나, ⊕ 버튼으로 고르거나, 끌어다 놓습니다.
한 번에 4장까지. 이미지가 붙으면 비전 모델로 넘기고, 사내 문서와 웹 검색은
건너뜁니다. 그림에 대한 질문은 거기서 찾을 것이 없기 때문입니다.

- 긴 변 1280px, JPEG 85%로 줄여 보냅니다. 원본 그대로면 요청이 수 MB가 됩니다.
- 대화 기록 저장 용량을 넘기면 이미지를 빼고 글만 보관합니다.
- 첫 이미지 질문은 모델 교체 적재로 10~20초가 더 걸립니다. 자주 쓴다면
  `OLLAMA_NUM_CTX`를 낮춰 텍스트 모델과 비전 모델을 함께 상주시킬 수 있습니다.

| 환경 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `QWEN_VISION_MODEL` | qwen2.5vl:3b | 이미지 질문에 쓰는 모델 |
| `VISION_ENABLED` | 1 | 0이면 이미지를 무시합니다 |
| `CHAT_MAX_IMAGES` | 4 | 한 번에 보낼 수 있는 장수 |

## 화면 표시

답변은 마크다운으로 그립니다(`markdown.js`). 표, 제목, 목록, 코드, 인용, 강조,
링크를 지원하고 외부 라이브러리를 쓰지 않습니다.

- 입력은 먼저 HTML 이스케이프하므로 답변에 섞인 태그는 글자로 표시됩니다.
  링크는 http(s)만 허용합니다.
- 모델이 표를 흘려 쓰는 경우(행 사이에 파이프만 있는 줄, 바깥 파이프 누락,
  구분선 앞 빈 줄)에도 끊기지 않게 파싱합니다.
- 복사 버튼은 렌더 결과가 아니라 마크다운 원문을 복사합니다.
- 정적 파일에 `Cache-Control: no-cache`를 붙입니다. 헤더가 없으면 브라우저가
  임의로 캐시해 고친 화면이 반영되지 않습니다.
