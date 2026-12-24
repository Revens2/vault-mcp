"""BM25 persiste par generation : CSR terme -> fragments, mappee par les serveurs.

POURQUOI (mesure 2026-10-30, 669k fragments, ~50 M postings)
-------------------------------------------------------------
Chaque serveur (8787, 8811) reconstruisait seul son BM25 a chaque generation :
relecture/tokenisation du miroir, puis tri de ~50 M postings et un cache npz de
457 Mo charge en tas. Desormais le WRITER publie `bm25.<gen>.bin` avec la
generation ; les serveurs le mappent en lecture (cache disque partage) et ne
construisent plus rien.

Contenu (fichier a sections de `meta_compacte`) :

  longueurs  float32 (n)      longueur en jetons de chaque fragment (ligne d'index)
  indptr     int64   (V+1)    CSR : postings du terme t dans [indptr[t], indptr[t+1])
  lignes     int32   (P)      ligne d'index du fragment
  tf         uint16  (P)      frequence du terme dans le fragment (bornee a 65535)
  vocab_off, vocab            mots UTF-8, par identifiant de terme
  hachages   uint64  (V)      blake2b-64 des mots, TRIES ; hachage_id = terme

Les poids BM25 ne sont PAS stockes : ils dependent de df et de la longueur moyenne,
qui changent a chaque publication. Ils sont calcules a la requete, sur les seuls
postings des termes de la requete, avec exactement les expressions de
`lexical.IndexBM25.assembler` (scores identiques au bit pres).

Les lignes BM25 SONT les lignes de l'index (memes metas, meme generation) : plus de
table `lieux` de 669k tuples.

Publication incrementale : les postings des lignes gardees sont recopies depuis la
CSR precedente (renumerotees), ceux des nouveaux fragments ajoutes, en deux passes
bornees (comptage puis placement) ; jamais 50 M postings en tas.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import uuid
from array import array
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from vault_mcp.lexical import K1, B, tokens
from vault_mcp.meta_compacte import Ecrivain, lire_sections, table_textes

VERSION = 1
TF_MAX = np.iinfo(np.uint16).max
# Postings traites par bloc : borne le tas des deux passes (~1 M * ~60 o).
_BLOC_POSTINGS = 1_000_000


def nom_bm25(generation: int) -> str:
    return f"bm25.{generation}.bin"


def _hacher(mot: str) -> int:
    return int.from_bytes(
        hashlib.blake2b(mot.encode("utf-8", "surrogatepass"), digest_size=8).digest(), "little"
    )


def _hachages(mots: Iterable[str]) -> NDArray[np.uint64]:
    return np.fromiter((_hacher(m) for m in mots), dtype=np.uint64)


# Flux de postings : (termes, lignes, tf), trois tableaux de meme longueur.
Postings = tuple[NDArray[np.int64], NDArray[np.int64], NDArray[np.int64]]


class Bm25Disque:
    """CSR mappee d'une generation. Aucune structure par terme ni par fragment en tas."""

    def __init__(self, entete: dict[str, Any], sections: dict[str, NDArray[Any]]) -> None:
        self.generation = int(entete["generation"])
        self.n = int(entete["n"])
        self.longueurs: NDArray[np.float32] = sections["longueurs"]
        self.indptr: NDArray[np.int64] = sections["indptr"]
        self.lignes: NDArray[np.int32] = sections["lignes"]
        self.tf: NDArray[np.uint16] = sections["tf"]
        self.vocab_off: NDArray[np.int64] = sections["vocab_off"]
        self.vocab: NDArray[np.uint8] = sections["vocab"]
        self.hachages: NDArray[np.uint64] = sections["hachages"]
        self.hachage_id: NDArray[np.int32] = sections["hachage_id"]
        # Meme expression que `IndexBM25.assembler` : `float(longueurs.mean())`.
        self.moyenne = float(self.longueurs.mean()) if self.n else 1.0
        if not (
            len(self.longueurs) == self.n
            and len(self.indptr) == len(self.vocab_off) == len(self.hachages) + 1
            and len(self.lignes) == len(self.tf) == int(self.indptr[-1])
        ):
            raise ValueError("bm25 : sections desalignees")

    @classmethod
    def ouvrir(cls, chemin: Path, generation: int, n: int) -> Bm25Disque:
        entete, sections = lire_sections(chemin)
        if int(entete.get("version", -1)) != VERSION:
            raise ValueError(f"{chemin.name} : version inattendue")
        if int(entete.get("generation", -1)) != generation or int(entete.get("n", -1)) != n:
            raise ValueError(f"{chemin.name} : generation ou taille inattendue")
        return cls(entete, sections)

    @property
    def nb_termes(self) -> int:
        return len(self.hachages)

    def mot(self, terme: int) -> str:
        a, b = int(self.vocab_off[terme]), int(self.vocab_off[terme + 1])
        return self.vocab[a:b].tobytes().decode("utf-8", "surrogatepass")

    def terme(self, mot: str) -> int | None:
        h = np.uint64(_hacher(mot))
        a = int(np.searchsorted(self.hachages, h, side="left"))
        b = int(np.searchsorted(self.hachages, h, side="right"))
        for k in range(a, b):  # plusieurs seulement en cas de collision 64 bits
            terme = int(self.hachage_id[k])
            if self.mot(terme) == mot:
                return terme
        return None

    def scores(self, requete: str) -> NDArray[np.float32]:
        s = np.zeros(self.n, dtype=np.float32)
        for j in dict.fromkeys(tokens(requete)):
            t = self.terme(j)
            if t is None:
                continue
            a, b = int(self.indptr[t]), int(self.indptr[t + 1])
            if a == b:
                continue
            lignes = self.lignes[a:b]
            tf = self.tf[a:b].astype(np.float32)
            df = np.array([b - a], dtype=np.float32)
            idf = np.log1p((self.n - df + 0.5) / (df + 0.5)).astype(np.float32)
            norme = K1 * (1 - B + B * self.longueurs[lignes] / max(self.moyenne, 1.0))
            poids = np.repeat(idf, b - a) * tf * (K1 + 1) / (tf + norme)
            # Un terme n'a qu'un posting par fragment : pas de doublon dans `lignes`.
            s[lignes] += poids.astype(np.float32, copy=False)
        return s

    def postings_gardes(
        self, renumerotation: NDArray[np.int64]
    ) -> Callable[[], Iterator[Postings]]:
        """Flux des postings dont la ligne survit (`renumerotation[ligne] >= 0`)."""

        def flux() -> Iterator[Postings]:
            indptr = self.indptr
            v = self.nb_termes
            t0 = 0
            while t0 < v:
                limite = int(indptr[t0]) + _BLOC_POSTINGS
                t1 = max(int(np.searchsorted(indptr, limite, side="right")) - 1, t0 + 1)
                t1 = min(t1, v)
                a, b = int(indptr[t0]), int(indptr[t1])
                if b > a:
                    termes = np.repeat(
                        np.arange(t0, t1, dtype=np.int64), np.diff(indptr[t0 : t1 + 1])
                    )
                    lignes = renumerotation[self.lignes[a:b]]
                    garde = lignes >= 0
                    yield termes[garde], lignes[garde], self.tf[a:b][garde].astype(np.int64)
                t0 = t1

        return flux


