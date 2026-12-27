CREATE TABLE IF NOT EXISTS worker_tasks (
    id TEXT PRIMARY KEY,
    task_key TEXT NOT NULL,
    backend TEXT NOT NULL,
    profile TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    workspace TEXT,
    priority INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    deadline REAL,
    output TEXT NOT NULL DEFAULT '',
    UNIQUE (task_key, backend)
);

CREATE INDEX IF NOT EXISTS worker_tasks_queue
    ON worker_tasks (backend, state, priority DESC);
