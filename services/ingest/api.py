"""문서 관리 API. 업로드 → 수집 → 목록/삭제를 담당합니다.

수집 자체는 pipeline 모듈을 그대로 재사용하므로 CLI와 동작이 같습니다.
"""
import hashlib
import os
import re
import unicodedata
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile

import clients
import pipeline
import web
from extractors import SUPPORTED

INBOX = Path(os.environ.get('INBOX_DIR', '/data/inbox'))
MAX_BYTES = int(os.environ.get('UPLOAD_MAX_BYTES', str(50 * 1024 * 1024)))

app = FastAPI(title='Document Admin', version='1.0')


def safe_name(filename: str) -> str:
    """경로 조작과 제어 문자를 막고 파일명만 남깁니다."""
    name = unicodedata.normalize('NFC', Path(filename or '').name)
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', name).strip(' .')
    return name[:120] or 'document'


def unique_path(name: str) -> Path:
    path = INBOX / name
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for number in range(1, 1000):
        candidate = INBOX / f'{stem} ({number}){suffix}'
        if not candidate.exists():
            return candidate
    raise HTTPException(409, '같은 이름의 파일이 너무 많습니다.')


def run_ingest(path: Path) -> None:
    try:
        pipeline.ingest_one(clients.qdrant(), path, None, True)
    except Exception as exc:  # 실패는 documents.error에 남기고 목록에서 보여줍니다.
        pipeline.record_failure(path, exc)


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.get('/web/search')
def web_search(q: str, top_k: int = web.TOP_K):
    """벡터 DB에서 근거를 찾지 못했을 때 채팅 서버가 호출합니다."""
    if not q.strip():
        raise HTTPException(400, '검색어가 비어 있습니다.')
    return {'query': q, 'results': web.search(q, top_k=min(max(top_k, 1), 8))}


@app.get('/documents')
def list_documents():
    with clients.connect() as connection:
        rows = connection.execute(
            """SELECT id, title, source_type, status, chunk_count, error, source_path,
                      created_at, indexed_at
               FROM documents ORDER BY created_at DESC LIMIT 300"""
        ).fetchall()
    documents = [
        {
            'id': str(row[0]),
            'title': row[1],
            'source_type': row[2],
            'status': row[3],
            'chunk_count': row[4],
            'error': row[5],
            'filename': Path(row[6]).name,
            'created_at': row[7].isoformat(),
            'indexed_at': row[8].isoformat() if row[8] else None,
        }
        for row in rows
    ]
    return {
        'documents': documents,
        'busy': any(document['status'] in ('pending', 'processing') for document in documents),
    }


@app.post('/documents')
async def upload(background: BackgroundTasks, file: UploadFile = File(...)):
    name = safe_name(file.filename)
    suffix = Path(name).suffix.lower()
    if suffix not in SUPPORTED:
        raise HTTPException(400, f'지원하지 않는 형식입니다: {suffix or "(확장자 없음)"}')
    data = await file.read(MAX_BYTES + 1)
    if not data:
        raise HTTPException(400, '빈 파일입니다.')
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f'파일이 너무 큽니다. 최대 {MAX_BYTES // 1024 // 1024}MB까지 가능합니다.')

    # 같은 내용이 이미 색인돼 있으면 파일을 또 만들지 않습니다.
    content_hash = hashlib.sha256(data).hexdigest()
    with clients.connect() as connection:
        existing = connection.execute(
            "SELECT title FROM documents WHERE content_hash = %s AND status = 'indexed'", (content_hash,)
        ).fetchone()
    if existing:
        raise HTTPException(409, f'이미 등록된 문서입니다: {existing[0]}')

    INBOX.mkdir(parents=True, exist_ok=True)
    path = unique_path(name)
    path.write_bytes(data)
    background.add_task(run_ingest, path)
    return {'filename': path.name, 'size': len(data)}


@app.post('/documents/{document_id}/retry')
def retry(background: BackgroundTasks, document_id: str):
    with clients.connect() as connection:
        row = connection.execute('SELECT source_path FROM documents WHERE id = %s', (document_id,)).fetchone()
    if not row:
        raise HTTPException(404, '문서를 찾을 수 없습니다.')
    path = Path(row[0])
    if not path.exists():
        raise HTTPException(410, '원본 파일이 없습니다. 다시 업로드해 주세요.')
    background.add_task(run_ingest, path)
    return {'ok': True}


@app.delete('/documents/{document_id}')
def delete(document_id: str):
    with clients.connect() as connection:
        row = connection.execute('SELECT source_path FROM documents WHERE id = %s', (document_id,)).fetchone()
    if not row:
        raise HTTPException(404, '문서를 찾을 수 없습니다.')
    pipeline.delete(clients.qdrant(), document_id)
    path = Path(row[0])
    # 원본을 남겨두면 다음 일괄 수집에서 되살아나므로 함께 지웁니다.
    try:
        if path.is_file() and INBOX.resolve() in path.resolve().parents:
            path.unlink()
    except OSError:
        pass
    return {'ok': True}
