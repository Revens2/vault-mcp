"""BM25 en memoire sur le texte complet des fragments.

L'ancien lexical comptait la presence des mots de la requete dans `titre + apercu(240)
+ chemin` : un identifiant exact situe apres le 240e caractere d'un fragment etait
invisible, et un mot frequent (« vps ») pesait autant qu'un identifiant rare.

Matrice creuse CSR terme -> fragments, poids BM25 precalcules : une requete coute
quelques lectures de colonnes, pas un balayage des 240k fragments.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

K1 = 1.2
B = 0.75

# Mots contenant tirets/points/underscores gardes entiers (ORA-01555, ProtectSystem=strict
# est coupe sur `=`), ET leurs sous-parties : « unattended-upgrades » matche « unattended ».
_JETON = re.compile(r"[\w][\w.\-]*[\w]|\w", re.UNICODE)
_SOUS = re.compile(r"[^\W_]+", re.UNICODE)
_VIDES = frozenset(
    [
        "le", "la", "les", "de", "des", "du", "un", "une", "et", "ou", "en", "au", "aux",
        "a", "pour", "par", "sur", "dans", "avec", "est", "sont", "ce", "ces", "qui", "que",
        "quoi", "comment", "pourquoi", "quel", "quelle",
        "the", "of", "and", "to", "in", "for", "on", "is", "it", "with",
    ]
)

# Toute la plage BMP (hors surrogates) est couverte : NFKD deplie aussi bien les
# accents que « … » -> "...", « ² » -> "2", « ᵉ », les formes de compatibilite, etc.
# Restreindre a des plages devinees laissait 40 fragments sur 20 000 divergents.
# S'y ajoutent les alphanumeriques mathematiques (astral) et les lettres en
# carre/encercles. Le pliage est precalcule une fois (NFKD + suppression des
# marques) puis applique par `translate`, ~5x plus rapide qu'un `unicodedata.normalize`
# par fragment.
_ASTRAL = (
    (0x1D400, 0x1D800),
    (0x1F100, 0x1F200),
)


def _table_pliage() -> dict[int, str]:
    table: dict[int, str] = {}
    points: list[int] = [
        *range(0x0000, 0xD800), *range(0xE000, 0x10000),
    ]
    for debut, fin in _ASTRAL:
        points.extend(range(debut, fin))
    for point in points:
        caractere = chr(point)
        replie = "".join(
            c for c in unicodedata.normalize("NFKD", caractere) if not unicodedata.combining(c)
        )
        if replie != caractere:
            table[point] = replie
    return table


def _table_pliage() -> dict[int, str]:
    table: dict[int, str] = {}
    points: list[int] = [
        *range(0x0000, 0xD800), *range(0xE000, 0x10000),
    ]
    for debut, fin in _ASTRAL:
        points.extend(range(debut, fin))
    for point in points:
        caractere = chr(point)
        replie = "".join(
            c for c in unicodedata.normalize("NFKD", caractere) if not unicodedata.combining(c)
        )
        if replie != caractere:
            table[point] = replie
    return table


_PLIAGE = _table_pliage()


def _plier(texte: str) -> str:
    return texte.lower().translate(_PLIAGE)


def tokens(texte: str) -> list[str]:
    sortie: list[str] = []
    for jeton in _JETON.findall(_plier(texte)):
        if "-" in jeton or "." in jeton or "_" in jeton:
            parties = _SOUS.findall(jeton)
            if len(parties) > 1:
                sortie.append(jeton)
            sortie.extend(p for p in parties if p not in _VIDES and (len(p) > 1 or p.isdigit()))
        elif jeton not in _VIDES and (len(jeton) > 1 or jeton.isdigit()):
            # Cas courant (aucun separateur) : `_SOUS` rendrait [jeton], inutile.
            sortie.append(jeton)
    return sortie


_VIDE_INT32: NDArray[np.int32] = np.empty(0, dtype=np.int32)


def postings(texte: str, vocab: dict[str, int]) -> tuple[NDArray[np.int32], NDArray[np.int32], int]:
    """(termes uniques, tf, longueur en jetons) d'un texte, ids alloues dans `vocab`."""
    jetons = tokens(texte)
    if not jetons:
        return _VIDE_INT32, _VIDE_INT32, 0
    ids = np.fromiter(
        (vocab.setdefault(j, len(vocab)) for j in jetons), dtype=np.int32, count=len(jetons)
    )
    uniques, comptes = np.unique(ids, return_counts=True)
    return uniques, comptes.astype(np.int32, copy=False), len(jetons)


