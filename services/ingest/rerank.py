"""가져온 본문에서 질문과 관련된 대목만 추려냅니다.

페이지 전체를 그대로 넣으면 쇼핑몰 안내문이나 사이트 소개 같은 군더더기가
컨텍스트를 채워 정작 필요한 문장이 밀려납니다. 임베딩 재정렬은 CPU에서
청크당 0.5초가 들어 응답이 두 배로 느려지므로, 질문 어휘와의 겹침으로
점수를 매깁니다. 고유명사와 수치가 많은 질문에서는 이쪽이 충분히 잘 맞습니다.
"""
import math
import os
import re

PASSAGE_SIZE = 700
MIN_PASSAGE = 80
# 최고 점수 대비 이 비율에 못 미치는 문서는 버립니다.
MIN_RELEVANCE_RATIO = float(os.environ.get('WEB_RERANK_MIN_RATIO', '0.25'))


def tokenize(text: str) -> list[str]:
    """두 글자 이상의 한글·영숫자 토큰. 'z6ii', 'd500' 같은 모델명도 그대로 잡힙니다."""
    return [token.lower() for token in re.findall(r'[0-9A-Za-z가-힣]+', text) if len(token) >= 2]


def split_passages(text: str, size: int = PASSAGE_SIZE) -> list[str]:
    passages, current = [], ''
    for line in text.split('\n'):
        line = line.strip()
        if not line:
            continue
        if current and len(current) + len(line) + 1 > size:
            passages.append(current)
            current = line
        else:
            current = f'{current}\n{line}' if current else line
        while len(current) > size * 1.6:
            passages.append(current[:size])
            current = current[size:]
    if current:
        passages.append(current)
    return [p for p in passages if len(p) >= MIN_PASSAGE]


def select(question: str, documents: list[dict], budget: int, per_document: int) -> list[dict]:
    """각 문서의 본문을 질문 관련 대목만 남기고 줄입니다.

    문서마다 가장 관련 있는 대목을 하나씩 먼저 확보해 출처가 한쪽으로
    쏠리지 않게 한 뒤, 남은 분량을 점수 순으로 채웁니다.
    """
    terms = set(tokenize(question))
    if not terms or not documents:
        return documents

    pool = []
    for index, document in enumerate(documents):
        for order, passage in enumerate(split_passages(document['text'])):
            pool.append({'document': index, 'order': order, 'text': passage})
    if not pool:
        return documents

    weights = _idf(terms, pool)
    for item in pool:
        item['score'] = _score(item['text'], terms, weights)

    chosen, used = {}, 0
    # 1순위: 문서별 최고 점수 대목
    for index in range(len(documents)):
        candidates = [item for item in pool if item['document'] == index]
        if not candidates:
            continue
        best = max(candidates, key=lambda item: item['score'])
        if best['score'] <= 0 and used > 0:
            continue  # 관련 어휘가 하나도 없는 문서는 자리만 차지합니다.
        chosen.setdefault(index, []).append(best)
        best['taken'] = True
        used += len(best['text'])

    # 2순위: 남은 분량을 전체 점수 순으로 채웁니다.
    for item in sorted(pool, key=lambda item: item['score'], reverse=True):
        if item.get('taken') or item['score'] <= 0:
            continue
        index = item['document']
        if sum(len(x['text']) for x in chosen.get(index, [])) + len(item['text']) > per_document:
            continue
        if used + len(item['text']) > budget:
            continue
        chosen.setdefault(index, []).append(item)
        item['taken'] = True
        used += len(item['text'])

    trimmed = []
    for index, document in enumerate(documents):
        items = chosen.get(index)
        if not items:
            continue
        # 원문에 있던 순서를 지켜 이어 붙입니다.
        items.sort(key=lambda item: item['order'])
        copy = dict(document)
        copy['text'] = '\n…\n'.join(item['text'] for item in items)
        copy['relevance'] = round(max(item['score'] for item in items), 3)
        trimmed.append(copy)
    trimmed.sort(key=lambda document: document['relevance'], reverse=True)
    return _drop_weak(trimmed) or documents


def _drop_weak(documents: list[dict], ratio: float = MIN_RELEVANCE_RATIO, keep: int = 2) -> list[dict]:
    """최고 점수에 한참 못 미치는 문서를 버립니다.

    'vs', 'af' 같은 두 글자 토큰은 엉뚱한 문서에도 우연히 걸립니다. 질문과
    무관한 페이지가 출처 목록에 남으면 모델이 그쪽 내용을 섞어 답할 수 있습니다.
    """
    if len(documents) <= keep:
        return documents
    best = documents[0]['relevance']
    if best <= 0:
        return documents
    return [d for index, d in enumerate(documents) if index < keep or d['relevance'] >= best * ratio]


def _idf(terms: set[str], pool: list[dict]) -> dict[str, float]:
    total = len(pool)
    weights = {}
    for term in terms:
        hits = sum(1 for item in pool if term in item['text'].lower())
        # 모든 대목에 흔한 단어는 변별력이 없으므로 가중치를 낮춥니다.
        weights[term] = math.log(1 + total / (1 + hits))
    return weights


def _score(passage: str, terms: set[str], weights: dict[str, float]) -> float:
    lowered = passage.lower()
    score = 0.0
    for term in terms:
        count = lowered.count(term)
        if count:
            # 같은 단어가 여러 번 나와도 과하게 쏠리지 않게 완만하게 올립니다.
            score += weights[term] * (1 + math.log(count))
    return round(score / math.sqrt(len(passage)), 4)
