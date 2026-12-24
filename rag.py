"""검색 증강(RAG) 모듈. 표준 라이브러리만 사용합니다.

임베딩 서버로 질문을 벡터화하고 Qdrant에서 dense/sparse 하이브리드 검색(RRF)으로
상위 청크를 가져옵니다. 어느 한쪽이라도 실패하면 조용히 빈 결과를 돌려주어
채팅 자체는 계속 동작하게 둡니다.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ENABLED = os.environ.get('RAG_ENABLED', '1') not in ('0', 'false', 'False')
EMBEDDING_URL = os.environ.get('EMBEDDING_URL', 'http://embedding:8001').rstrip('/')
QDRANT_URL = os.environ.get('QDRANT_URL', 'http://qdrant:6333').rstrip('/')
COLLECTION = os.environ.get('QDRANT_COLLECTION', 'docs')
TOP_K = int(os.environ.get('RAG_TOP_K', '5'))
# BGE-M3 코사인 기준. 측정값: 관련 질문 0.46~0.65, 무관한 질문 0.24~0.40.
MIN_SCORE = float(os.environ.get('RAG_MIN_SCORE', '0.45'))
MAX_CONTEXT_CHARS = int(os.environ.get('RAG_MAX_CONTEXT_CHARS', '6000'))
WEB_MAX_CONTEXT_CHARS = int(os.environ.get('WEB_MAX_CONTEXT_CHARS', '18000'))
TIMEOUT = float(os.environ.get('RAG_TIMEOUT', '20'))

# 사내 문서에서 근거를 찾지 못했을 때 웹 검색으로 넘어갑니다.
WEB_ENABLED = os.environ.get('WEB_SEARCH_ENABLED', '1') not in ('0', 'false', 'False')
ADMIN_URL = os.environ.get('ADMIN_URL', 'http://ingest:8002').rstrip('/')
WEB_TOP_K = int(os.environ.get('WEB_TOP_K', '5'))
WEB_TIMEOUT = float(os.environ.get('WEB_TIMEOUT', '45'))

SYSTEM_BASE = (
    '한국어로 정확하게 답변하세요. 사실 확인이나 단답형 질문에는 짧게, '
    '비교·정리·설명을 요구하는 질문에는 충분히 자세하게 답하세요.'
)
# 비교 질문에서 모델이 서너 줄짜리 표로 끝내지 않도록 형식을 지정합니다.
TABLE_RULES = (
    '표는 마크다운 표(| 머리글 | ... |)로 그리세요. 비교 표라면 항목을 10개 이상으로 세분화하고'
    '(사양·성능·조작·전원·크기 등 영역을 고루 다루고), 수치에는 단위를 붙이며, '
    '마지막 열에 어느 쪽이 우세한지 표시하세요. 표 앞에 한 문장 요약을, 뒤에 한 문장 결론을 쓰세요. '
    '자료에 없는 항목은 표에서 빼고 지어내지 마세요.'
)
SYSTEM_RAG = (
    '아래 [참고자료]를 근거로 답변하세요. 서론 없이 결론부터 말하고, 근거로 쓴 자료는 [1], [2]처럼 번호로 표시하세요. '
    + TABLE_RULES + ' '
    '사내 규정·사실을 묻는 질문인데 그 내용이 참고자료에 전혀 없을 때만 "자료에서 확인할 수 없습니다"라고 답하고, '
    '자료에 없는 사내 사실을 지어내지 마세요. '
    '다만 글쓰기(이메일·문서 초안 등)·번역·요약·코드·일반 상식처럼 참고자료와 관계없는 요청이면 '
    '참고자료를 무시하고 일반 지식으로 충실히 답하세요. 이때는 출처 번호를 달지 마세요.'
)
SYSTEM_WEB = (
    '사내 자료에는 관련 내용이 없어 웹 검색 결과를 가져왔습니다. 아래 [웹 검색 결과]를 근거로 충실하게 답변하세요. '
    '여러 자료에 흩어진 내용을 모아 정리하고, 수치와 사양은 단위까지 그대로 인용하세요. '
    '비교를 묻는 질문이면 마크다운 표로 항목별로 대조하고 마지막에 한 줄로 결론을 내세요. '
    + TABLE_RULES + ' '
    '근거로 쓴 자료는 [1], [2]처럼 번호로 표시하세요. 검색 결과에 없는 내용은 지어내지 마세요. '
    '자료가 질문에 직접 답하지 않더라도, 관련된 사실은 정리해 주고 무엇이 확인되지 않았는지만 짧게 덧붙이세요.'
)
FOOTER_RAG = ('사내 규정·사실에 관한 질문이면 위 참고자료만 근거로 답하고, 참고자료와 관계없는 요청(글쓰기·코드·일반 상식 등)이면 '
              '일반 지식으로 답하세요. 반드시 한국어로 답변하세요.')
FOOTER_WEB = (
    '첫 줄에 "사내 자료가 아닌 웹 검색 결과입니다."라고 쓰고, 줄을 바꿔 답변하세요. '
    '위 검색 결과만 근거로, 반드시 한국어로 답변하세요. '
    '확인된 사실을 빠짐없이 정리하고, "정보가 없습니다"로 끝내지 마세요.'
)
# 이미지가 첨부된 질문. 그림에 실제로 보이는 것만 말하게 합니다.
SYSTEM_IMAGE = (
    '첨부된 이미지를 보고 답변하세요. 이미지에 글자가 있으면 그대로 읽어 옮기고, '
    '화면이나 문서라면 구조를 설명하세요. 보이지 않는 것은 추측하지 말고 '
    '"이미지에서 확인되지 않습니다"라고 말하세요. ' + TABLE_RULES
)
# 이미지를 글로 옮겨 질문에 붙였을 때(검색 없음). 텍스트 모델이 그 내용만 보고 답합니다.
SYSTEM_IMAGE_TEXT = (
    '사용자 질문 끝의 [첨부 이미지 내용]은 사용자가 첨부한 이미지를 글로 옮긴 것입니다. 이 내용을 근거로 답하세요. '
    '이미지에 없는 내용은 지어내지 말고 "이미지에서 확인되지 않습니다"라고 하세요. ' + TABLE_RULES
)
# 이미지 속 항목들에 대해 웹 검색까지 한 경우.
SYSTEM_IMAGE_WEB = (
    '질문 끝의 [첨부 이미지 내용]은 사용자가 첨부한 이미지를 글로 옮긴 것이고, 검색 결과는 이미지 속 항목마다 따로 찾은 것입니다. '
    '이미지에 나온 항목을 하나도 빠뜨리지 말고 모두 표의 행으로 넣으세요(행 순서는 이미지 순서). '
    '열은 사용자가 물어본 정보로 구성하고, 검색 결과에서 확인되지 않는 칸은 "확인 불가"로 쓰세요. '
    '가격은 통화 단위를 그대로 쓰고, 표 아래에 기준(출시가·통화 등)을 한 줄로 밝히세요.'
)
# 앞선 답변을 다시 써 달라는 요청. 새 자료를 붙이지 않고 대화 내용만으로 처리합니다.
SYSTEM_FOLLOW_UP = (
    '바로 앞의 답변을 사용자가 요청한 형태로 다시 정리하세요. 대화에 없던 사실을 새로 지어내지 말고, '
    '이미 나온 내용을 빠짐없이 옮기세요. ' + TABLE_RULES
)
# 검색 결과가 없을 때. 소형 모델이 모르는 고유명사를 지어내는 것을 막습니다.
SYSTEM_NO_CONTEXT = (
    '사내 자료에서 관련 내용을 찾지 못했습니다. 확실히 아는 내용만 답하고, '
    '모르거나 확실하지 않으면 "확인된 자료가 없어 정확히 답변드리기 어렵습니다"라고 말하세요. 추측해서 지어내지 마세요.'
)


def _get(url):
    request = urllib.request.Request(url, headers={'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=WEB_TIMEOUT) as response:
        return json.loads(response.read())


def _post(url, payload):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read())


def retrieve(question):
    """질문과 관련된 청크 목록을 반환합니다. 실패 시 빈 리스트."""
    if not ENABLED or not question.strip():
        return []
    try:
        vectors = _post(EMBEDDING_URL + '/embed', {'texts': [question], 'return_sparse': True})
        # 1단계: dense 코사인 점수로 관련 문서가 있는지부터 확인합니다.
        # 임계값에 못 미치면 참고자료 없이 일반 답변을 하도록 빈 결과를 돌려줍니다.
        gate = _post(
            f'{QDRANT_URL}/collections/{COLLECTION}/points/query',
            {'query': vectors['dense'][0], 'using': 'dense', 'limit': 1,
             'score_threshold': MIN_SCORE, 'with_payload': False},
        )
        if not gate.get('result', {}).get('points'):
            return []
        # 2단계: 통과했으면 dense+sparse 하이브리드로 순위를 다시 매깁니다.
        prefetch = [{'query': vectors['dense'][0], 'using': 'dense', 'limit': TOP_K * 4}]
        weights = (vectors.get('sparse') or [{}])[0]
        if weights:
            prefetch.append({
                'query': {'indices': [int(key) for key in weights], 'values': [float(v) for v in weights.values()]},
                'using': 'sparse',
                'limit': TOP_K * 4,
            })
        body = {
            'prefetch': prefetch,
            'query': {'fusion': 'rrf'},
            'limit': TOP_K,
            'with_payload': True,
        }
        result = _post(f'{QDRANT_URL}/collections/{COLLECTION}/points/query', body)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError, KeyError):
        return []

    hits = []
    for point in result.get('result', {}).get('points', []):
        payload = point.get('payload') or {}
        if not payload.get('text'):
            continue
        hits.append({
            'kind': 'doc',
            'url': '',
            'text': payload['text'],
            'title': payload.get('title', ''),
            'document_id': payload.get('document_id', ''),
            'chunk_index': payload.get('chunk_index', 0),
            'score': round(float(point.get('score', 0)), 4),
        })
    return hits


# 앞선 답변을 다시 쓰는 요청입니다. 새로 검색하면 엉뚱한 자료가 붙습니다.
FOLLOW_UP = re.compile(
    r'(표로|테이블로|도표|목록으로|불릿|리스트로|요약|간단히|짧게|자세히|풀어서|다시\s*(써|정리|설명)'
    r'|번역|영어로|한국어로|이어서|계속|방금|위\s*(내용|답변)|그걸|그것을)'
)


def is_follow_up(question, messages):
    """직전 답변을 가공해 달라는 요청인지 판단합니다."""
    if not any(m.get('role') == 'assistant' for m in messages or []):
        return False
    text = question.strip()
    # 질문이 길면 새로운 주제일 가능성이 큽니다.
    return len(text) <= 40 and bool(FOLLOW_UP.search(text))


def search(question, messages=None):
    """사내 문서를 먼저 찾고, 없으면 웹 검색으로 넘어갑니다."""
    hits = retrieve(question)
    if hits or not WEB_ENABLED:
        return hits
    return web_search(question)


MULTI_TOP_K = int(os.environ.get('IMAGE_WEB_TOP_K', '3'))
MULTI_WORKERS = int(os.environ.get('IMAGE_WEB_WORKERS', '2'))
MULTI_PAUSE = float(os.environ.get('IMAGE_WEB_PAUSE', '1.0'))


FACT_WORDS = re.compile(
    r'출시|발매|발표|가격|정가|출고가|권장|소비자가|무게|중량|g\b|kg|원|엔|円|\$|USD|달러|'
    r'release|launch|announc|introduc|price|MSRP|cost|weigh|grams?\b|oz\b',
    re.I,
)


def _item_keys(item):
    """항목 이름에서 브랜드(첫 단어)와 모델 번호(14-24, 300 등)를 뽑습니다."""
    words = re.findall(r'[A-Za-z]{3,}', item)
    brand = words[0].lower() if words else ''
    # F2.8 같은 조리개 값(소수)과 한 자리 숫자는 모델 구분에 쓸모가 없어 뺍니다.
    numbers = [n for n in re.findall(r'(?<![\d.])\d{2,4}(?:-\d{2,4})?(?![\d.])', item)]
    return brand, numbers


def _mentions(text, numbers):
    """본문에 모델 번호가 있는지. 14-24 는 14–24, 14 - 24 같은 표기도 같은 것으로 봅니다."""
    low = re.sub(r'\s*[-–~]\s*', '-', text.lower())
    return any(re.search(rf'(?<![\d.]){re.escape(n)}(?![\d.])', low) for n in numbers)


def is_relevant(hit, item):
    """검색 결과가 실제로 그 제품에 관한 것인지(브랜드와 모델 번호가 보이는지)."""
    brand, numbers = _item_keys(item)
    haystack = f'{hit.get("title", "")}\n{hit.get("text", "")}'
    if brand and brand not in haystack.lower():
        return False
    return not numbers or _mentions(haystack, numbers)


def relevant_excerpt(text, item, limit):
    """본문에서 그 제품 이름이 나오는 줄과 그 주변, 수치·사실 단어가 있는 줄만 골라 줄입니다.

    페이지 앞부분만 자르면 사양표처럼 정작 필요한 부분이 잘려 나가고,
    여러 제품이 나열된 페이지에서는 다른 제품의 수치가 섞입니다.
    """
    if len(text) <= limit:
        return text
    _, numbers = _item_keys(item)
    lines = [line.strip() for line in re.split(r'\n+|(?<=[.!?。])\s+', text) if line.strip()]
    named = {index for index, line in enumerate(lines) if numbers and _mentions(line, numbers)}
    scored = []
    for index, line in enumerate(lines):
        score = 2 * len(FACT_WORDS.findall(line))
        if index in named:
            score += 6
        elif any(abs(index - other) <= 2 for other in named):
            score += 3  # 사양표는 제품명 아래 몇 줄에 수치가 이어집니다.
        if re.search(r'\d', line):
            score += 1
        scored.append((score, index))
    keep, used = set(), 0
    for score, index in sorted(scored, key=lambda s: (-s[0], s[1])):
        if score <= 1 or used >= limit:
            break
        keep.add(index)
        used += len(lines[index]) + 1
    excerpt = '\n'.join(lines[i] for i in sorted(keep))
    return (excerpt or text)[:limit]


def multi_web_search(plan):
    """이미지 속 여러 항목을 항목마다 따로 검색합니다.

    plan: [(항목 이름, [검색어, ...]), ...]
    한 번에 검색하면 앞쪽 한두 항목 자료만 잡히므로 항목마다 찾고,
    전체 길이 한도를 항목마다 고르게 나눈 뒤 관련 있는 줄만 남깁니다.
    """
    if not plan:
        return []

    def search_item(entry):
        # 검색어를 차례로 시도하고, 쓸 만한 결과가 나오면 멈춥니다.
        # 검색어를 한꺼번에 많이 보내면 검색 엔진이 봇으로 보고 차단합니다(CAPTCHA, 429).
        item, queries = entry
        for number, query in enumerate(queries):
            if number:
                time.sleep(MULTI_PAUSE)
            found = [hit for hit in web_search(query, MULTI_TOP_K) if is_relevant(hit, item)]
            if found:
                return item, found
        return item, []

    with ThreadPoolExecutor(max_workers=MULTI_WORKERS) as pool:
        results = list(pool.map(search_item, plan))
    hits, seen = [], set()
    for item, found in results:
        for hit in found:
            if hit['url'] in seen:
                continue
            seen.add(hit['url'])
            hit['item'] = item
            hits.append(hit)
    # 항목 순서대로 모아야 모델이 항목별로 자료를 찾기 쉽습니다.
    order = {item: index for index, (item, _) in enumerate(plan)}
    hits.sort(key=lambda hit: order.get(hit['item'], 0))
    if hits:
        share = WEB_MAX_CONTEXT_CHARS // len(hits)
        for hit in hits:
            hit['text'] = relevant_excerpt(hit['text'], hit['item'], share)
            hit['title'] = f'[{hit["item"]}] {hit["title"]}'
    return hits


def web_search(question, top_k=None):
    """SearXNG 검색 결과를 본문까지 받아옵니다. 실패 시 빈 리스트."""
    if not question.strip():
        return []
    try:
        query = urllib.parse.urlencode({'q': question[:300], 'top_k': top_k or WEB_TOP_K})
        result = _get(f'{ADMIN_URL}/web/search?{query}')
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return []
    return [
        {
            'kind': 'web',
            'text': item['text'],
            'title': item['title'],
            'url': item['url'],
            'document_id': '',
            'chunk_index': 0,
            'score': 0.0,
        }
        for item in result.get('results', [])
        if item.get('text')
    ]


def build_system_prompt(hits, follow_up=False, has_image=False, image_text=False):
    """검색 결과를 시스템 프롬프트로 조립합니다.

    image_text: 이미지 내용을 글로 옮겨 질문 끝 [첨부 이미지 내용]에 붙인 경우.
    """
    if image_text and not hits:
        return f'{SYSTEM_BASE} {SYSTEM_IMAGE_TEXT}'
    if has_image and not image_text:
        return f'{SYSTEM_BASE} {SYSTEM_IMAGE}'
    if follow_up:
        return f'{SYSTEM_BASE} {SYSTEM_FOLLOW_UP}'
    if not hits:
        return f'{SYSTEM_BASE} {SYSTEM_NO_CONTEXT}' if ENABLED else SYSTEM_BASE
    is_web = hits[0].get('kind') == 'web'
    limit = WEB_MAX_CONTEXT_CHARS if is_web else MAX_CONTEXT_CHARS
    blocks, used = [], 0
    for number, hit in enumerate(hits, 1):
        text = hit['text']
        if used + len(text) > limit:
            text = text[: max(0, limit - used)]
        if not text:
            break
        used += len(text)
        source = f'{hit["title"]} ({hit["url"]})' if hit.get('url') else hit['title']
        blocks.append(f'[{number}] 출처: {source}\n{text}')
    header = SYSTEM_WEB if is_web else SYSTEM_RAG
    if image_text:
        header += ' ' + SYSTEM_IMAGE_WEB
    label = '[웹 검색 결과]' if is_web else '[참고자료]'
    # 자료가 길면 앞쪽 지시가 묻혀 영어로 답하거나 형식을 어깁니다. 끝에 한 번 더 못박습니다.
    footer = FOOTER_WEB if is_web else FOOTER_RAG
    return f'{SYSTEM_BASE} {header}\n\n{label}\n' + '\n\n'.join(blocks) + f'\n\n{footer}'


def source_summary(hits):
    """UI로 내려보낼 출처 요약(본문 제외)."""
    return [
        {
            'index': number,
            'title': hit['title'],
            'document_id': hit.get('document_id', ''),
            'score': hit.get('score', 0.0),
            'kind': hit.get('kind', 'doc'),
            'url': hit.get('url', ''),
        }
        for number, hit in enumerate(hits, 1)
    ]
