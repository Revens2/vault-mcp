"""rag-fix-20261023 : sur-echantillonnage V2 et repli V1 (urlopen simule, aucun reseau)."""
from __future__ import annotations

import io
import json

import pytest

from vault_mcp import v2_backend


class _Rep(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _passage(source: str) -> dict:
    return {"kind": "passage", "source": source, "title": source, "text": "x", "score": 0.5}


@pytest.fixture
def capture(monkeypatch):
    envoye: list[dict] = []

    def installer(resultats=None, erreur=None):
        def faux_urlopen(req, timeout=None):
            envoye.append(json.loads(req.data.decode()))
            if erreur is not None:
                raise erreur
            return _Rep(json.dumps({"status": "ok", "results": resultats}).encode())

        monkeypatch.setattr(v2_backend.urllib.request, "urlopen", faux_urlopen)
        return envoye

    return installer


def _lire(chemin: str):
    return "contenu"


def test_git_ecartes_vault_garde(capture):
    capture([_passage(f"git:repo/f{i}.py") for i in range(5)]
            + [_passage(f"vault:notes/n{i}.md") for i in range(3)])
    avant = v2_backend.etat()
    res, v2 = v2_backend.rechercher("q", 5, _lire)
    assert v2 is True
    assert [r["chemin"] for r in res] == [f"notes/n{i}.md" for i in range(3)]
    apres = v2_backend.etat()
    assert apres["recherche_replis_v1"] == avant["recherche_replis_v1"]
    assert apres["recherche_ecartes_non_resolvables"] - avant["recherche_ecartes_non_resolvables"] == 5


def test_que_du_git_repli_conserve(capture):
    capture([_passage(f"git:repo/f{i}.py") for i in range(4)])
    avant = v2_backend.etat()["recherche_replis_v1"]
    res, v2 = v2_backend.rechercher("q", 5, _lire)
    assert (res, v2) == ([], False)
    assert v2_backend.etat()["recherche_replis_v1"] == avant + 1
    assert v2_backend.etat()["recherche_derniere_erreur"] == "aucun_resolvable"


@pytest.mark.parametrize("limite,attendu", [(1, 4), (3, 12), (5, 20), (10, 20), (0, 4)])
def test_k_envoye(capture, limite, attendu):
    envoye = capture([_passage("vault:a.md")])
    v2_backend.rechercher("q", limite, _lire)
    assert envoye[-1]["k"] == attendu == v2_backend.k_demande(limite)


def test_troncature_a_limite(capture):
    capture([_passage(f"vault:n{i}.md") for i in range(12)])
    res, v2 = v2_backend.rechercher("q", 5, _lire)
    assert v2 is True and len(res) == 5


def test_erreur_http_repli(capture):
    capture(erreur=OSError("boom"))
    avant = v2_backend.etat()["recherche_replis_v1"]
    res, v2 = v2_backend.rechercher("q", 5, _lire)
    assert (res, v2) == ([], False)
    assert v2_backend.etat()["recherche_replis_v1"] == avant + 1
