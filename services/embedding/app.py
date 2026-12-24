"""BGE-M3 임베딩 서버. dense(1024차원)와 sparse 가중치를 함께 제공합니다."""
import os

from fastapi import FastAPI, HTTPException
from FlagEmbedding import BGEM3FlagModel
from pydantic import BaseModel, Field

MODEL_NAME = os.environ.get('EMBEDDING_MODEL', 'BAAI/bge-m3')
DEVICE = os.environ.get('EMBEDDING_DEVICE', 'cpu')
BATCH_SIZE = int(os.environ.get('EMBEDDING_BATCH_SIZE', '8'))
MAX_LENGTH = int(os.environ.get('EMBEDDING_MAX_LENGTH', '1024'))
MAX_TEXTS = int(os.environ.get('EMBEDDING_MAX_TEXTS', '64'))
DIM = 1024

app = FastAPI(title='BGE-M3 Embedding', version='1.0')
model = None


class EmbedRequest(BaseModel):
    texts: list[str] = Field(min_length=1)
    return_sparse: bool = False


@app.on_event('startup')
def load_model():
    global model
    # 최초 기동 시 모델(약 2.2GB)을 내려받아 /models 볼륨에 캐시합니다.
    model = BGEM3FlagModel(MODEL_NAME, use_fp16=DEVICE.startswith('cuda'), devices=DEVICE)


@app.get('/health')
def health():
    return {'status': 'ok' if model else 'loading', 'model': MODEL_NAME, 'device': DEVICE, 'dim': DIM}


@app.post('/embed')
def embed(request: EmbedRequest):
    if model is None:
        raise HTTPException(503, '모델을 불러오는 중입니다.')
    if len(request.texts) > MAX_TEXTS:
        raise HTTPException(413, f'한 번에 최대 {MAX_TEXTS}개까지 처리합니다.')
    if any(not text.strip() for text in request.texts):
        raise HTTPException(400, '빈 문자열은 임베딩할 수 없습니다.')
    output = model.encode(
        request.texts,
        batch_size=BATCH_SIZE,
        max_length=MAX_LENGTH,
        return_dense=True,
        return_sparse=request.return_sparse,
        return_colbert_vecs=False,
    )
    response = {'model': MODEL_NAME, 'dim': DIM, 'dense': [vector.tolist() for vector in output['dense_vecs']]}
    if request.return_sparse:
        # {토큰ID: 가중치} 형태. Qdrant sparse 벡터로 그대로 올릴 수 있습니다.
        response['sparse'] = [{str(key): float(value) for key, value in weights.items()} for weights in output['lexical_weights']]
    return response
