BEGIN;

CREATE TABLE alembic_version (
    version_num VARCHAR(32) NOT NULL, 
    CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);

-- Running upgrade  -> 0001_initial

CREATE EXTENSION IF NOT EXISTS vector;

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

CREATE TYPE repository_status AS ENUM ('registered', 'indexing', 'indexed', 'index_failed');

CREATE TABLE repositories (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    name VARCHAR(255) NOT NULL, 
    source_path VARCHAR(1024) NOT NULL, 
    default_branch VARCHAR(255), 
    status repository_status, 
    active_revision_id UUID, 
    remote_url VARCHAR(1024), 
    description TEXT, 
    language VARCHAR(64), 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id)
);

CREATE INDEX ix_repositories_owner_id ON repositories (owner_id);

CREATE TABLE repository_revisions (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    repository_id UUID NOT NULL, 
    commit_sha VARCHAR(64) NOT NULL, 
    parser_version VARCHAR(32) NOT NULL, 
    embedding_model VARCHAR(128) NOT NULL, 
    embedding_dim INTEGER NOT NULL, 
    file_count INTEGER, 
    symbol_count INTEGER, 
    chunk_count INTEGER, 
    indexed_at TIMESTAMP WITH TIME ZONE, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    CONSTRAINT uq_revision_commit UNIQUE (repository_id, commit_sha, parser_version), 
    FOREIGN KEY(repository_id) REFERENCES repositories (id)
);

CREATE INDEX ix_repository_revisions_repository_id ON repository_revisions (repository_id);

CREATE INDEX ix_repository_revisions_owner_id ON repository_revisions (owner_id);

CREATE TABLE files (
    id UUID NOT NULL, 
    revision_id UUID NOT NULL, 
    path VARCHAR(1024) NOT NULL, 
    language VARCHAR(64), 
    content_hash VARCHAR(64) NOT NULL, 
    size INTEGER, 
    is_binary BOOLEAN, 
    PRIMARY KEY (id), 
    UNIQUE (revision_id, path), 
    FOREIGN KEY(revision_id) REFERENCES repository_revisions (id)
);

CREATE INDEX ix_files_revision_id ON files (revision_id);

CREATE TYPE symbol_kind AS ENUM ('function', 'method', 'class', 'variable', 'import', 'module');

CREATE TABLE symbols (
    id UUID NOT NULL, 
    revision_id UUID NOT NULL, 
    file_path VARCHAR(1024) NOT NULL, 
    kind symbol_kind NOT NULL, 
    name VARCHAR(255) NOT NULL, 
    qualified_name VARCHAR(1024) NOT NULL, 
    span TEXT NOT NULL, 
    signature TEXT, 
    docstring TEXT, 
    PRIMARY KEY (id), 
    FOREIGN KEY(revision_id) REFERENCES repository_revisions (id)
);

CREATE INDEX ix_symbols_revision_id ON symbols (revision_id);

CREATE TYPE edge_type AS ENUM ('defines', 'references', 'calls', 'inherits', 'imports');

CREATE TABLE symbol_edges (
    id UUID NOT NULL, 
    revision_id UUID NOT NULL, 
    source_symbol_id UUID NOT NULL, 
    target_key VARCHAR(1024) NOT NULL, 
    edge_type edge_type NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (revision_id, source_symbol_id, target_key, edge_type), 
    FOREIGN KEY(revision_id) REFERENCES repository_revisions (id), 
    FOREIGN KEY(source_symbol_id) REFERENCES symbols (id)
);

CREATE INDEX ix_symbol_edges_revision_id ON symbol_edges (revision_id);

CREATE INDEX ix_symbol_edges_source_symbol_id ON symbol_edges (source_symbol_id);

CREATE TABLE code_chunks (
    id UUID NOT NULL, 
    revision_id UUID NOT NULL, 
    file_path VARCHAR(1024) NOT NULL, 
    symbol_id UUID, 
    chunk_type VARCHAR(64) NOT NULL, 
    text TEXT NOT NULL, 
    token_count INTEGER, 
    embedding VECTOR(1536), 
    start_line INTEGER NOT NULL, 
    end_line INTEGER NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(revision_id) REFERENCES repository_revisions (id), 
    FOREIGN KEY(symbol_id) REFERENCES symbols (id)
);

CREATE INDEX ix_code_chunks_revision_id ON code_chunks (revision_id);

CREATE TYPE task_type AS ENUM ('code_question', 'bug_fix', 'small_feature');

CREATE TYPE task_status AS ENUM ('open', 'in_progress', 'completed', 'cancelled');

