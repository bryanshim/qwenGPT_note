"""문서 포맷별 텍스트 추출기.

PDF는 텍스트 레이어를 먼저 읽고, 글자가 거의 없는 페이지만 PaddleOCR로 처리합니다.
"""
import os
import re
import struct
import zipfile
import zlib
from pathlib import Path

import olefile
from docx import Document as DocxDocument
from openpyxl import load_workbook
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pypdf import PdfReader

SUPPORTED = {
    '.pdf': 'pdf', '.hwp': 'hwp', '.hwpx': 'hwpx', '.docx': 'docx',
    '.pptx': 'pptx', '.xlsx': 'xlsx', '.txt': 'txt', '.md': 'md',
}

HWPTAG_PARA_TEXT = 67

OCR_ENABLED = os.environ.get('OCR_ENABLED', '1') not in ('0', 'false', 'False')
OCR_LANG = os.environ.get('OCR_LANG', 'korean')
# 이 글자 수에 못 미치는 페이지만 OCR로 다시 읽습니다.
OCR_MIN_CHARS = int(os.environ.get('OCR_MIN_CHARS_PER_PAGE', '80'))
OCR_MAX_PAGES = int(os.environ.get('OCR_MAX_PAGES', '80'))
OCR_SCALE = float(os.environ.get('OCR_SCALE', '2.0'))
OCR_MIN_CONFIDENCE = float(os.environ.get('OCR_MIN_CONFIDENCE', '0.5'))
# 각도 분류는 짧은(정사각형에 가까운) 한글 단어를 뒤집어 오인식을 일으킵니다.
# PDF를 렌더링한 이미지는 항상 똑바로 서 있으므로 기본값은 꺼둡니다.
# 90/180도 돌아간 스캔본이 들어온다면 1로 켜세요.
OCR_USE_ANGLE_CLS = os.environ.get('OCR_USE_ANGLE_CLS', '0') not in ('0', 'false', 'False')

_ocr_engine = None


def extract(path: Path) -> str:
    kind = SUPPORTED.get(path.suffix.lower())
    if kind is None:
        raise ValueError(f'지원하지 않는 형식입니다: {path.suffix}')
    readers = {'pdf': _pdf, 'hwp': _hwp, 'hwpx': _hwpx, 'docx': _docx,
               'pptx': _pptx, 'xlsx': _xlsx, 'txt': _plain, 'md': _plain}
    return _normalize(readers[kind](path))


def _normalize(text: str) -> str:
    text = text.replace('\x00', ' ').replace('\r\n', '\n')
    text = re.sub(r'[ \t]+', ' ', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def _plain(path: Path) -> str:
    return path.read_text(encoding='utf-8', errors='replace')


# ---------- PDF (+ OCR) ----------

def _pdf(path: Path) -> str:
    reader = PdfReader(str(path))
    pages = [(page.extract_text() or '').strip() for page in reader.pages]
    thin = [index for index, text in enumerate(pages) if len(text) < OCR_MIN_CHARS]
    if OCR_ENABLED and thin:
        _ocr_pages(path, pages, thin[:OCR_MAX_PAGES])
    return '\n\n'.join(page for page in pages if page)


def _ocr_pages(path: Path, pages: list[str], targets: list[int]) -> None:
    """글자가 거의 없는 페이지를 이미지로 렌더링해 OCR 결과로 교체합니다."""
    try:
        import pypdfium2

        engine = _get_ocr()
    except Exception as exc:  # OCR을 못 쓰면 텍스트 레이어 결과라도 유지합니다.
        print(f'OCR 사용 불가: {exc}', flush=True)
        return
    document = pypdfium2.PdfDocument(str(path))
    try:
        for index in targets:
            try:
                # to_numpy()는 BGRA 4채널이라 PIL을 거쳐 RGB로 맞춥니다.
                image = document[index].render(scale=OCR_SCALE).to_pil().convert('RGB')
                text = _ocr_image(engine, image)
            except Exception as exc:
                print(f'OCR 실패 (p{index + 1}): {exc}', flush=True)
                continue
            if len(text) > len(pages[index]):
                pages[index] = text
    finally:
        document.close()


def _get_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        from paddleocr import PaddleOCR

        # 최초 호출 시 한국어 인식 모델을 내려받아 캐시 볼륨에 보관합니다.
        _ocr_engine = PaddleOCR(use_angle_cls=OCR_USE_ANGLE_CLS, lang=OCR_LANG, show_log=False)
    return _ocr_engine


def _ocr_image(engine, image) -> str:
    import numpy

    result = engine.ocr(numpy.asarray(image)[:, :, ::-1], cls=OCR_USE_ANGLE_CLS)  # RGB → BGR
    if not result or not result[0]:
        return ''
    boxes = []
    for entry in result[0]:
        box, (text, confidence) = entry[0], entry[1]
        if float(confidence) < OCR_MIN_CONFIDENCE or not text.strip():
            continue
        top = min(point[1] for point in box)
        bottom = max(point[1] for point in box)
        left = min(point[0] for point in box)
        boxes.append({'text': text.strip(), 'top': top, 'center': (top + bottom) / 2,
                      'height': bottom - top, 'left': left})
    return _merge_lines(boxes)


def _merge_lines(boxes: list[dict]) -> str:
    """같은 줄에 있는 인식 결과를 가로로 이어 붙입니다.

    검출 박스는 단어 단위로 쪼개져 나오기 때문에, 그대로 두면 문장이 토막납니다.
    """
    if not boxes:
        return ''
    boxes.sort(key=lambda box: (box['center'], box['left']))
    lines, current = [], [boxes[0]]
    for box in boxes[1:]:
        reference = current[-1]
        tolerance = max(reference['height'], box['height']) * 0.6
        if abs(box['center'] - reference['center']) <= tolerance:
            current.append(box)
        else:
            lines.append(current)
            current = [box]
    lines.append(current)
    return '\n'.join(' '.join(box['text'] for box in sorted(line, key=lambda b: b['left'])) for line in lines)


# ---------- Office ----------

def _docx(path: Path) -> str:
    document = DocxDocument(str(path))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(' | '.join(cell.text.strip() for cell in row.cells))
    return '\n'.join(part for part in parts if part.strip())


def _pptx(path: Path) -> str:
    presentation = Presentation(str(path))
    parts = []
    for number, slide in enumerate(presentation.slides, 1):
        lines = []
        for shape in slide.shapes:
            lines.extend(_shape_text(shape))
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                lines.append(f'(발표자 노트) {notes}')
        if lines:
            parts.append(f'[슬라이드 {number}]\n' + '\n'.join(lines))
    return '\n\n'.join(parts)


def _shape_text(shape) -> list[str]:
    lines = []
    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
        for child in shape.shapes:
            lines.extend(_shape_text(child))
        return lines
    if shape.has_text_frame and shape.text_frame.text.strip():
        lines.append(shape.text_frame.text.strip())
    if shape.has_table:
        for row in shape.table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                lines.append(' | '.join(cells))
    return lines


def _xlsx(path: Path) -> str:
    workbook = load_workbook(str(path), read_only=True, data_only=True)
    try:
        parts = []
        for sheet in workbook.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True):
                cells = [str(value).strip() for value in row if value is not None and str(value).strip()]
                if cells:
                    rows.append(' | '.join(cells))
            if rows:
                parts.append(f'[시트: {sheet.title}]\n' + '\n'.join(rows))
        return '\n\n'.join(parts)
    finally:
        workbook.close()


