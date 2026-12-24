"""Phase D5 : scripts/corpus_stats.py sur un mini-corpus synthetique."""

from __future__ import annotations

import base64
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

RACINE_DEPOT = Path(__file__).resolve().parent.parent


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "corpus_stats", RACINE_DEPOT / "scripts" / "corpus_stats.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["corpus_stats"] = mod
    spec.loader.exec_module(mod)
    return mod


def construire(racine: Path) -> None:
    def ecrire(relatif: str, texte: str, mtime: int = 1_000) -> None:
        f = racine / relatif
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(texte, encoding="utf-8")
        os.utime(f, (mtime, mtime))

    conv = "raw/assets/ConvIA"
    ecrire("notes/system/rag.md", "# RAG\n\n## Etat\n\n" + "Le consumer ConvIA analyse. " * 80)
    ecrire("wiki/entities/NetBird.md", "# NetBird\n\nVPN WireGuard du parc.\n")
    blob = base64.b64encode(os.urandom(150_000)).decode()
    ecrire(
        f"{conv}/ChatGPT-Web/2026-10-27_capture_6ae0f2ca.md",
        f"# Capture\n\n## 👤 User\n\nVoici l image ![x](data:image/png;base64,{blob})\n",
    )
    tours = "".join(
        f"## 👤 User — {i}\n\nQuestion {i} Rakazo backup.\n\n"
        f"## 🤖 Assistant\n\n{'Reponse. ' * 300}\n\n"
        for i in range(200)
    )
    ecrire(f"{conv}/Claude-CLI/2026-10-01_longue_171f5edf.md", tours)
    for i, h in enumerate(("8fbb0de7", "145b7709", "f4ecc38a")):
        ecrire(
            f"{conv}/Claude-Desktop/2026-09-20_question_{h}.md",
            f"Question rejouee {i}.\n",
            1_000 + i,
        )
    ecrire(f"{conv}/OpenCode/2026-08-04_verify-obsidian-context-retriever-s_ses_0339.md", "bruit\n")
    for h in ("78480131", "e6a6de2a", "29ccf109"):
        ecrire(
            f"raw/assets/ConvIA-Analysis/Claude-CLI/2026-07-17_local-command-caveat_{h}__analyse.md",
            "vide\n",
        )
    ecrire(f"{conv}/Codex/2026-10-02_a_00000aaa.md", "Corps identique.\n")
    ecrire(f"{conv}/Codex/2026-10-03_b_00000bbb.md", "Corps identique.\n")


def test_corpus_stats_mesure_le_gain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for var in ("VAULT_MCP_NETTOYAGE", "VAULT_MCP_MAX_FRAG_CONV", "VAULT_MCP_DEDUP_FAMILLES"):
        monkeypatch.delenv(var, raising=False)
    construire(tmp_path)
    mod = _module()
    r = mod.mesurer(tmp_path, top=5)
    total = r["total"]
    # 2 canon + 1 capture + 1 longue + 3 famille + 1 retriever + 3 caveat + 2 codex = 13
    assert total["notes_avant"] == 13
    # - retriever - 3 caveat - 2 membres de famille = 7
    assert total["notes_apres"] == 7
    assert total["frag_apres"] < total["frag_avant"] / 3
    assert r["doublons_corps_restants"] == {"notes": 1, "fragments": 2}
    top = r["top"][0]
    assert top["frag_avant"] > 120 and top["frag_apres"] <= 120
    # Le canon ne bouge pas.
    assert r["groupes"]["notes"]["frag_avant"] == r["groupes"]["notes"]["frag_apres"]
    # Les variables d environnement sont restaurees apres la mesure « avant ».
    assert "VAULT_MCP_NETTOYAGE" not in os.environ
    mod.afficher(r)
    assert "TOTAL notes 13 -> 7" in capsys.readouterr().out
