CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    resume_state TEXT,
    source_event_id TEXT NOT NULL,
    thread_key TEXT NOT NULL,
    repo TEXT,
    branch TEXT,
    worktree TEXT,
    requirements_version INTEGER NOT NULL DEFAULT 0,
    current_step TEXT,
    next_action TEXT,
    checkpoint TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    cost_budget REAL,
    approval_scope TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_thread ON jobs(thread_key, state);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    thread_key TEXT NOT NULL,
    job_id TEXT REFERENCES jobs(job_id),
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cursors (
    source TEXT PRIMARY KEY,
    cursor TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    effect_key TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    action_type TEXT NOT NULL,
    target TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    remote_ref TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);
