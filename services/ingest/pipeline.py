"""문서 수집 파이프라인: 추출 → 분할 → 벡터화 → Qdrant 적재 + PostgreSQL 기록.

사용법:
    python pipeline.py init                 # Qdrant 컬렉션 생성
    python pipeline.py ingest [경로]        # 디렉터리/파일 수집 (기본: /data/inbox)
    python pipeline.py status               # 수집 현황
    python pipeline.py delete <문서ID>      # 문서와 벡터 삭제
"""
import argparse
import hashlib
import sys
import uuid
from pathlib import Path

from qdrant_client import models

import clients
from chunker import split
from extractors import SUPPORTED, extract

INBOX = Path('/data/inbox')
BATCH = 16


def main() -> int:
    parser = argparse.ArgumentParser(description='문서 수집 파이프라인')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init')
    ingest_parser = sub.add_parser('ingest')
    ingest_parser.add_argument('path', nargs='?', default=str(INBOX))
    ingest_parser.add_argument('--owner', help='소유자 사용자 ID(UUID)')
    ingest_parser.add_argument('--public', action='store_true', help='전체 공개 권한 부여')
    sub.add_parser('status')
    delete_parser = sub.add_parser('delete')
    delete_parser.add_argument('document_id')
    args = parser.parse_args()

    client = clients.qdrant()
    if args.command == 'init':
        clients.ensure_collection(client)
        print(f'컬렉션 준비 완료: {clients.COLLECTION}')
        return 0
    if args.command == 'status':
        return status(client)
    if args.command == 'delete':
        return delete(client, args.document_id)
    return ingest(client, Path(args.path), args.owner, args.public)


def status(client) -> int:
    with clients.connect() as connection:
        rows = connection.execute(
            'SELECT status, count(*), coalesce(sum(chunk_count), 0) FROM documents GROUP BY status ORDER BY status'
        ).fetchall()
    for state, count, chunks in rows:
        print(f'{state:<11} 문서 {count:>4}건  청크 {chunks:>6}개')
    if client.collection_exists(clients.COLLECTION):
        print(f'Qdrant 포인트: {client.count(clients.COLLECTION).count}개')
    return 0


def delete(client, document_id: str) -> int:
    client.delete(
        clients.COLLECTION,
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[models.FieldCondition(key='document_id', match=models.MatchValue(value=document_id))]
            )
        ),
    )
    with clients.connect() as connection:
        connection.execute('DELETE FROM documents WHERE id = %s', (document_id,))
        connection.commit()
    print(f'삭제 완료: {document_id}')
    return 0


def ingest(client, target: Path, owner, public: bool) -> int:
    clients.ensure_collection(client)
    files = [target] if target.is_file() else sorted(p for p in target.rglob('*') if p.suffix.lower() in SUPPORTED)
    if not files:
        print(f'수집할 문서가 없습니다: {target}')
        return 0

    succeeded = failed = skipped = 0
    for path in files:
        try:
            result = ingest_one(client, path, owner, public)
        except Exception as exc:  # 한 건이 실패해도 나머지는 계속 처리합니다.
            failed += 1
            record_failure(path, exc)
            print(f'  x {path.name}: {exc}', file=sys.stderr)
            continue
        if result is None:
            skipped += 1
            print(f'  - {path.name}: 이미 수집된 문서')
        else:
            succeeded += 1
            print(f'  o {path.name}: 청크 {result}개')
    print(f'\n완료 — 성공 {succeeded} / 건너뜀 {skipped} / 실패 {failed}')
    return 1 if failed else 0


def ingest_one(client, path: Path, owner, public: bool):
    raw = path.read_bytes()
    content_hash = hashlib.sha256(raw).hexdigest()
    source_type = SUPPORTED[path.suffix.lower()]

    with clients.connect() as connection:
        existing = connection.execute(
            'SELECT id, status FROM documents WHERE content_hash = %s', (content_hash,)
        ).fetchone()
        if existing and existing[1] == 'indexed':
            return None
        document_id = existing[0] if existing else uuid.uuid4()
        connection.execute(
            """INSERT INTO documents (id, title, source_path, source_type, content_hash, status, owner_id)
               VALUES (%s, %s, %s, %s, %s, 'processing', %s)
               ON CONFLICT (content_hash) DO UPDATE SET status = 'processing', error = NULL""",
            (document_id, path.stem, str(path), source_type, content_hash, owner),
        )
        connection.commit()

    text = extract(path)
    if not text:
        raise ValueError('추출된 텍스트가 없습니다. (스캔 PDF라면 OCR이 필요합니다)')
    chunks = split(text)
    if not chunks:
        raise ValueError('분할된 청크가 없습니다.')
    warning = thin_text_warning(source_type, len(raw), len(text))

    points, records = [], []
    for start in range(0, len(chunks), BATCH):
        batch = chunks[start:start + BATCH]
        vectors = clients.embed(batch)
        for offset, chunk in enumerate(batch):
            index = start + offset
            point_id = str(uuid.uuid4())
            vector = {'dense': vectors['dense'][offset]}
            weights = vectors.get('sparse', [{}] * len(batch))[offset]
            if weights:
                vector['sparse'] = models.SparseVector(
                    indices=[int(key) for key in weights], values=[float(value) for value in weights.values()]
                )
            points.append(
                models.PointStruct(
                    id=point_id,
                    vector=vector,
                    payload={
                        'document_id': str(document_id),
                        'chunk_index': index,
                        'title': path.stem,
                        'source_type': source_type,
                        'text': chunk,
                    },
                )
            )
            records.append((document_id, index, chunk, point_id, len(chunk)))

    client.upsert(clients.COLLECTION, points=points, wait=True)
    with clients.connect() as connection:
        connection.execute('DELETE FROM document_chunks WHERE document_id = %s', (document_id,))
        with connection.cursor() as cursor:
            cursor.executemany(
                'INSERT INTO document_chunks (document_id, chunk_index, text, point_id, token_count)'
                ' VALUES (%s, %s, %s, %s, %s)',
                records,
            )
        connection.execute(
            "UPDATE documents SET status = 'indexed', chunk_count = %s, indexed_at = now(), error = %s"
            ' WHERE id = %s',
            (len(chunks), warning, document_id),
        )
        if public:
            connection.execute(
                """INSERT INTO document_permissions (document_id, principal_type, principal_id, permission)
                   VALUES (%s, 'public', NULL, 'read') ON CONFLICT DO NOTHING""",
                (document_id,),
            )
        connection.commit()
    return len(chunks)


def thin_text_warning(source_type: str, file_bytes: int, text_length: int):
    """파일 크기에 비해 추출된 글자가 너무 적으면 스캔/이미지 문서로 보고 경고합니다.

    색인은 그대로 두되, 화면에서 OCR이 필요하다는 사실을 알 수 있게 합니다.
    """
    if source_type not in ('pdf', 'hwp', 'hwpx', 'docx') or file_bytes < 200_000:
        return None
    if text_length >= file_bytes / 2000:
        return None
    return (f'텍스트가 {text_length}자만 추출되었습니다. 내용이 이미지로 들어간 문서로 보입니다. '
            '원본(PPTX/DOCX/HWP)을 올리거나 OCR을 거쳐야 검색에 제대로 잡힙니다.')


def record_failure(path: Path, exc: Exception) -> None:
    try:
        with clients.connect() as connection:
            connection.execute(
                "UPDATE documents SET status = 'failed', error = %s WHERE source_path = %s",
                (str(exc)[:500], str(path)),
            )
            connection.commit()
    except Exception:
        pass


if __name__ == '__main__':
    raise SystemExit(main())
