CREATE TABLE IF NOT EXISTS worker_progress (
    task_id TEXT PRIMARY KEY REFERENCES worker_tasks(id) ON DELETE CASCADE,
    phase TEXT NOT NULL,
    event_count INTEGER NOT NULL,
    agent_states TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
