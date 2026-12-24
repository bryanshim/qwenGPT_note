"""문단 경계를 지키면서 자르는 분할기."""
import re

CHUNK_SIZE = 700
CHUNK_OVERLAP = 120


def split(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    units = _units(text, size)
    chunks, current = [], ''
    for unit in units:
        if current and len(current) + len(unit) + 1 > size:
            chunks.append(current.strip())
            current = (current[-overlap:] + '\n' + unit) if overlap else unit
        else:
            current = f'{current}\n{unit}' if current else unit
    if current.strip():
        chunks.append(current.strip())
    return [chunk for chunk in chunks if len(chunk) > 20]


def _units(text: str, size: int) -> list[str]:
    units = []
    for paragraph in (p.strip() for p in text.split('\n\n')):
        if not paragraph:
            continue
        if len(paragraph) <= size:
            units.append(paragraph)
            continue
        # 긴 문단은 문장 단위로, 그래도 길면 강제로 자릅니다.
        for sentence in re.split(r'(?<=[.!?。？！])\s+|\n', paragraph):
            sentence = sentence.strip()
            while len(sentence) > size:
                units.append(sentence[:size])
                sentence = sentence[size:]
            if sentence:
                units.append(sentence)
    return units
