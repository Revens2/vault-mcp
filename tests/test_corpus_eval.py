"""Phase D6 : jeu d evaluation et calcul hit@k / MRR de scripts/eval_search.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

RACINE_DEPOT = Path(__file__).resolve().parent.parent


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "eval_search", RACINE_DEPOT / "scripts" / "eval_search.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eval_search"] = mod
    spec.loader.exec_module(mod)
    return mod


@dataclass
class _R:
    chemin: str


class _Index:
    def __init__(self, reponses: dict[str, list[str]]) -> None:
        self.reponses = reponses

    def recherche_hybride(self, texte: str, limit: int) -> list[_R]:
        return [_R(c) for c in self.reponses.get(texte, [])][:limit]

    recherche_vectorielle = recherche_lexicale = recherche_hybride


def test_jeu_d_evaluation_valide() -> None:
    donnees = json.loads(
        (RACINE_DEPOT / "tests" / "data" / "eval_queries.json").read_text(encoding="utf-8")
    )
    ids = [q["id"] for q in donnees["requetes"]]
    assert len(ids) == len(set(ids)) >= 6
    for q in donnees["requetes"]:
        assert q["texte"] and (q.get("chemins") or q.get("mentions"))


def test_hits_et_mrr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_MCP_VAULT", str(tmp_path))
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "c.md").write_text("On parle de RAKAZO ici.", encoding="utf-8")
    mod = _module()
    requetes = [
        {"id": "a", "texte": "netbird", "chemins": ["^wiki/entities/NetBird\\.md$"]},
        {"id": "b", "texte": "rakazo", "chemins": [], "mentions": ["rakazo"]},
        {"id": "c", "texte": "rien", "chemins": ["^x$"]},
    ]
    index = _Index(
        {
            "netbird": ["wiki/entities/NetBird.md"],
            "rakazo": ["notes/a.md", "raw/c.md"],
            "rien": ["notes/a.md"],
        }
    )
    r = mod.evaluer(index, requetes, "hybride", 5)
    assert [ligne["rang"] for ligne in r["requetes"]] == [1, 2, None]
    assert r["hit@1"] == pytest.approx(1 / 3)
    assert r["hit@5"] == pytest.approx(2 / 3)
    assert r["mrr@10"] == pytest.approx((1 + 0.5) / 3)