@dataclass
class IndexBM25:
    vocab: dict[str, int]
    indptr: NDArray[np.int64]
    lignes: NDArray[np.int32]
    poids: NDArray[np.float32]
    n: int

    @classmethod
    def construire(cls, textes: Sequence[str]) -> IndexBM25:
        # Postings accumules en petits tableaux numpy par fragment, puis tries par terme :
        # des listes Python par terme couteraient plusieurs Go sur 240k fragments.
        vocab: dict[str, int] = {}
        termes_parts: list[NDArray[np.int32]] = []
        tf_parts: list[NDArray[np.int32]] = []
        docs_parts: list[NDArray[np.int32]] = []
        n = len(textes)
        longueurs = np.zeros(n, dtype=np.float32)
        for i, texte in enumerate(textes):
            uniques, comptes, longueur = postings(texte, vocab)
            longueurs[i] = longueur
            if not len(uniques):
                continue
            termes_parts.append(uniques)
            tf_parts.append(comptes)
            docs_parts.append(np.full(len(uniques), i, dtype=np.int32))
        return cls.assembler(vocab, termes_parts, tf_parts, docs_parts, longueurs, n)

    @classmethod
    def assembler(
        cls,
        vocab: dict[str, int],
        termes_parts: Sequence[NDArray[np.int32]],
        tf_parts: Sequence[NDArray[np.int32]],
        docs_parts: Sequence[NDArray[np.int32]],
        longueurs: NDArray[np.float32],
        n: int,
    ) -> IndexBM25:
        """Construit la CSR a partir de postings par fragment deja tokenises.

        Partage par `construire` (lecture du texte) et par le cache BM25 de
        `index.py` (postings reutilises d'une generation a l'autre).
        """
        moyenne = float(longueurs.mean()) if n else 1.0
        if termes_parts:
            termes = np.concatenate(termes_parts)
            lignes = np.concatenate(docs_parts)
            tf = np.concatenate(tf_parts).astype(np.float32, copy=False)
            ordre = np.argsort(termes, kind="stable")
            termes = termes[ordre]
            lignes = lignes[ordre]
            tf = tf[ordre]
        else:
            termes = lignes = np.empty(0, dtype=np.int32)
            tf = np.empty(0, dtype=np.float32)
        indptr = np.zeros(len(vocab) + 1, dtype=np.int64)
        np.cumsum(np.bincount(termes, minlength=len(vocab)), out=indptr[1:])
        df = np.diff(indptr).astype(np.float32)
        idf = np.log1p((n - df + 0.5) / (df + 0.5)).astype(np.float32)
        norme = K1 * (1 - B + B * longueurs[lignes] / max(moyenne, 1.0))
        poids = np.repeat(idf, np.diff(indptr)) * tf * (K1 + 1) / (tf + norme)
        return cls(vocab, indptr, lignes.astype(np.int32, copy=False), poids.astype(np.float32), n)

    def scores(self, requete: str) -> NDArray[np.float32]:
        s = np.zeros(self.n, dtype=np.float32)
        for j in dict.fromkeys(tokens(requete)):
            t = self.vocab.get(j)
            if t is None:
                continue
            a, b = self.indptr[t], self.indptr[t + 1]
            np.add.at(s, self.lignes[a:b], self.poids[a:b])
        return s


__all__ = ["IndexBM25", "postings", "tokens"]
