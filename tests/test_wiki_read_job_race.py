"""Regression : read_job sur bail expire ne doit pas ecraser un bail reattribue."""
import sqlite3
from vault_mcp import wiki_jobs as wj


def test_expired_read_does_not_clobber_new_lease(monkeypatch, tmp_path):
    db = tmp_path / "wj.db"
    monkeypatch.setattr(wj, "DB_PATH", db, raising=False)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE wiki_jobs (job_id TEXT PRIMARY KEY, status TEXT, lease_id TEXT,"
                 " expires_at INTEGER, updated_at TEXT, route TEXT, source TEXT)")
    conn.execute("INSERT INTO wiki_jobs VALUES ('j1','leased','OLD',1,'',NULL,'s')")
    conn.commit()
    real_connect = wj.connect

    class Racy:
        """Simule un claim concurrent entre le SELECT et l'UPDATE de read_job."""
        def __init__(self):
            self.c = sqlite3.connect(db)
            self.c.row_factory = sqlite3.Row
        def execute(self, sql, params=()):
            if sql.lstrip().startswith("UPDATE"):
                other = sqlite3.connect(db)
                other.execute("UPDATE wiki_jobs SET lease_id='NEW', expires_at=9999999999 WHERE job_id='j1'")
                other.commit()
                other.close()
            return self.c.execute(sql, params)
        def commit(self):
            self.c.commit()
        def close(self):
            self.c.close()

    monkeypatch.setattr(wj, "connect", lambda: Racy())
    try:
        wj.read_job("j1", "OLD")
    except wj.WikiJobsError as e:
        assert "lease-expired" in str(e)
    monkeypatch.setattr(wj, "connect", real_connect)
    row = sqlite3.connect(db).execute("SELECT status, lease_id FROM wiki_jobs").fetchone()
    assert row == ("leased", "NEW")
