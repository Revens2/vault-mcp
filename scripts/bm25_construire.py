#!/usr/bin/env python3
"""Amorce `bm25.<gen>.bin` pour la generation publiee de l'index (voir vault_mcp/bm25_disque.py).

A lancer UNE fois apres le deploiement de la refonte 2026-10-30 (l'index en place
n'a pas encore de BM25 disque), ou apres une publication par l'ancien code. Ensuite
chaque lot incremental reporte le BM25 de lui-meme et le full le reconstruit.

Usage :
    bm25_construire.py [--attente S] [--forcer]

Tient le verrou writers pendant la relecture du miroir (~10 min sur l'index reel) :
le worker differe ses lots pendant ce temps, rien n'est perdu.
"""

from __future__ import annotations

import argparse
import json
import sys

from vault_mcp.index import VerrouOccupe, amorcer_bm25


def main() -> int:
    analyseur = argparse.ArgumentParser(description=__doc__)
    analyseur.add_argument("--attente", type=float, default=1800.0, help="attente du verrou (s)")
    analyseur.add_argument("--forcer", action="store_true", help="reecrire s'il existe deja")
    options = analyseur.parse_args()
    try:
        resultat = amorcer_bm25(attente_s=options.attente, forcer=options.forcer)
    except VerrouOccupe:
        print("verrou writers non obtenu : un full ou un lot est en cours", file=sys.stderr)
        return 1
    print(json.dumps(resultat, ensure_ascii=False))
    return 0 if resultat.get("etat") in ("ecrit", "deja_present") else 1


if __name__ == "__main__":
    raise SystemExit(main())