class Vocabulaire:
    """Mot -> terme : table disque (si fournie) + ajouts de cette publication."""

    def __init__(self, base: Bm25Disque | None = None) -> None:
        self._base = base
        self._depart = base.nb_termes if base is not None else 0
        self.ajouts: dict[str, int] = {}
        self._connus: dict[str, int] = {}

    def __len__(self) -> int:
        return self._depart + len(self.ajouts)

    def id(self, mot: str) -> int:
        terme = self.ajouts.get(mot)
        if terme is not None:
            return terme
        if self._base is not None:
            terme = self._connus.get(mot)
            if terme is not None:
                return terme
            trouve = self._base.terme(mot)
            if trouve is not None:
                self._connus[mot] = trouve
                return trouve
        terme = self._depart + len(self.ajouts)
        self.ajouts[mot] = terme
        return terme


def postings_texte(
    texte: str, vocab: Vocabulaire
) -> tuple[NDArray[np.int64], NDArray[np.int64], int]:
    """(termes uniques, tf, longueur) : meme decoupage que `lexical.postings`."""
    jetons = tokens(texte)
    if not jetons:
        vide = np.empty(0, dtype=np.int64)
        return vide, vide, 0
    comptes: dict[str, int] = {}
    for j in jetons:
        comptes[j] = comptes.get(j, 0) + 1
    ids = np.fromiter((vocab.id(j) for j in comptes), dtype=np.int64, count=len(comptes))
    tf = np.fromiter(comptes.values(), dtype=np.int64, count=len(comptes))
    ordre = np.argsort(ids)
    return ids[ordre], tf[ordre], len(jetons)


