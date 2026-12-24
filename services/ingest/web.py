"""웹 검색 + 본문 추출.

SearXNG로 검색하고 상위 결과 페이지를 받아 본문만 뽑아냅니다.
메뉴·광고·푸터를 걸러내야 모델이 엉뚱한 텍스트를 근거로 삼지 않습니다.
"""
import concurrent.futures
import os
import re
import urllib.parse
from pathlib import Path

import httpx
import trafilatura

import rerank

SEARXNG_URL = os.environ.get('SEARXNG_URL', 'http://searxng:8080').rstrip('/')
TOP_K = int(os.environ.get('WEB_TOP_K', '5'))
CANDIDATES = int(os.environ.get('WEB_CANDIDATES', '10'))
# ko로 묶으면 영어권 자료가 통째로 빠집니다. auto는 질문 언어를 보고 알아서 섞습니다.
LANGUAGE = os.environ.get('WEB_LANGUAGE', 'auto')
SEARCH_TIMEOUT = float(os.environ.get('WEB_SEARCH_TIMEOUT', '15'))
FETCH_TIMEOUT = float(os.environ.get('WEB_FETCH_TIMEOUT', '8'))
MAX_CHARS = int(os.environ.get('WEB_MAX_CHARS', '6000'))
MAX_BYTES = int(os.environ.get('WEB_MAX_BYTES', str(3 * 1024 * 1024)))
MIN_BODY_CHARS = int(os.environ.get('WEB_MIN_BODY_CHARS', '250'))
# 질문과 관련된 대목만 남길 때 쓰는 분량 상한
RERANK_ENABLED = os.environ.get('WEB_RERANK', '1') not in ('0', 'false', 'False')
RERANK_BUDGET = int(os.environ.get('WEB_RERANK_BUDGET', '14000'))
RERANK_PER_DOC = int(os.environ.get('WEB_RERANK_PER_DOC', '3500'))

# 검색어 재작성(로컬 모델). 질문을 그대로 넣으면 "비교해줘" 같은 말이 검색을 방해합니다.
REWRITE_ENABLED = os.environ.get('WEB_REWRITE', '1') not in ('0', 'false', 'False')
OLLAMA_URL = os.environ.get('QWEN_API_URL', 'http://host.docker.internal:11434').rstrip('/')
REWRITE_MODEL = os.environ.get('QWEN_MODEL', 'qwen3:4b-instruct')
# 모델이 아직 GPU에 없으면 올리는 데 수십 초가 걸립니다. 그 전에 끊으면 올리던 작업까지 취소됩니다.
REWRITE_TIMEOUT = float(os.environ.get('WEB_REWRITE_TIMEOUT', '60'))
# 채팅과 같은 값을 써야 합니다. num_ctx 가 다르면 Ollama가 모델을 내렸다가 다시 올립니다(수십 초).
NUM_CTX = int(os.environ.get('OLLAMA_NUM_CTX', '16384'))
_keep = os.environ.get('OLLAMA_KEEP_ALIVE', '30m').strip()
KEEP_ALIVE = int(_keep) if _keep.lstrip('-').isdigit() else _keep