CREATE TABLE tasks (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    repository_id UUID NOT NULL, 
    task_type task_type NOT NULL, 
    title VARCHAR(500) NOT NULL, 
    request TEXT NOT NULL, 
    constraints JSONB, 
    status task_status, 
    priority INTEGER, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(repository_id) REFERENCES repositories (id)
);

CREATE INDEX ix_tasks_repository_id ON tasks (repository_id);

CREATE INDEX ix_tasks_owner_id ON tasks (owner_id);

CREATE TYPE run_status AS ENUM ('queued', 'running', 'waiting_approval', 'paused', 'succeeded', 'failed', 'cancelled');

CREATE TABLE runs (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    task_id UUID NOT NULL, 
    graph_key VARCHAR(128) NOT NULL, 
    graph_version VARCHAR(32) NOT NULL, 
    langgraph_thread_id VARCHAR(255) NOT NULL, 
    status run_status, 
    mode VARCHAR(64) NOT NULL, 
    base_revision VARCHAR(64), 
    budgets JSONB, 
    usage JSONB, 
    error_message TEXT, 
    cancel_requested_at TIMESTAMP WITH TIME ZONE, 
    version INTEGER, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(task_id) REFERENCES tasks (id)
);

CREATE INDEX ix_runs_task_id ON runs (task_id);

CREATE INDEX ix_runs_owner_id ON runs (owner_id);

CREATE TYPE bg_task_status AS ENUM ('pending', 'running', 'succeeded', 'failed', 'retrying');

