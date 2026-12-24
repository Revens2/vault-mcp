"""Phase D1/D2 (2026-10-30) : nettoyage du bruit et plafond des conversations."""

from __future__ import annotations

import base64

import pytest

from vault_mcp import chunk
from vault_mcp.chunk import (
    CODE_LIGNES_MAX,
    MARQUE_BASE64,
    MARQUE_DATA_URI,
    empreinte_corps,
    fragmenter,
    nettoyer,
)

# Notes canoniques typiques : titres, listes, tableau, code court ET long, liens,
# paragraphe long d une seule ligne, URL, cle publique courte. Aucune ne doit bouger.
CANONIQUES = {
    "notes/system/vault-reindex.md": (
        "---\ntags: [rag, systemd]\n---\n# vault-reindex\n\nService de reindexation.\n\n"
        "## Unite\n\n```ini\n" + "\n".join(f"Option{i}=valeur{i}" for i in range(40)) + "\n```\n\n"
        "## Memoire\n\nearlyoom tue le plus gros processus. Voir [[NetBird]] et "
        "https://example.org/docs/a-b_c?x=1.\n\n| col | val |\n|---|---|\n| a | 1 |\n"
    ),
    "wiki/entities/NetBird.md": (
        "# NetBird\n\n" + ("NetBird relie les machines du parc via WireGuard. " * 60) + "\n\n"
        "- [[VPS Etude]]\n- [[S9]]\n\n## Configuration\n\n`netbird status` puis `netbird up`.\n"
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl x@y\n"
    ),
    "wiki/sources/article.md": "## Resume\n\n" + "Texte. " * 800 + "\n\n" + "-" * 250 + "\n",
}


@pytest.mark.parametrize("chemin", sorted(CANONIQUES))
def test_notes_canoniques_inchangees(chemin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    contenu = CANONIQUES[chemin]
    avec = fragmenter(chemin, contenu)
    monkeypatch.setenv("VAULT_MCP_NETTOYAGE", "0")
    sans = fragmenter(chemin, contenu)
    assert avec == sans


def test_nettoyer_est_l_identite_sans_motif() -> None:
    for contenu in CANONIQUES.values():
        corps = chunk.retirer_frontmatter(contenu)
        assert nettoyer(corps) == corps


def test_base64_et_data_uri_retires() -> None:
    blob = base64.b64encode(bytes(range(256)) * 4).decode()
    corps = f"Avant ![img](data:image/png;base64,{blob}) apres.\n\nBrut : {blob}\nFin."
    sortie = nettoyer(corps)
    assert blob not in sortie
    assert MARQUE_DATA_URI in sortie
    assert MARQUE_BASE64 in sortie
    assert sortie.startswith("Avant ") and sortie.endswith("Fin.")


def test_ligne_longue_non_prose_tronquee_mais_prose_gardee() -> None:
    dump = '{"k":"' + "x1,y2;" * 600 + '"}'
    prose = "Une phrase francaise ordinaire et lisible. " * 60
    sortie = nettoyer(f"{dump}\n{prose}")
    premiere, seconde = sortie.split("\n")
    assert len(premiere) < 400 and "ligne tronquee" in premiere
    assert seconde == prose


def test_gros_bloc_de_code_compresse_seulement_en_conversation() -> None:
    bloc = "```\n" + "\n".join(f"sortie {i}" for i in range(100)) + "\n```\napres"
    assert nettoyer(bloc) == bloc
    sortie = nettoyer(bloc, conversation=True).split("\n")
    assert sortie[CODE_LIGNES_MAX] == f"sortie {CODE_LIGNES_MAX - 1}"
    assert sortie[CODE_LIGNES_MAX + 1] == f"[... {100 - CODE_LIGNES_MAX} lignes omises]"
    assert sortie[-2:] == ["```", "apres"]


def test_cloture_avec_info_string_ne_ferme_pas_le_bloc() -> None:
    bloc = "````\n```json\n" + "\n".join(str(i) for i in range(30)) + "\n```\n````\nfin"
    sortie = nettoyer(bloc, conversation=True)
    assert sortie.endswith("````\nfin")
    assert "lignes omises" in sortie


def _conversation(tours: int) -> str:
    morceaux = ["---\nsource: chatgpt\n---\n# Titre conv\n"]
    for i in range(tours):
        morceaux.append(
            f"## 👤 User — 2026-10-29 10:{i % 60:02d}\n\nQuestion numero {i} sur Rakazo.\n"
        )
        morceaux.append(f"## 🤖 Assistant — 2026-10-29\n\n{'Reponse detaillee. ' * 150}\n")
    return "\n".join(morceaux)


def test_plafond_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    contenu = _conversation(80)
    chemin = "raw/assets/ConvIA/ChatGPT-Web/2026-10-29_x_6ae0f2ca.md"
    monkeypatch.setenv("VAULT_MCP_MAX_FRAG_CONV", "0")
    complet = fragmenter(chemin, contenu)
    monkeypatch.setenv("VAULT_MCP_MAX_FRAG_CONV", "40")
    plafonne = fragmenter(chemin, contenu)
    assert len(complet) > 200
    assert len(plafonne) == 40
    assert [f.rang for f in plafonne] == list(range(40))
    assert plafonne[0] == complet[0]  # identite
    # 80 messages utilisateur prioritaires > budget 39 : echantillon regulier d eux seuls.
    assert all(f.titre.startswith("👤") for f in plafonne[1:])
    assert "Question numero 0 " in plafonne[1].texte
    assert "Question numero 78 " in plafonne[-1].texte or "numero 77 " in plafonne[-1].texte
    # Determinisme.
    assert fragmenter(chemin, contenu) == plafonne


def test_plafond_complete_avec_echantillon_du_reste(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_MCP_MAX_FRAG_CONV", "40")
    plafonne = fragmenter("raw/assets/ConvIA/Codex/a.md", _conversation(10))
    assert len(plafonne) == 40
    assert sum(f.titre.startswith("👤") for f in plafonne) == 10
    assert sum(f.titre.startswith("🤖") for f in plafonne) == 29


def test_plafond_ne_touche_ni_le_canon_ni_les_analyses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_MCP_MAX_FRAG_CONV", "40")
    contenu = _conversation(80)
    for chemin in ("notes/longue.md", "wiki/sources/x.md", "raw/assets/ConvIA-Analysis/a.md"):
        assert len(fragmenter(chemin, contenu)) > 200


def test_empreinte_corps_ignore_le_frontmatter() -> None:
    a = "---\nexported_at: 1\n---\nCorps  identique\n"
    b = "---\nexported_at: 2\n---\nCorps identique"
    assert empreinte_corps(a) == empreinte_corps(b)
    assert empreinte_corps(a) != empreinte_corps("Autre corps")
