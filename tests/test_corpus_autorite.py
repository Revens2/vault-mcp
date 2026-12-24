"""Phase D4 (2026-10-30) : prior d autorite multiplicatif, comparable au RRF."""

from __future__ import annotations

import pytest

from vault_mcp.autorite import amplitude_autorite, facteur_autorite


def _rrf(*rangs: int) -> float:
    return sum(1.0 / (61 + r) for r in rangs)


def test_ordre_canon_wiki_raw() -> None:
    f = [
        facteur_autorite(c, 0.3)
        for c in (
            "notes/x.md",
            "wiki/entities/x.md",
            "wiki/sources/x.md",
            "raw/assets/ConvIA-Analysis/x.md",
            "raw/assets/ConvIA/x.md",
        )
    ]
    assert f == sorted(f, reverse=True)
    assert f[0] == pytest.approx(1.3)
    assert f[-1] == pytest.approx(1.0)


def test_canon_bien_classe_bat_une_conversation_mieux_classee() -> None:
    canon = _rrf(10, 10) * facteur_autorite("notes/x.md", 0.3)
    conv = _rrf(0, 0) * facteur_autorite("raw/assets/ConvIA/c.md", 0.3)
    assert canon > conv


def test_conversation_tres_pertinente_remonte_si_le_canon_ne_repond_pas() -> None:
    # Avant : bonus additif 2.0*(4-0)/4/61 = 0,033 >= RRF max -> le canon gagnait toujours.
    canon_faible = _rrf(40, 60)
    conv = _rrf(0, 1)
    assert canon_faible + 2.0 / 61 > conv  # regression documentee de l ancienne formule
    assert canon_faible * facteur_autorite("notes/x.md", 0.3) < conv


def test_amplitude_par_environnement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_MCP_AUTORITE_MAX", "0")
    assert facteur_autorite("notes/x.md") == 1.0
    monkeypatch.setenv("VAULT_MCP_AUTORITE_MAX", "abc")
    assert amplitude_autorite() == 0.3