# ---------- 한글 ----------

def _hwpx(path: Path) -> str:
    # HWPX는 ZIP 컨테이너. Contents/section*.xml 의 텍스트 노드만 모읍니다.
    parts = []
    with zipfile.ZipFile(path) as archive:
        for name in sorted(n for n in archive.namelist() if re.match(r'Contents/section\d+\.xml', n)):
            xml = archive.read(name).decode('utf-8', errors='replace')
            xml = re.sub(r'</hp:p>', '\n', xml)
            parts.append(re.sub(r'<[^>]+>', '', xml))
    return '\n'.join(parts)


def _hwp(path: Path) -> str:
    """한글 5.0 바이너리(OLE)에서 본문 텍스트 레코드만 뽑습니다."""
    if not olefile.isOleFile(str(path)):
        raise ValueError('올바른 HWP 파일이 아닙니다.')
    ole = olefile.OleFileIO(str(path))
    try:
        header = ole.openstream('FileHeader').read()
        compressed = bool(header[36] & 0x01)
        streams = sorted(
            (entry for entry in ole.listdir() if entry[0] == 'BodyText'),
            key=lambda entry: int(re.sub(r'\D', '', entry[1]) or 0),
        )
        parts = []
        for entry in streams:
            data = ole.openstream('/'.join(entry)).read()
            if compressed:
                data = zlib.decompress(data, -15)
            parts.append(_hwp_section_text(data))
        return '\n'.join(parts)
    finally:
        ole.close()


def _hwp_section_text(data: bytes) -> str:
    parts, offset = [], 0
    while offset + 4 <= len(data):
        (record,) = struct.unpack('<I', data[offset:offset + 4])
        tag_id = record & 0x3FF
        size = (record >> 20) & 0xFFF
        offset += 4
        if size == 0xFFF:  # 확장 길이
            (size,) = struct.unpack('<I', data[offset:offset + 4])
            offset += 4
        payload = data[offset:offset + size]
        offset += size
        if tag_id == HWPTAG_PARA_TEXT:
            parts.append(_hwp_para_text(payload))
    return '\n'.join(part for part in parts if part)


def _hwp_para_text(payload: bytes) -> str:
    """UTF-16LE 문자열에서 제어 문자(확장 8바이트 포함)를 걷어냅니다."""
    chars, index = [], 0
    while index + 2 <= len(payload):
        (code,) = struct.unpack('<H', payload[index:index + 2])
        index += 2
        if code in (10, 13):
            chars.append('\n')
        elif code in (1, 2, 3, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23):
            index += 14  # inline/extended 제어: 뒤에 14바이트가 더 붙습니다
        elif code in (4, 5, 6, 7, 8, 9, 19, 20):
            continue
        elif code >= 32:
            chars.append(chr(code))
        elif code == 24:
            chars.append('-')
    return ''.join(chars).strip()
