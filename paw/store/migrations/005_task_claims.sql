CREATE TABLE IF NOT EXISTS task_claims (
    task_id TEXT PRIMARY KEY REFERENCES worker_tasks(id) ON DELETE CASCADE,
    owner TEXT NOT NULL
);

-- The old runner could store the same scheduler task under multiple provider modes.
CREATE VIEW IF NOT EXISTS current_worker_tasks AS
SELECT t.rowid AS task_order, t.* FROM worker_tasks t
WHERE t.rowid = (
    SELECT candidate.rowid FROM worker_tasks candidate WHERE candidate.task_key = t.task_key
    ORDER BY (candidate.backend = 'local-queue') DESC, candidate.rowid DESC LIMIT 1
);
