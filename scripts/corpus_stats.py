#!/usr/bin/env python3
"""Mesure du corpus indexable AVANT/APRES les regles de la phase D (2026-10-30).

Applique sur un dossier miroir (lecture seule) la selection (`selection.notes`) et le
fragmentage (`chunk.fragmenter`), une fois avec les anciennes regles et une fois avec
les nouvelles, sans rien vectoriser :

  avant : ancienne selection (sans SESSIONS_BRUIT ni familles), sans nettoyage ni plafond
  apres : selection + nettoyage + plafond courants (variables VAULT_MCP_* respectees)

Sort : notes et fragments par groupe, doublons de corps restants (proposition de
dedoublonnage pour index.py), top N des notes les plus fragmentees.

    python scripts/corpus_stats.py /srv/vault-mirror [--top 20] [--json sortie.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vault_mcp.chunk import empreinte_corps, fragmenter  # noqa: E402
from vault_mcp.selection import EVAL_RAG, SESSIONS_BRUIT, indexable, notes  # noqa: E402


def groupe(relatif: str) -> str:
    parties = relatif.split("/")
    profondeur = 3 if relatif.startswith("raw/assets/") else 2 if relatif.startswith("wiki/") else 1
    # Dossier parent tronque a `profondeur` : `raw/assets/x.md` -> `raw/assets`.
    return "/".join(parties[: min(profondeur, len(parties) - 1)]) or "(racine)"


def _avec_env(valeurs: dict[str, str]) -> dict[str, str | None]:
    anciennes = {k: os.environ.get(k) for k in valeurs}
    os.environ.update(valeurs)
    return anciennes


def _restaurer(anciennes: dict[str, str | None]) -> None:
    for k, v in anciennes.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


AVANT = {"VAULT_MCP_NETTOYAGE": "0", "VAULT_MCP_MAX_FRAG_CONV": "0"}


def mesurer(racine: Path, top: int) -> dict[str, Any]:
    debut = time.monotonic()
    tous = sorted(racine.rglob("*.md"))
    avant_sel: list[str] = []
    for chemin in tous:
        relatif = chemin.relative_to(racine).as_posix()
        # Ancienne regle = indexable() sans l exclusion SESSIONS_BRUIT ajoutee en phase D.
        if indexable(relatif) or (
            SESSIONS_BRUIT.match(relatif)
            and relatif.endswith(".md")
            and not EVAL_RAG.match(relatif)
        ):
            avant_sel.append(relatif)
    apres_sel = {p.relative_to(racine).as_posix() for p in notes(racine)}

    par_groupe: dict[str, Counter[str]] = {}
    par_note: list[tuple[int, int, int, str]] = []  # (avant, apres, octets, chemin)
    empreintes: dict[str, str] = {}
    doublons_corps = doublons_frag = 0
    for i, relatif in enumerate(avant_sel):
        if i and i % 2000 == 0:
            print(f"  {i}/{len(avant_sel)} notes", file=sys.stderr)
        try:
            contenu = (racine / relatif).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        anciennes = _avec_env(AVANT)
        try:
            avant = fragmenter(relatif, contenu)
        finally:
            _restaurer(anciennes)
        n_avant, textes_avant = len(avant), {f.texte for f in avant}
        apres = fragmenter(relatif, contenu) if relatif in apres_sel else []
        n_apres = len(apres)
        g = par_groupe.setdefault(groupe(relatif), Counter())
        g["notes_avant"] += 1
        g["frag_avant"] += n_avant
        if relatif in apres_sel:
            g["notes_apres"] += 1
            g["frag_apres"] += n_apres
            # Texte absent de l ancien fragmentage = vecteur a calculer au full reindex
            # (le cache d embeddings est indexe par sha256 du texte).
            g["frag_a_embarquer"] += sum(1 for f in apres if f.texte not in textes_avant)
            empreinte = empreinte_corps(contenu)
            if empreinte in empreintes:
                doublons_corps += 1
                doublons_frag += n_apres
            else:
                empreintes[empreinte] = relatif
        par_note.append((n_avant, n_apres, len(contenu.encode("utf-8")), relatif))

    total = Counter[str]()
    for c in par_groupe.values():
        total.update(c)
    par_note.sort(key=lambda t: (-t[0], t[3]))
    return {
        "racine": str(racine),
        "duree_s": round(time.monotonic() - debut, 1),
        "total": dict(total),
        "groupes": {
            k: dict(v) for k, v in sorted(par_groupe.items(), key=lambda kv: -kv[1]["frag_avant"])
        },
        "doublons_corps_restants": {"notes": doublons_corps, "fragments": doublons_frag},
        "top": [
            {"chemin": c, "frag_avant": a, "frag_apres": b, "octets": o}
            for a, b, o, c in par_note[:top]
        ],
    }


def _pct(a: int, b: int) -> str:
    return f"{100 * (a - b) / a:5.1f} %" if a else "  -  "


def afficher(r: dict[str, Any]) -> None:
    t = r["total"]
    print(f"Corpus {r['racine']} ({r['duree_s']} s)")
    print(
        f"TOTAL notes {t.get('notes_avant', 0)} -> {t.get('notes_apres', 0)} | "
        f"fragments {t.get('frag_avant', 0)} -> {t.get('frag_apres', 0)} "
        f"(-{_pct(t.get('frag_avant', 0), t.get('frag_apres', 0))}) | "
        f"a embarquer au full (texte nouveau) {t.get('frag_a_embarquer', 0)}"
    )
    d = r["doublons_corps_restants"]
    print(
        f"Doublons de corps restants (dedup index.py proposee) : "
        f"{d['notes']} notes, {d['fragments']} fragments"
    )
    print(f"\n{'groupe':<40} {'notes av':>9} {'notes ap':>9} {'frag av':>10} {'frag ap':>10}  gain")
    groupes = r["groupes"]
    for nom, c in groupes.items():
        print(
            f"{nom[:40]:<40} {c.get('notes_avant', 0):>9} {c.get('notes_apres', 0):>9} "
            f"{c.get('frag_avant', 0):>10} {c.get('frag_apres', 0):>10}  "
            f"{_pct(c.get('frag_avant', 0), c.get('frag_apres', 0))}"
        )
    print(f"\n{'frag av':>8} {'frag ap':>8} {'Ko':>8}  note")
    top = r["top"]
    for n in top:
        print(f"{n['frag_avant']:>8} {n['frag_apres']:>8} {n['octets'] // 1024:>8}  {n['chemin']}")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("racine", type=Path)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--json", type=Path, help="ecrire aussi le resultat brut en JSON")
    a = p.parse_args()
    if not a.racine.is_dir():
        print(f"dossier introuvable : {a.racine}", file=sys.stderr)
        return 2
    r = mesurer(a.racine, a.top)
    afficher(r)
    if a.json:
        a.json.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
