"""
Experience storage with citation requirements.
"""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List


# Match credentials, not ordinary words such as keyboard or tokenizer.
_CREDENTIAL = re.compile(
    r"""(?i)\b(?:[\w-]{1,64}[_-])?(?:api[_-]?key|key|password|passwd|secret|token|accessToken|clientSecret)"""
    r"""["']?\s*[:=]\s*["']?[^\s"',;}\]]"""
    r"""|\bBearer\s+[A-Za-z0-9._~+/-]+"""
    r"""|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{20,}"""
    r"""|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"""
)


class MemoryStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_db()
    
    def _init_db(self):
        """Initialize the database with required tables."""
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS experiences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo TEXT NOT NULL,
                kind TEXT NOT NULL,
                citing TEXT NOT NULL,
                "commit" TEXT NOT NULL,
                approved INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                source TEXT NOT NULL
            )
        """)
        conn.commit()
        conn.close()
    
    def save_experience(self, *, origin: str, kind: str, source: str, commit: str, 
                       approved: bool, expires_at: str | None = None, citing: str = "",
                       **kwargs) -> None:
        """
        Save an experience record with all required fields.
        
        Args:
            origin: Repository origin
            kind: Type of experience
            source: Source of the experience
            commit: Commit hash
            approved: Whether approved
            expires_at: Explicit expiration. Defaults to 90 days after insertion.
            citing: Citing information
        """
        now = datetime.now(UTC)
        if expires_at is None:
            expires_at = (now + timedelta(days=90)).isoformat()
        fields = dict(repo=origin, kind=kind, source=source, commit=commit,
                      expires_at=expires_at, citing=citing)
        if any(_CREDENTIAL.search(value) for value in fields.values()):
            raise ValueError("Secret input rejected")
        if isinstance(approved, bool):
            fields["approved"] = approved
        else:
            raise ValueError("Expected boolean approval")

        # Keep the identity check and insert in one SQLite write transaction.
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                INSERT INTO experiences
                    (repo, kind, citing, "commit", approved, expires_at, created_at, updated_at, source)
                SELECT :repo, :kind, :citing, :commit, :approved, :expires_at, :now, :now, :source
                WHERE NOT EXISTS (
                    SELECT 1 FROM experiences
                    WHERE repo=:repo AND kind=:kind AND citing=:citing
                      AND "commit"=:commit AND source=:source
                )
            """, dict(fields, now=now.isoformat()))

    def get_experiences(self, *, origin: str, kind: str, source: str, commit: str, 
                       citing: str = "") -> List[Dict[str, Any]]:
        """
        Retrieve experiences scoped to repository.
        
        Returns:
            List of experience records
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            "SELECT * FROM experiences WHERE repo=? AND kind=? AND source=? AND \"commit\"=?",
            (origin, kind, source, commit)
        )
        rows = cursor.fetchall()
        conn.close()
        
        result = []
        for row in rows:
            result.append({
                'id': row[0],
                'repo': row[1],
                'kind': row[2],
                'citing': row[3],
                'commit': row[4],
                'approved': row[5],
                'expires_at': row[6],
                'created_at': row[7],
                'updated_at': row[8],
                'source': row[9]
            })
        return result
    
    def delete_experience(self, *, origin: str, kind: str, source: str, commit: str) -> None:
        """
        Delete an experience record.
        """
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "DELETE FROM experiences WHERE repo=? AND kind=? AND source=? AND \"commit\"=?",
            (origin, kind, source, commit)
        )
        conn.commit()
        conn.close()
    
    def save_review(self, *, origin: str, kind: str, source: str, commit: str,
                   approved: bool, expires_at: str | None = None, citing: str = "") -> None:
        """Save a review experience."""
        self.save_experience(
            origin=origin, kind=kind, source=source, commit=commit,
            approved=approved, expires_at=expires_at, citing=citing,
        )
    
    def save_ci_failure(self, *, origin: str, kind: str, source: str, commit: str,
                       expires_at: str | None = None, citing: str = "") -> None:
        """Save a CI failure experience."""
        self.save_experience(
            origin=origin, kind=kind, source=source, commit=commit,
            approved=False, expires_at=expires_at, citing=citing,
        )
    
    def save_answer(self, *, origin: str, kind: str, source: str, commit: str,
                   expires_at: str | None = None, citing: str = "") -> None:
        """Save an answer experience."""
        self.save_experience(
            origin=origin, kind=kind, source=source, commit=commit,
            approved=True, expires_at=expires_at, citing=citing,
        )
    
    def save_adoption_decision(self, *, origin: str, kind: str, source: str, commit: str,
                              expires_at: str | None = None, citing: str = "") -> None:
        """Save an adoption decision experience."""
        self.save_experience(
            origin=origin, kind=kind, source=source, commit=commit,
            approved=True, expires_at=expires_at, citing=citing,
        )
    
    def save_verified_fix(self, *, origin: str, kind: str, source: str, commit: str,
                         expires_at: str | None = None, citing: str = "") -> None:
        """Save a verified fix experience."""
        self.save_experience(
            origin=origin, kind=kind, source=source, commit=commit,
            approved=True, expires_at=expires_at, citing=citing,
        )