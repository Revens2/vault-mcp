"""Autorite documentaire d'un chemin du vault, et detection d'intention historique.

92 % des fragments indexes sont des conversations brutes (`raw/`). Sans prior, un
transcript qui repete un identifiant dix fois passe devant la fiche canonique qui le
cite une fois. L'autorite est deduite du chemin, seule metadonnee presente dans
l'index pour chaque fragment :

  0  notes/, Architecture/, fichiers racine  -- etat courant, fiches verifiees
  1  wiki/entities, wiki/concepts            -- memoire durable synthetisee
  2  wiki/sources, journaux (JOURNAUX)       -- enrichissement, trace datee
  3  raw/assets/ConvIA-Analysis              -- analyse d'episode
  4  raw/ (dont ConvIA brut)                 -- episode, historique
"""

from __future__ import annotations

import os
import re

_HISTORIQUE = re.compile(
    r"\b(conversation|historique|discut|ancien|avant|hier|le \d{1,2}|du \d{1,2}|"
    r"\d{4}-\d{2}-\d{2}|janvier|fevrier|février|mars|avril|mai|juin|juillet|aout|août|"
    r"septembre|octobre|novembre|decembre|décembre)\b",
    re.IGNORECASE,
)


# Journaux dates : sous notes/ mais ce sont des traces d'activite, pas des fiches
# d'etat. Au rang 0 ils occupaient le top devant la fiche canonique (audit
# 2026-09-25 : n04, n20, b44). Une requete historique desactive tout le prior
# (cf. `historique`), donc ils restent trouvables quand on les cherche.
JOURNAUX = ("notes/activity/daily/", "notes/planning/reconciliation/")


def rang_autorite(chemin: str) -> int:
    if chemin.startswith(JOURNAUX):
        return 2
    if chemin.startswith("raw/assets/ConvIA-Analysis/"):
        return 3
    if chemin.startswith("raw/"):
        return 4
    if chemin.startswith("wiki/sources/"):
        return 2
    if chemin.startswith("wiki/"):
        return 1
    return 0


def historique(requete: str) -> bool:
    """Vrai si la requete vise un episode date ou une conversation passee."""
    return bool(_HISTORIQUE.search(requete))


# Prior MULTIPLICATIF (phase D4, 2026-10-30). L ancien bonus additif
# `2.0 * (4 - rang) / 4 / 61` valait +0,033 pour le canon, soit le score RRF MAXIMAL
# d une note classee 1re dans les deux listes (2/61 = 0,033) : n importe quelle fiche
# du pool passait devant la meilleure conversation, meme quand aucune fiche ne
# repondait (« Rakazo backup » rate alors que 46 conversations en parlent).
# Multiplicatif : canon x1,30, wiki x1,225, sources/journaux x1,15, analyses x1,075,
# raw x1,0. Un canon 10e dans les deux listes (2/71*1,3 = 0,037) bat encore une
# conversation 1re partout (0,033) ; un canon 30e (0,029) ne la bat plus.
AMPLITUDE_DEFAUT = 0.3


def amplitude_autorite() -> float:
    """`VAULT_MCP_AUTORITE_MAX` : ecart canon/raw du prior (0 = desactive)."""
    try:
        return max(0.0, float(os.environ.get("VAULT_MCP_AUTORITE_MAX", str(AMPLITUDE_DEFAUT))))
    except ValueError:
        return AMPLITUDE_DEFAUT


def facteur_autorite(chemin: str, amplitude: float | None = None) -> float:
    """Multiplicateur du score fusionne : 1 + amplitude * (4 - rang) / 4."""
    a = amplitude_autorite() if amplitude is None else amplitude
    return 1.0 + a * (4 - rang_autorite(chemin)) / 4


__all__ = [
    "AMPLITUDE_DEFAUT",
    "JOURNAUX",
    "amplitude_autorite",
    "facteur_autorite",
    "historique",
    "rang_autorite",
]
