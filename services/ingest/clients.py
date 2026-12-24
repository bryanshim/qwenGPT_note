"""임베딩 서버 / Qdrant / PostgreSQL 접속 헬퍼."""
import os

import httpx
import psycopg
from qdrant_client import QdrantClient, models

EMBEDDING_URL = os.environ.get('EMBEDDING_URL', 'http://embedding:8001').rstrip('/')
QDRANT_URL = os.environ.get('QDRANT_URL', 'http://qdrant:6333')
COLLECTION = os.environ.get('QDRANT_COLLECTION', 'docs')
DSN = os.environ.get(
    'DATABASE_URL',
    'postgresql://{user}:{password}@postgres:5432/{db}'.format(
        user=os.environ.get('POSTGRES_USER', 'qwen'),
        password=os.environ.get('POSTGRES_PASSWORD', 'qwen'),
        db=os.environ.get('POSTGRES_DB', 'qwen'),
    ),
)
DIM = 1024


def embed(texts: list[str], return_sparse: bool = True, timeout: float = 300.0) -> dict:
    response = httpx.post(
        f'{EMBEDDING_URL}/embed',
        json={'texts': texts, 'return_sparse': return_sparse},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()


def qdrant() -> QdrantClient:
    return QdrantClient(url=QDRANT_URL, timeout=120)


def ensure_collection(client: QdrantClient) -> None:
    if client.collection_exists(COLLECTION):
        return
    client.create_collection(
        collection_name=COLLECTION,
        vectors_config={'dense': models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
        sparse_vectors_config={'sparse': models.SparseVectorParams()},
    )
    # 문서 단위 필터/삭제를 빠르게 하기 위한 인덱스
    client.create_payload_index(COLLECTION, 'document_id', models.PayloadSchemaType.KEYWORD)


def connect():
    return psycopg.connect(DSN, autocommit=False)
