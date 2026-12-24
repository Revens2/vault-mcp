"""Phase D3 (2026-10-30) : sessions de bruit exclues, familles de conversations reduites."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from vault_mcp.selection import cle_famille, indexable, notes, retenu


@pytest.mark.parametrize(
    "chemin",
    [
        "raw/assets/ConvIA/OpenCode/2026-08-04_verify-vault-access-obsidian-context-retriever-s_ses_0339.md",
        "raw/assets/ConvIA/OpenCode/2026-08-04_find-opencode-latest-release-web-researcher-suba_ses_0339.md",
        "raw/assets/ConvIA-Analysis/Claude-CLI/2026-07-17_local-command-caveat-caveat-the-messages-below-w_78480131__analyse.md",
    ],
)
def test_sessions_de_bruit_exclues(chemin: str) -> None:
    assert not indexable(chemin)


@pytest.mark.parametrize(
    "chemin",
    [
        # Caveat BRUT : decide par la taille dans notes()/retenu(), pas par le chemin.
        "raw/assets/ConvIA/Claude-CLI/2026-07-17_Local-Command-Caveat_78480131.md",
        "notes/agents/web-researcher.md",
        "wiki/entities/obsidian-context-retriever.md",
        "raw/assets/ConvIA/Claude-CLI/2026-10-29_pause-du-transcript_171f5edf.md",
    ],
)
def test_hors_convia_ou_autre_titre_reste_indexable(chemin: str) -> None:
    assert indexable(chemin)


def test_cle_famille() -> None:
    a = "raw/assets/ConvIA/Claude-CLI/2026-09-20_question-sata_8fbb0de7.md"
    b = "raw/assets/ConvIA/Claude-CLI/2026-09-20_question-sata_145b7709.md"
    assert cle_famille(a) == cle_famille(b) is not None
    # Un autre dossier = une autre famille.
    assert cle_famille(a) != cle_famille(a.replace("Claude-CLI", "Codex"))
    an = "raw/assets/ConvIA-Analysis/Claude-CLI/2026-07-17_x_78480131__analyse.md"
    assert cle_famille(an) == cle_famille(an.replace("78480131", "e6a6de29"))
    assert cle_famille(an) != cle_famille("raw/assets/ConvIA-Analysis/Claude-CLI/2026-07-17_x.md")
    # wiki/sources : la forme sans suffixe rejoint ses variantes.
    s = "wiki/sources/self-hosted-secrets-vault-pour-agents-ia"
    assert (
        cle_famille(f"{s}.md") == cle_famille(f"{s}-fbe2f57a.md") == cle_famille(f"{s}-a0f17304.md")
    )
    # Une date n est pas un hash ; le canon n est jamais concerne.
    assert cle_famille("wiki/sources/rapport-20261030.md") != cle_famille("wiki/sources/rapport.md")
    assert cle_famille("notes/x_8fbb0de7.md") is None


def _ecrire(racine: Path, relatif: str, mtime: int, taille: int = 1_000) -> None:
    f = racine / relatif
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x" * taille, encoding="utf-8")
    os.utime(f, (mtime, mtime))


def test_notes_garde_le_plus_recent_de_chaque_famille(tmp_path: Path) -> None:
    d = "raw/assets/ConvIA/Claude-CLI"
    _ecrire(tmp_path, f"{d}/2026-09-20_q_8fbb0de7.md", 1_000)
    _ecrire(tmp_path, f"{d}/2026-09-20_q_145b7709.md", 3_000)
    _ecrire(tmp_path, f"{d}/2026-09-20_q_f4ecc38a.md", 2_000)
    _ecrire(tmp_path, f"{d}/2026-09-21_autre_0cca3063.md", 1_000)
    # Meme titre, meme jour, taille differente : une AUTRE session (hash = session_id).
    _ecrire(tmp_path, f"{d}/2026-09-20_q_aaaa0001.md", 500, taille=9_000)
    # Caveat brut : petit = commande seule (ecarte), gros = vraie session (garde).
    _ecrire(tmp_path, f"{d}/2026-08-10_local-command-caveat-x_dbf56927.md", 1, taille=1_200)
    _ecrire(tmp_path, f"{d}/2026-08-11_local-command-caveat-x_3a4c92d9.md", 1, taille=60_000)
    _ecrire(tmp_path, "wiki/sources/s.md", 5_000)
    _ecrire(tmp_path, "wiki/sources/s-fbe2f57a.md", 4_000)
    _ecrire(tmp_path, "notes/x_8fbb0de7.md", 1)
    _ecrire(tmp_path, "notes/x_145b7709.md", 2)
    gardes = {p.relative_to(tmp_path).as_posix() for p in notes(tmp_path)}
    assert gardes == {
        f"{d}/2026-09-20_q_145b7709.md",
        f"{d}/2026-09-21_autre_0cca3063.md",
        f"{d}/2026-09-20_q_aaaa0001.md",
        f"{d}/2026-08-11_local-command-caveat-x_3a4c92d9.md",
        "wiki/sources/s.md",
        "notes/x_8fbb0de7.md",
        "notes/x_145b7709.md",
    }
    # `retenu` (worker incremental) rend exactement la meme decision.
    for p in tmp_path.rglob("*.md"):
        relatif = p.relative_to(tmp_path).as_posix()
        assert retenu(relatif, tmp_path) == (relatif in gardes), relatif
    # Chemin absent du miroir : pas de decision de famille.
    assert retenu(f"{d}/2026-09-20_q_00000aaa.md", tmp_path)


def test_dedup_familles_desactivable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = "raw/assets/ConvIA/Codex"
    _ecrire(tmp_path, f"{d}/q_8fbb0de7.md", 1)
    _ecrire(tmp_path, f"{d}/q_145b7709.md", 2)
    monkeypatch.setenv("VAULT_MCP_DEDUP_FAMILLES", "0")
    assert len(notes(tmp_path)) == 2
    assert retenu(f"{d}/q_8fbb0de7.md", tmp_path)
