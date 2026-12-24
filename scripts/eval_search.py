#!/usr/bin/env python3
"""Evaluation qualite de la recherche sur un index charge (phase D, 2026-10-30).

A lancer SUR LE VPS, avec le venv et l environnement du service (VAULT_MCP_INDEX,
VAULT_MCP_VAULT), en lecture seule :

    python scripts/eval_search.py [--queries tests/data/eval_queries.json]
        [--mode hybride|vecteur|lexical] [--k 5] [--amplitudes 0.3,0]
        [--poids-autorite 2.0,0] [--json sortie.json]

Sort par requete le rang du premier hit, puis hit@1, hit@k, MRR@10 et la latence
(p50/p95). `--amplitudes` / `--poids-autorite` rejouent le jeu pour plusieurs valeurs
du prior d autorite (VAULT_MCP_AUTORITE_MAX = nouvelle formule multiplicative,
VAULT_MCP_POIDS_AUTORITE = ancienne formule additive) sans redemarrer ni reindexer :
`recherche_hybride` relit ces variables a chaque requete.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

RACINE_DEPOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE_DEPOT))

from vault_mcp.index import Index  # noqa: E402
from vault_mcp.selection import repertoire_vault  # noqa: E402

LIMITE = 10


def _mentionne(chemin: str, mentions: list[str], cache: dict[str, str]) -> bool:
    if not mentions:
        return False
    if chemin not in cache:
        try:
            cache[chemin] = (repertoire_vault() / chemin).read_text(encoding="utf-8").lower()
        except (OSError, UnicodeDecodeError):
            cache[chemin] = ""
    return any(m.lower() in cache[chemin] for m in mentions)


def _attendre_bm25(index: Index, attente_s: float) -> bool:
    """Le BM25 se construit en arriere-plan au premier appel ; sans lui la recherche
    hybride retombe sur l ancien lexical et la mesure ne vaut rien."""
    index.recherche_hybride("amorce", 1)
    fin = time.monotonic() + attente_s
    while time.monotonic() < fin:
        if getattr(index, "_bm25", None) is not None:
            return True
        time.sleep(1)
        index.recherche_hybride("amorce", 1)
    return getattr(index, "_bm25", None) is not None


def evaluer(index: Index, requetes: list[dict[str, Any]], mode: str, k: int) -> dict[str, Any]:
    chercher = {
        "hybride": index.recherche_hybride,
        "vecteur": index.recherche_vectorielle,
        "lexical": index.recherche_lexicale,
    }[mode]
    cache: dict[str, str] = {}
    lignes: list[dict[str, Any]] = []
    for q in requetes:
        motifs = [re.compile(m, re.IGNORECASE) for m in q.get("chemins", [])]
        debut = time.perf_counter()
        resultats = chercher(q["texte"], LIMITE)
        latence = (time.perf_counter() - debut) * 1000
        rang = None
        for i, r in enumerate(resultats, 1):
            if any(m.search(r.chemin) for m in motifs) or _mentionne(
                r.chemin, q.get("mentions", []), cache
            ):
                rang = i
                break
        lignes.append(
            {
                "id": q["id"],
                "texte": q["texte"],
                "rang": rang,
                "latence_ms": round(latence, 1),
                "top": [r.chemin for r in resultats[:k]],
            }
        )
    n = len(lignes) or 1
    latences = sorted(ligne["latence_ms"] for ligne in lignes)
    return {
        "mode": mode,
        "hit@1": sum(1 for ligne in lignes if ligne["rang"] == 1) / n,
        f"hit@{k}": sum(1 for ligne in lignes if ligne["rang"] and ligne["rang"] <= k) / n,
        "mrr@10": sum(1 / ligne["rang"] for ligne in lignes if ligne["rang"]) / n,
        "latence_p50_ms": statistics.median(latences) if latences else 0,
        "latence_p95_ms": latences[min(len(latences) - 1, int(0.95 * len(latences)))]
        if latences
        else 0,
        "requetes": lignes,
    }


def afficher(etiquette: str, r: dict[str, Any], k: int) -> None:
    print(f"\n== {etiquette} | mode {r['mode']}")
    for ligne in r["requetes"]:
        rang = ligne["rang"] or "-"
        print(
            f"  {str(rang):>3}  {ligne['latence_ms']:>8.1f} ms  "
            f"{ligne['id']:<18} {ligne['top'][:1]}"
        )
    print(
        f"  hit@1 {r['hit@1']:.2f} | hit@{k} {r[f'hit@{k}']:.2f} | MRR@10 {r['mrr@10']:.3f} | "
        f"p50 {r['latence_p50_ms']:.0f} ms | p95 {r['latence_p95_ms']:.0f} ms"
    )


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--queries", type=Path, default=RACINE_DEPOT / "tests" / "data" / "eval_queries.json"
    )
    p.add_argument("--index", type=Path, help="repertoire d index (defaut VAULT_MCP_INDEX)")
    p.add_argument("--mode", choices=("hybride", "vecteur", "lexical"), default="hybride")
    p.add_argument("--k", type=int, default=5)
    p.add_argument(
        "--amplitudes", default="", help="valeurs VAULT_MCP_AUTORITE_MAX, ex. 0.3,0.15,0"
    )
    p.add_argument(
        "--poids-autorite", default="", help="valeurs VAULT_MCP_POIDS_AUTORITE, ex. 2.0,0"
    )
    p.add_argument("--attente-bm25", type=float, default=600.0)
    p.add_argument("--json", type=Path)
    a = p.parse_args()

    requetes = json.loads(a.queries.read_text(encoding="utf-8"))["requetes"]
    index = Index(a.index) if a.index else Index()
    if not index.disponible:
        print(f"index introuvable : {index.repertoire}", file=sys.stderr)
        return 2
    t0 = time.monotonic()
    if a.mode == "hybride" and not _attendre_bm25(index, a.attente_bm25):
        print("BM25 non pret : mesure en repli lexical", file=sys.stderr)
    print(
        f"index {index.repertoire} | {len(index.metas)} fragments | "
        f"pret en {time.monotonic() - t0:.0f} s"
    )

    variantes: list[tuple[str, dict[str, str]]] = [("defaut", {})]
    variantes += [
        (f"AUTORITE_MAX={v}", {"VAULT_MCP_AUTORITE_MAX": v}) for v in a.amplitudes.split(",") if v
    ]
    variantes += [
        (f"POIDS_AUTORITE={v}", {"VAULT_MCP_POIDS_AUTORITE": v})
        for v in a.poids_autorite.split(",")
        if v
    ]
    sortie: dict[str, Any] = {}
    for etiquette, env in variantes:
        anciennes = {cle: os.environ.get(cle) for cle in env}
        os.environ.update(env)
        try:
            r = evaluer(index, requetes, a.mode, a.k)
        finally:
            for cle, val in anciennes.items():
                if val is None:
                    os.environ.pop(cle, None)
                else:
                    os.environ[cle] = val
        afficher(etiquette, r, a.k)
        sortie[etiquette] = r
    if a.json:
        a.json.write_text(json.dumps(sortie, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
