"""Adaptateur transparent V2 P-U5/QWEN_384 derriere vault-ro.

- Meme contrat que l'index V1 : entree (query, k), sortie
  [{chemin, titre, apercu, score}] resolvable par read_note.
- Source V2 "vault:X"/"wiki:X" -> chemin X tel quel (miroir).
- Source V2 "convia:R" -> "raw/assets/ConvIA/R" si lisible, sinon ecarte.
- Source V2 "git:..." -> ecartee (non lisible par read_note).
- Toute erreur/timeout/reponse vide -> repli V1 (signale par utilise_v2=False,
  compteur observable via etat()).
- Aucun secret, aucun ecrit : HTTP localhost vers le sidecar + lecture miroir.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from collections.abc import Callable

URL = os.environ.get("VAULT_CONTEXT_V2_URL", "http://127.0.0.1:8830/search")
DELAI = float(os.environ.get("VAULT_CONTEXT_V2_TIMEOUT_S", "30"))
# rag-fix-20261023 : sur-echantillonnage (les sources git: sont ecartees apres coup).
MAX_K = max(1, int(os.environ.get("VAULT_CONTEXT_V2_MAX_K", "20")))
FACTEUR = 4
MODELE = "qwen-384-3d7dbf59"
SHA = "c40ff8f"

_compteurs = {"appels": 0, "reussites": 0, "replis": 0, "ecartes": 0}
_derniere_erreur: str | None = None
_dernier_ok: float | None = None


def actif() -> bool:
    return os.environ.get("VAULT_CONTEXT_SEARCH_BACKEND", "v1") == "v2"


def etat() -> dict[str, object]:
    return {
        "recherche_backend": "v2" if actif() else "v1",
        "recherche_modele": MODELE if actif() else None,
        "recherche_sha": SHA if actif() else None,
        "recherche_appels": _compteurs["appels"],
        "recherche_replis_v1": _compteurs["replis"],
        "recherche_derniere_erreur": _derniere_erreur,
        "recherche_ecartes_non_resolvables": _compteurs["ecartes"],
    }


def _resoudre(source: str, lire_note: Callable[[str], str | None]) -> str | None:
    if source.startswith("vault:"):
        chemin = source[len("vault:"):]
    elif source.startswith("wiki:"):
        chemin = source[len("wiki:"):]
    elif source.startswith("convia:"):
        chemin = "raw/assets/ConvIA/" + source[len("convia:"):]
    else:
        return None
    try:
        contenu = lire_note(chemin)
    except Exception:  # noqa: BLE001
        return None
    if contenu is None or contenu.startswith(("NOT FOUND", "ERREUR")):
        return None
    return chemin


def k_demande(limite: int) -> int:
    """Passages demandes au serve : limite x FACTEUR, borne par MAX_K."""
    return min(max(limite, 1) * FACTEUR, MAX_K)


def rechercher(
    query: str, limite: int, lire_note: Callable[[str], str | None]
) -> tuple[list[dict[str, object]], bool]:
    """(resultats, utilise_v2). resultats vides + False => laisser V1 repondre."""
    global _derniere_erreur, _dernier_ok
    _compteurs["appels"] += 1
    try:
        corps = json.dumps({"query": query, "k": k_demande(limite)}).encode()
        req = urllib.request.Request(
            URL, data=corps, headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=DELAI) as rep:  # noqa: S310  # nosemgrep  (URL = env operateur, loopback)
            brut = json.loads(rep.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        _derniere_erreur = type(exc).__name__
        _compteurs["replis"] += 1
        return [], False
    if not isinstance(brut, dict) or not brut.get("results"):
        _derniere_erreur = "vide_ou_statut:" + str(brut.get("status"))
        _compteurs["replis"] += 1
        return [], False
    sorties: list[dict[str, object]] = []
    for r in brut["results"]:
        if not isinstance(r, dict) or r.get("kind") != "passage":
            continue
        chemin = _resoudre(str(r.get("source", "")), lire_note)
        if chemin is None:
            _compteurs["ecartes"] += 1
            continue
        texte = str(r.get("text", "") or "")
        sorties.append({
            "chemin": chemin,
            "titre": str(r.get("title", "") or chemin),
            "apercu": texte[:500],
            "score": round(float(r.get("score", 0.0)), 4),
        })
        if len(sorties) >= limite:
            break
    if not sorties:
        _derniere_erreur = "aucun_resolvable"
        _compteurs["replis"] += 1
        return [], False
    _derniere_erreur = None
    _dernier_ok = time.time()
    _compteurs["reussites"] += 1
    return sorties, True

