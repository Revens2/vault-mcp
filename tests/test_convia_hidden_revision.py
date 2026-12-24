"""Regression : une revision disque plus recente ne doit jamais rester cachee
apres `mark_done` d'une version anterieure (cas des 59 revisions 2026-10-09)."""
import importlib
from pathlib import Path


def _setup(tmp_path, monkeypatch):
    raw = tmp_path / "ConvIA"
    (raw / "Claude-CLI").mkdir(parents=True)
    monkeypatch.setenv("CONVIA_QUEUE_DB", str(tmp_path / "q.db"))
    monkeypatch.setenv("CONVIA_RAW_ROOT", str(raw))
    monkeypatch.setenv("CONVIA_MIRROR_ROOT", str(tmp_path / "mirror"))
    import vault_mcp.convia_queue as q
    q = importlib.reload(q)
    return q, raw / "Claude-CLI" / "2026-10-09_conv_abcd1234.md"


def test_newer_revision_revealed_after_old_mark_done(tmp_path, monkeypatch):
    q, f = _setup(tmp_path, monkeypatch)
    f.write_text("---\nsession_id: s1\n---\nv1\n", encoding="utf-8")
    q.scan()
    rel = q.list_pending(limit=5)[0].source_path
    h1 = q.list_pending(limit=5)[0].source_hash
    f.write_text("---\nsession_id: s1\n---\nv1 puis v2 plus longue\n", encoding="utf-8")
    q.scan()
    h2 = q.list_pending(limit=5)[0].source_hash
    assert h2 != h1
    q.mark_done(rel, h1, "raw/assets/ConvIA-Analysis/x__analyse.md")  # analyse tardive de v1
    assert q.pending_count() == 0          # comportement historique : v2 cachee
    stats = q.scan()
    assert stats.get("revelees") == 1
    items = q.list_pending(limit=5)
    assert [i.source_hash for i in items] == [h2]
    stats = q.scan()                        # idempotent
    assert stats.get("revelees", 0) == 0 and q.pending_count() == 1


def test_flip_flop_back_to_analysed_revision_not_requeued(tmp_path, monkeypatch):
    q, f = _setup(tmp_path, monkeypatch)
    f.write_text("A\n", encoding="utf-8")
    q.scan()
    it = q.list_pending(limit=5)[0]
    q.mark_done(it.source_path, it.source_hash, "raw/assets/ConvIA-Analysis/x__analyse.md")
    f.write_text("B\n", encoding="utf-8")
    q.scan()
    assert q.pending_count() == 1
    f.write_text("A\n", encoding="utf-8")   # retour a la revision deja analysee
    q.scan()
    assert q.pending_count() == 0
