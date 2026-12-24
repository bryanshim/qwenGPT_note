-- Qwen RAG 기본 스키마: 사용자 / 대화 이력 / 문서 관리 / 권한
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- ---------- 사용자 ----------
CREATE TABLE users (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email         TEXT UNIQUE NOT NULL,
    name          TEXT NOT NULL,
    password_hash TEXT,
    role          TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE groups (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name       TEXT UNIQUE NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE user_groups (
    user_id  UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, group_id)
);

-- ---------- 대화 이력 ----------
CREATE TABLE conversations (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    UUID REFERENCES users(id) ON DELETE CASCADE,
    title      TEXT NOT NULL DEFAULT '새 대화',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_conversations_user ON conversations (user_id, updated_at DESC);

CREATE TABLE messages (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant')),
    content         TEXT NOT NULL,
    -- 답변 근거로 사용한 청크 목록 [{document_id, chunk_index, score}]
    sources         JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_messages_conversation ON messages (conversation_id, id);

-- ---------- 문서 관리 ----------
CREATE TABLE documents (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title        TEXT NOT NULL,
    source_path  TEXT NOT NULL,
    source_type  TEXT NOT NULL CHECK (source_type IN ('pdf', 'hwp', 'hwpx', 'docx', 'pptx', 'xlsx', 'txt', 'md', 'db')),
    content_hash TEXT NOT NULL,
    -- pending: 수집 대기, indexed: 벡터화 완료, failed: 실패
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'indexed', 'failed')),
    error        TEXT,
    chunk_count  INTEGER NOT NULL DEFAULT 0,
    owner_id     UUID REFERENCES users(id) ON DELETE SET NULL,
    metadata     JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    indexed_at   TIMESTAMPTZ,
    UNIQUE (content_hash)
);
CREATE INDEX idx_documents_status ON documents (status);

CREATE TABLE document_chunks (
    id          BIGSERIAL PRIMARY KEY,
    document_id UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    text        TEXT NOT NULL,
    -- Qdrant 포인트 ID (벡터 본체는 Qdrant에, 원문은 여기에 보관)
    point_id    UUID NOT NULL,
    token_count INTEGER,
    UNIQUE (document_id, chunk_index)
);
CREATE INDEX idx_chunks_point ON document_chunks (point_id);

-- ---------- 권한 ----------
CREATE TABLE document_permissions (
    id             BIGSERIAL PRIMARY KEY,
    document_id    UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    principal_type TEXT NOT NULL CHECK (principal_type IN ('user', 'group', 'public')),
    -- principal_type이 'public'이면 NULL
    principal_id   UUID,
    permission     TEXT NOT NULL DEFAULT 'read' CHECK (permission IN ('read', 'write', 'owner')),
    CHECK ((principal_type = 'public') = (principal_id IS NULL))
);
CREATE INDEX idx_permissions_principal ON document_permissions (principal_type, principal_id);

CREATE UNIQUE INDEX idx_permissions_unique
    ON document_permissions (document_id, principal_type, principal_id, permission)
    WHERE principal_id IS NOT NULL;

CREATE UNIQUE INDEX idx_permissions_public
    ON document_permissions (document_id, permission)
    WHERE principal_type = 'public';