class _Accumulateur:
    """Postings de nouveaux fragments, en fichiers temporaires (pas en tas)."""

    def __init__(self, repertoire: Path, jeton: str) -> None:
        self._chemins = [repertoire / f"bm25.tmp.{jeton}.{nom}" for nom in ("t", "f", "c")]
        self._flux = [p.open("wb") for p in self._chemins]
        self.longueurs = array("f")
        self.postings = 0

    def ajouter(self, termes: NDArray[np.int64], tf: NDArray[np.int64], longueur: int) -> None:
        self._flux[0].write(termes.astype(np.int32).tobytes())
        self._flux[1].write(np.minimum(tf, TF_MAX).astype(np.uint16).tobytes())
        self._flux[2].write(np.int64(len(termes)).tobytes())
        self.longueurs.append(float(longueur))
        self.postings += len(termes)

    def flux(self, premiere_ligne: int) -> Callable[[], Iterator[Postings]]:
        for f in self._flux:
            f.flush()
        n = len(self.longueurs)

        def lire() -> Iterator[Postings]:
            if not n or not self.postings:
                return
            termes = np.memmap(self._chemins[0], dtype=np.int32, mode="r")
            tf = np.memmap(self._chemins[1], dtype=np.uint16, mode="r")
            comptes = np.fromfile(self._chemins[2], dtype=np.int64)
            offsets = np.zeros(n + 1, dtype=np.int64)
            np.cumsum(comptes, out=offsets[1:])
            r0 = 0
            while r0 < n:
                r1 = int(np.searchsorted(offsets, offsets[r0] + _BLOC_POSTINGS, side="right")) - 1
                r1 = min(max(r1, r0 + 1), n)
                a, b = int(offsets[r0]), int(offsets[r1])
                lignes = np.repeat(
                    np.arange(premiere_ligne + r0, premiere_ligne + r1, dtype=np.int64),
                    comptes[r0:r1],
                )
                yield termes[a:b].astype(np.int64), lignes, tf[a:b].astype(np.int64)
                r0 = r1

        return lire

    def fermer(self) -> None:
        for f in self._flux:
            with contextlib.suppress(OSError):
                f.close()
        for p in self._chemins:
            with contextlib.suppress(OSError):
                p.unlink()


def _ecrire_csr(
    ecrivain: Ecrivain, nb_termes: int, flux: Sequence[Callable[[], Iterator[Postings]]]
) -> None:
    """CSR en deux passes bornees : comptage par terme, puis placement par curseur.

    L'ordre des postings au sein d'un terme est indifferent pour le score (une seule
    addition par fragment et par terme), mais il est deterministe : ordre des flux.
    """
    comptes = np.zeros(nb_termes, dtype=np.int64)
    for f in flux:
        for termes, _, _ in f():
            comptes += np.bincount(termes, minlength=nb_termes)
    indptr = np.zeros(nb_termes + 1, dtype=np.int64)
    np.cumsum(comptes, out=indptr[1:])
    del comptes
    total = int(indptr[-1])
    ecrivain.ajouter("indptr", indptr)
    lignes_out = ecrivain.reserver("lignes", np.int32, total)
    tf_out = ecrivain.reserver("tf", np.uint16, total)
    curseur = indptr[:-1].copy()
    for f in flux:
        for termes, lignes, tf in f():
            if not len(termes):
                continue
            ordre = np.argsort(termes, kind="stable")
            tries = termes[ordre]
            rang = np.arange(len(tries), dtype=np.int64) - np.searchsorted(tries, tries, "left")
            destination = curseur[tries] + rang
            lignes_out[destination] = lignes[ordre]
            tf_out[destination] = tf[ordre]
            uniques, nombres = np.unique(tries, return_counts=True)
            curseur[uniques] += nombres