CREATE TABLE background_tasks (
    id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    celery_task_id VARCHAR(255) NOT NULL, 
    kind VARCHAR(64) NOT NULL, 
    status bg_task_status, 
    attempts INTEGER, 
    max_attempts INTEGER, 
    last_error TEXT, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_background_tasks_run_id ON background_tasks (run_id);

CREATE TYPE node_status AS ENUM ('pending', 'ready', 'running', 'succeeded', 'failed', 'skipped', 'waiting');

CREATE TABLE node_executions (
    id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    node_key VARCHAR(128) NOT NULL, 
    node_label VARCHAR(256) NOT NULL, 
    attempt_no INTEGER, 
    status node_status, 
    input_ref VARCHAR(255), 
    output_ref VARCHAR(255), 
    started_at TIMESTAMP WITH TIME ZONE, 
    completed_at TIMESTAMP WITH TIME ZONE, 
    duration_ms INTEGER, 
    token_usage INTEGER, 
    error_message TEXT, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_node_executions_run_id ON node_executions (run_id);

CREATE TABLE run_events (
    id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    seq BIGINT NOT NULL, 
    event_type VARCHAR(128) NOT NULL, 
    payload JSONB, 
    visibility VARCHAR(32), 
    schema_version INTEGER, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    CONSTRAINT uq_run_event_seq UNIQUE (run_id, seq), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_run_events_run_id ON run_events (run_id);

CREATE TYPE tool_call_status AS ENUM ('pending', 'running', 'succeeded', 'failed', 'rejected');

CREATE TABLE tool_calls (
    id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    node_execution_id UUID, 
    tool_name VARCHAR(255) NOT NULL, 
    risk VARCHAR(32) NOT NULL, 
    args_redacted JSONB, 
    status tool_call_status, 
    result_summary TEXT, 
    duration_ms INTEGER, 
    idempotency_key VARCHAR(255), 
    started_at TIMESTAMP WITH TIME ZONE, 
    completed_at TIMESTAMP WITH TIME ZONE, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id), 
    FOREIGN KEY(node_execution_id) REFERENCES node_executions (id)
);

CREATE INDEX ix_tool_calls_run_id ON tool_calls (run_id);

CREATE TYPE approval_status AS ENUM ('pending', 'approved', 'rejected', 'expired');

CREATE TABLE approvals (
    id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    action_hash VARCHAR(64) NOT NULL, 
    action_description TEXT NOT NULL, 
    risk_level VARCHAR(32) NOT NULL, 
    status approval_status, 
    requested_by VARCHAR(128) NOT NULL, 
    decided_by VARCHAR(128), 
    decision_reason TEXT, 
    scope_json JSONB, 
    decided_at TIMESTAMP WITH TIME ZONE, 
    expires_at TIMESTAMP WITH TIME ZONE, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id), 
    UNIQUE (action_hash)
);

CREATE INDEX ix_approvals_run_id ON approvals (run_id);

CREATE TABLE artifacts (
    id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    artifact_type VARCHAR(64) NOT NULL, 
    uri VARCHAR(1024) NOT NULL, 
    sha256 VARCHAR(64) NOT NULL, 
    size_bytes INTEGER, 
    metadata JSONB, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_artifacts_run_id ON artifacts (run_id);

CREATE TABLE outbox_messages (
    id UUID NOT NULL, 
    topic VARCHAR(128) NOT NULL, 
    key VARCHAR(255) NOT NULL, 
    payload JSONB, 
    published_at TIMESTAMP WITH TIME ZONE, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id)
);

CREATE INDEX ix_outbox_messages_topic ON outbox_messages (topic);

CREATE TYPE memory_type AS ENUM ('episodic', 'semantic', 'procedural', 'preference');

CREATE TYPE memory_status AS ENUM ('active', 'superseded', 'invalidated', 'deleted');

CREATE TABLE memories (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    scope_type VARCHAR(32) NOT NULL, 
    scope_id UUID NOT NULL, 
    repository_id UUID, 
    memory_type memory_type NOT NULL, 
    status memory_status, 
    title VARCHAR(500) NOT NULL, 
    content TEXT NOT NULL, 
    normalized_key VARCHAR(512), 
    tags JSONB, 
    embedding VECTOR(1536), 
    embedding_model VARCHAR(128), 
    confidence FLOAT, 
    importance FLOAT, 
    evidence_count INTEGER, 
    positive_feedback INTEGER, 
    negative_feedback INTEGER, 
    valid_from_revision VARCHAR(64), 
    valid_until_revision VARCHAR(64), 
    expires_at TIMESTAMP WITH TIME ZONE, 
    last_verified_at TIMESTAMP WITH TIME ZONE, 
    last_accessed_at TIMESTAMP WITH TIME ZONE, 
    access_count INTEGER, 
    supersedes_id UUID, 
    content_hash VARCHAR(64) NOT NULL, 
    schema_version INTEGER, 
    created_by VARCHAR(32) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    deleted_at TIMESTAMP WITH TIME ZONE, 
    PRIMARY KEY (id), 
    FOREIGN KEY(supersedes_id) REFERENCES memories (id)
);

CREATE INDEX ix_memories_owner_id ON memories (owner_id);

CREATE TYPE candidate_status AS ENUM ('proposed', 'validating', 'promoted', 'rejected', 'needs_human');

CREATE TABLE memory_candidates (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    node_execution_id UUID, 
    scope_type VARCHAR(32) NOT NULL, 
    scope_id UUID NOT NULL, 
    repository_id UUID, 
    proposed_type memory_type NOT NULL, 
    title VARCHAR(500) NOT NULL, 
    content TEXT NOT NULL, 
    normalized_key VARCHAR(512), 
    confidence FLOAT, 
    extraction_reason TEXT, 
    evidence_refs JSONB, 
    status candidate_status, 
    duplicate_of UUID, 
    conflicts_with JSONB, 
    review_notes TEXT, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    decided_at TIMESTAMP WITH TIME ZONE, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_memory_candidates_owner_id ON memory_candidates (owner_id);

CREATE TABLE memory_usage (
    id UUID NOT NULL, 
    memory_id UUID NOT NULL, 
    run_id UUID NOT NULL, 
    node_execution_id UUID, 
    retrieval_rank INTEGER, 
    retrieval_score FLOAT, 
    included_in_context BOOLEAN, 
    cited_in_output BOOLEAN, 
    usefulness_feedback INTEGER, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(memory_id) REFERENCES memories (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_memory_usage_memory_id ON memory_usage (memory_id);

CREATE TABLE evaluation_suites (
    id UUID NOT NULL, 
    owner_id UUID NOT NULL, 
    name VARCHAR(255) NOT NULL, 
    description TEXT, 
    metrics JSONB, 
    case_count INTEGER, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id)
);

CREATE INDEX ix_evaluation_suites_owner_id ON evaluation_suites (owner_id);

CREATE TABLE evaluation_cases (
    id UUID NOT NULL, 
    suite_id UUID NOT NULL, 
    name VARCHAR(255) NOT NULL, 
    task_type VARCHAR(64) NOT NULL, 
    task_request TEXT NOT NULL, 
    golden_standard JSONB, 
    constraints JSONB, 
    expected_verdict VARCHAR(32), 
    "order" INTEGER, 
    PRIMARY KEY (id), 
    FOREIGN KEY(suite_id) REFERENCES evaluation_suites (id)
);

CREATE INDEX ix_evaluation_cases_suite_id ON evaluation_cases (suite_id);

CREATE TYPE eval_run_status AS ENUM ('pending', 'running', 'completed', 'failed');

CREATE TABLE evaluation_runs (
    id UUID NOT NULL, 
    suite_id UUID NOT NULL, 
    graph_version VARCHAR(64) NOT NULL, 
    prompt_version VARCHAR(64) NOT NULL, 
    status eval_run_status, 
    summary JSONB, 
    started_at TIMESTAMP WITH TIME ZONE, 
    completed_at TIMESTAMP WITH TIME ZONE, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(suite_id) REFERENCES evaluation_suites (id)
);

CREATE INDEX ix_evaluation_runs_suite_id ON evaluation_runs (suite_id);

CREATE TABLE evaluation_results (
    id UUID NOT NULL, 
    eval_run_id UUID NOT NULL, 
    case_id UUID NOT NULL, 
    passed BOOLEAN, 
    verdict VARCHAR(32) NOT NULL, 
    score FLOAT, 
    details JSONB, 
    usage JSONB, 
    error_message TEXT, 
    run_id UUID, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(eval_run_id) REFERENCES evaluation_runs (id), 
    FOREIGN KEY(case_id) REFERENCES evaluation_cases (id), 
    FOREIGN KEY(run_id) REFERENCES runs (id)
);

CREATE INDEX ix_evaluation_results_eval_run_id ON evaluation_results (eval_run_id);

CREATE INDEX ix_run_events_cursor ON run_events (run_id, seq ASC);

CREATE INDEX ix_memories_scope ON memories (owner_id, scope_type, scope_id, status);

CREATE INDEX ix_memories_repo_type ON memories (repository_id, memory_type, status);

CREATE INDEX ix_symbols_qualified_name ON symbols (revision_id, qualified_name);

INSERT INTO alembic_version (version_num) VALUES ('0001_initial') RETURNING alembic_version.version_num;

-- Running upgrade 0001_initial -> 0002_indexes

ALTER TABLE approvals ADD COLUMN created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL;

ALTER TABLE approvals ADD COLUMN updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL;

CREATE INDEX ix_approvals_status ON approvals (status);

CREATE INDEX IF NOT EXISTS ix_code_chunks_fts
        ON code_chunks
        USING gin (to_tsvector('simple', text));

DO $$
        BEGIN
            CREATE INDEX IF NOT EXISTS ix_code_chunks_embedding_hnsw
            ON code_chunks
            USING hnsw (embedding vector_cosine_ops);
        EXCEPTION WHEN OTHERS THEN
            -- pgvector 版本过旧或索引参数不支持时跳过，检索仍可工作（精确扫描）
            RAISE NOTICE 'skip hnsw index: %', SQLERRM;
        END
        $$;

UPDATE alembic_version SET version_num='0002_indexes' WHERE alembic_version.version_num = '0001_initial';

-- Running upgrade 0002_indexes -> 0003_run_lease

ALTER TABLE runs ADD COLUMN lease_owner VARCHAR(128);

ALTER TABLE runs ADD COLUMN lease_expires_at TIMESTAMP WITH TIME ZONE;

CREATE INDEX ix_runs_lease_owner ON runs (lease_owner);

UPDATE alembic_version SET version_num='0003_run_lease' WHERE alembic_version.version_num = '0002_indexes';

-- Running upgrade 0003_run_lease -> 0004_performance_indexes

CREATE INDEX IF NOT EXISTS ix_outbox_messages_unpublished
        ON outbox_messages (created_at ASC)
        WHERE published_at IS NULL;

CREATE INDEX IF NOT EXISTS ix_memories_fts
        ON memories
        USING gin (to_tsvector('simple', (title || ' ' || content)));

DO $$
        BEGIN
            CREATE INDEX IF NOT EXISTS ix_memories_embedding_hnsw
            ON memories
            USING hnsw (embedding vector_cosine_ops);
        EXCEPTION WHEN OTHERS THEN
            RAISE NOTICE 'skip memories hnsw index: %', SQLERRM;
        END
        $$;

CREATE INDEX IF NOT EXISTS ix_memories_owner_norm_key
        ON memories (owner_id, normalized_key)
        WHERE normalized_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_code_chunks_symbol_id
        ON code_chunks (symbol_id)
        WHERE symbol_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_runs_task_created
        ON runs (task_id, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_runs_status_created
        ON runs (status, created_at DESC);

UPDATE alembic_version SET version_num='0004_performance_indexes' WHERE alembic_version.version_num = '0003_run_lease';

COMMIT;