USER_AGENT = 'Mozilla/5.0 (compatible; QwenChatBot/1.0)'
# 본문을 받아올 수 없거나 받아와도 의미가 없는 주소
SKIP_SUFFIXES = ('.pdf', '.zip', '.hwp', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.mp4', '.mp3')
# 검색 엔진 자신의 결과 페이지나 로그인 벽이라 본문이 없습니다.
JUNK_DOMAINS = {'google.com', 'google.co.kr', 'bing.com', 'search.yahoo.com', 'duckduckgo.com',
                'search.naver.com', 'facebook.com', 'instagram.com', 'x.com', 'twitter.com',
                'pinterest.com', 'youtube.com'}

SITES_FILE = Path(os.environ.get('WEB_SITES_FILE', '/etc/qwen/sites.txt'))
# priority: 우선순위 사이트를 앞으로 올리고 나머지도 씁니다.
# only: 우선순위 사이트만 씁니다(없으면 WEB_SITE_FALLBACK에 따라 처리).
SITE_MODE = os.environ.get('WEB_SITE_MODE', 'priority').lower()
SITE_FALLBACK = os.environ.get('WEB_SITE_FALLBACK', '1') not in ('0', 'false', 'False')


def load_sites() -> list[str]:
    """우선순위 도메인 목록을 읽습니다. 환경 변수가 있으면 그쪽이 우선입니다."""
    raw = os.environ.get('WEB_PRIORITY_SITES')
    if raw:
        lines = raw.split(',')
    elif SITES_FILE.is_file():
        lines = SITES_FILE.read_text(encoding='utf-8').splitlines()
    else:
        return []
    sites = []
    for line in lines:
        # 줄 끝 주석(도메인 뒤 설명)을 떼어냅니다.
        domain = line.split('#')[0].strip().lower().removeprefix('www.')
        if domain:
            sites.append(domain)
    return sites


PRIORITY_SITES = load_sites()


def _domain(url: str) -> str:
    try:
        return urllib.parse.urlparse(url).netloc.lower().split(':')[0].removeprefix('www.')
    except ValueError:
        return ''


def _priority_rank(url: str) -> int:
    """목록에서의 순서를 반환합니다. 해당 없으면 len(목록)."""
    domain = _domain(url)
    for index, site in enumerate(PRIORITY_SITES):
        if domain == site or domain.endswith('.' + site):
            return index
    return len(PRIORITY_SITES)


def apply_sites(results: list[dict]) -> list[dict]:
    """우선순위 목록에 따라 검색 결과를 재배치합니다."""
    if not PRIORITY_SITES:
        return results
    limit = len(PRIORITY_SITES)
    preferred = [item for item in results if _priority_rank(item.get('url', '')) < limit]
    others = [item for item in results if _priority_rank(item.get('url', '')) >= limit]
    # sorted는 안정 정렬이라 같은 사이트끼리는 검색 순위가 그대로 유지됩니다.
    preferred.sort(key=lambda item: _priority_rank(item['url']))
    if SITE_MODE == 'only':
        if preferred:
            return preferred
        return others if SITE_FALLBACK else []
    return preferred + others


def search(query: str, top_k: int = TOP_K) -> list[dict]:
    """검색 후 상위 결과의 본문까지 채워서 돌려줍니다."""
    search_terms = rewrite_query(query)
    print(f'검색어: {search_terms}', flush=True)
    results = apply_sites(_search_searxng(search_terms))
    if not results:
        return []

    picked, seen = [], set()
    for result in results:
        url = result.get('url', '')
        domain = _domain(url)
        if not url.startswith('http') or url.lower().endswith(SKIP_SUFFIXES):
            continue
        if domain in JUNK_DOMAINS:
            continue
        # 같은 사이트에서 여러 건을 가져오면 관점이 좁아집니다.
        if domain in seen:
            continue
        seen.add(domain)
        picked.append(result)
        if len(picked) >= CANDIDATES:
            break

    # 페이지를 동시에 받아옵니다. 느린 사이트 하나가 전체를 붙잡지 않도록.
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(picked) or 1)) as pool:
        bodies = list(pool.map(_fetch_text, [item['url'] for item in picked]))

    fetched, snippets = [], []
    for result, body in zip(picked, bodies):
        snippet = (result.get('content') or '').strip()
        text = body or snippet
        if not text:
            continue
        document = {
            'title': (result.get('title') or result['url'])[:200],
            'url': result['url'],
            'text': text[:MAX_CHARS],
            'fetched': bool(body),
        }
        (fetched if body else snippets).append(document)
    # 본문을 받아낸 쪽을 먼저 씁니다. 요약문만 있는 결과는 수십 자뿐이라
    # 그것만 모이면 모델이 답할 거리가 없습니다.
    documents = (fetched + snippets)[:top_k]
    if RERANK_ENABLED and documents:
        documents = rerank.select(query, documents, RERANK_BUDGET, RERANK_PER_DOC)
    return documents