def _ecrire_vocab(
    ecrivain: Ecrivain, base: Bm25Disque | None, ajouts: dict[str, int]
) -> None:
    off_n, octets_n = table_textes(ajouts)
    hach_n = _hachages(ajouts)
    ids_n = np.fromiter(ajouts.values(), dtype=np.int32, count=len(ajouts))
    if base is not None:
        off = np.concatenate((base.vocab_off, base.vocab_off[-1] + off_n[1:]))
        ecrivain.ajouter("vocab_off", off)
        ecrivain.ajouter_morceaux("vocab", np.uint8, [base.vocab, octets_n])
        hach = np.concatenate((base.hachages, hach_n))
        ids = np.concatenate((base.hachage_id, ids_n))
    else:
        ecrivain.ajouter("vocab_off", off_n)
        ecrivain.ajouter("vocab", octets_n)
        hach, ids = hach_n, ids_n
    ordre = np.argsort(hach, kind="stable")
    ecrivain.ajouter("hachages", hach[ordre])
    ecrivain.ajouter("hachage_id", ids[ordre].astype(np.int32))


def _publier_fichier(
    cible: Path,
    generation: int,
    longueurs: Callable[[], Iterable[NDArray[np.float32]]],
    n: int,
    base: Bm25Disque | None,
    vocab: Vocabulaire,
    flux: Sequence[Callable[[], Iterator[Postings]]],
) -> None:
    ecrivain = Ecrivain(cible)
    try:
        ecrivain.ajouter_morceaux("longueurs", np.float32, longueurs())
        _ecrire_csr(ecrivain, len(vocab), flux)
        _ecrire_vocab(ecrivain, base, vocab.ajouts)
        ecrivain.terminer({"version": VERSION, "generation": generation, "n": n})
    except BaseException:
        ecrivain.abandonner()
        with contextlib.suppress(OSError):
            cible.unlink()
        raise


def ecrire_fusion(
    cible: Path,
    generation: int,
    ancien: Bm25Disque,
    garde: NDArray[np.int64],
    textes_nouveaux: Iterable[str],
) -> None:
    """`bm25.<gen>.bin` = lignes `garde` de `ancien` (renumerotees) + nouveaux fragments.

    `textes_nouveaux` : texte BM25 de chaque nouveau fragment, dans l'ordre des
    nouvelles lignes (`chemin titre texte`, comme le build historique).
    """
    m = len(garde)
    renumerotation = np.full(ancien.n, -1, dtype=np.int64)
    renumerotation[garde] = np.arange(m, dtype=np.int64)
    vocab = Vocabulaire(ancien)
    acc = _Accumulateur(cible.parent, f"{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        for texte in textes_nouveaux:
            acc.ajouter(*postings_texte(texte, vocab))
        nouvelles = np.frombuffer(acc.longueurs, dtype=np.float32)

        def longueurs() -> Iterator[NDArray[np.float32]]:
            yield ancien.longueurs[garde]
            yield nouvelles

        _publier_fichier(
            cible, generation, longueurs, m + len(nouvelles), ancien, vocab,
            [ancien.postings_gardes(renumerotation), acc.flux(m)],
        )
    finally:
        acc.fermer()


def ecrire_complet(cible: Path, generation: int, textes: Iterable[str]) -> int:
    """`bm25.<gen>.bin` construit de zero (full, amorcage). Rend le nombre de lignes."""
    vocab = Vocabulaire()
    acc = _Accumulateur(cible.parent, f"{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        for texte in textes:
            acc.ajouter(*postings_texte(texte, vocab))
        longueurs_tab = np.frombuffer(acc.longueurs, dtype=np.float32)

        def longueurs() -> Iterator[NDArray[np.float32]]:
            yield longueurs_tab

        n = len(longueurs_tab)
        _publier_fichier(cible, generation, longueurs, n, None, vocab, [acc.flux(0)])
        return n
    finally:
        acc.fermer()


def texte_bm25(chemin: str, titre: str, texte: str) -> str:
    """Texte indexe d'un fragment : identique au build historique de `index.py`."""
    return f"{chemin} {titre} {texte}"


__all__ = [
    "Bm25Disque",
    "ecrire_complet",
    "ecrire_fusion",
    "nom_bm25",
    "texte_bm25",
]