REWRITE_PROMPT = (
    '너는 검색어 생성기다. 사용자의 질문을 웹 검색창에 넣을 검색어로 바꿔라.\n'
    '규칙:\n'
    '- 검색어만 한 줄로 출력한다. 설명, 따옴표, 머리말을 붙이지 않는다.\n'
    '- 제품명·기관명·모델명 같은 고유명사는 원문 표기 그대로 남긴다.\n'
    '- "비교해줘", "알려줘" 같은 요청 표현과 조사는 버리고 핵심 명사만 남긴다.\n'
    '- 질문의 언어를 그대로 쓴다. 다만 고유명사가 영문이면 영문을 유지한다.\n'
    '- 5개 단어 안팎으로 짧게 만든다.'
)


def rewrite_query(question: str) -> str:
    """질문을 검색어로 다듬습니다. 실패하면 규칙 기반 정제로 돌아갑니다."""
    fallback = _clean_query(question)
    if not REWRITE_ENABLED or len(question) < 6:
        return fallback
    payload = {
        'model': REWRITE_MODEL,
        'stream': False,
        'keep_alive': KEEP_ALIVE,
        'options': {'num_ctx': NUM_CTX, 'num_predict': 64, 'temperature': 0.2},
        # 혼합형 모델(qwen3:14b)은 추론을 끄지 않으면 64토큰을 추론에 다 쓰고 빈 답을 냅니다.
        **({'think': False} if os.environ.get('OLLAMA_THINK', 'false').lower() in ('false', '0', 'off', 'no') else {}),
        'messages': [
            {'role': 'system', 'content': REWRITE_PROMPT},
            {'role': 'user', 'content': question.strip()[:500]},
        ],
    }
    try:
        response = httpx.post(f'{OLLAMA_URL}/api/chat', json=payload, timeout=REWRITE_TIMEOUT)
        response.raise_for_status()
        text = response.json()['message']['content'].strip()
    except Exception as exc:
        print(f'검색어 재작성 실패: {exc}', flush=True)
        return fallback
    # 모델이 설명을 덧붙이는 경우가 있어 첫 줄만 쓰고 장식을 떼어냅니다.
    text = text.splitlines()[0].strip().strip('"\'`').removeprefix('검색어:').strip()
    if not 2 <= len(text) <= 150 or not re.search(r'[0-9A-Za-z가-힣]', text):
        return fallback
    return text


def _clean_query(query: str) -> str:
    """검색에 방해가 되는 말끝을 떼어냅니다. '비교해줘' 같은 지시는 키워드가 아닙니다."""
    text = query.strip().rstrip('?!.。 ')
    for _ in range(3):
        stripped = re.sub(
            r'(비교해\s*줘|알려\s*줘|설명해\s*줘|정리해\s*줘|찾아\s*줘|말해\s*줘|해\s*줘|해\s*주세요'
            r'|알려\s*주세요|어때|어떄|인가요|인가|일까|뭐야|뭔가요|무엇인가요|어떻게\s*돼)$',
            '', text).strip().rstrip('?!.。, ')
        if stripped == text:
            break
        text = stripped
    return text or query.strip()


def _search_searxng(query: str) -> list[dict]:
    params = {'q': query, 'format': 'json', 'language': LANGUAGE, 'safesearch': '0', 'categories': 'general'}
    url = f'{SEARXNG_URL}/search?{urllib.parse.urlencode(params)}'
    try:
        response = httpx.get(url, timeout=SEARCH_TIMEOUT, headers={'User-Agent': USER_AGENT})
        response.raise_for_status()
        return response.json().get('results', [])
    except Exception as exc:
        print(f'웹 검색 실패: {exc}', flush=True)
        return []


def _fetch_text(url: str):
    try:
        with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=True,
                          headers={'User-Agent': USER_AGENT}) as client:
            response = client.get(url)
            response.raise_for_status()
            if 'html' not in response.headers.get('Content-Type', 'text/html'):
                return None
            if len(response.content) > MAX_BYTES:
                return None
            text = trafilatura.extract(response.text, include_comments=False, include_tables=True,
                                       favor_precision=True, url=url)
            text = (text or '').strip()
            # 메뉴만 긁힌 수준이면 본문을 못 받은 것으로 봅니다.
            return text if len(text) >= MIN_BODY_CHARS else None
    except Exception:
        # 한 페이지가 막혀도 나머지 결과로 답변합니다.
        return None
