"""Metadonnees de l'index en colonnes mappees, et format de fichier a sections.

POURQUOI (mesure sur `vps-etude`, 2026-10-30, ~669 000 fragments)
-----------------------------------------------------------------
`meta.json` (279 Mo) deserialise en dictionnaires puis en `MetaFragment` occupait
1,5 a 2,5 Go de tas Python dans CHAQUE processus lecteur (deux serveurs, le worker,
la voie fraiche), double a chaque publication le temps de relire la generation
suivante. Le worker payait ce prix pour reindexer cinq chemins.

`fragments.<gen>.bin` porte les memes informations en colonnes :

  chemin_id, titre_id, rang    int32 par fragment
  chemins, titres              tables dedoublonnees (UTF-8 + decalages)
  apercus                      UTF-8 + decalages, jamais decode d'avance
  note_lignes, note_off        lignes de chaque note, dans l'ordre d'apparition

Le fichier est mappe en lecture seule : ses pages sont du cache disque, partage
entre les processus et reclamable, pas du tas. Seule la table des chemins (quelques
dizaines de milliers de chaines) est decodee au chargement.

`meta.json` reste le SEUL point de commit et conserve les fragments : ce fichier
n'est qu'une projection, nommee par generation comme les vecteurs. Absent ou
illisible, le lecteur retombe sur le JSON. C'est aussi ce qui rend le retour au
code precedent trivial : il ignore ce fichier.

FORMAT A SECTIONS
-----------------
    MAGIE | sections alignees sur 64 octets | entete JSON | taille u64 | MAGIE

L'entete est ecrit EN DERNIER : un fichier tronque n'a pas de queue valide et il est
refuse, sans somme de controle a recalculer sur un fichier qu'on veut justement ne
pas lire en entier.
"""

from __future__ import annotations

import json
import mmap
import operator
import os
import struct
from array import array
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, overload

import numpy as np
from numpy.typing import DTypeLike, NDArray

MAGIE = b"VMCSECT1"
ALIGNEMENT = 64
_QUEUE = struct.Struct("<Q")
_TAILLE_QUEUE = _QUEUE.size + len(MAGIE)

# Decoupage des iterations completes : `tolist()` par blocs garde les boucles rapides
# sans jamais materialiser une colonne entiere en objets Python.
_BLOC = 8192

# L'index contient le vault en clair : mode identique a celui des autres fichiers.
MODE_FICHIER = 0o600


def nom_fragments(generation: int) -> str:
    return f"fragments.{generation}.bin"


@dataclass(frozen=True)
class MetaFragment:
    chemin: str
    rang: int
    titre: str
    apercu: str


# ------------------------------------------------------------ fichier a sections


class Ecrivain:
    """Ecrit un fichier a sections. `terminer()` rend le fichier valide et durable."""

    def __init__(self, cible: Path) -> None:
        self._cible = cible
        self._flux: BinaryIO = cible.open("wb")
        self._flux.write(MAGIE)
        self._sections: dict[str, dict[str, Any]] = {}
        self._cartes: list[np.memmap[Any, Any]] = []

    def _aligner(self) -> int:
        position = self._flux.seek(0, os.SEEK_END)
        reste = position % ALIGNEMENT
        if reste:
            self._flux.write(b"\0" * (ALIGNEMENT - reste))
            position += ALIGNEMENT - reste
        return position

    def ajouter(self, nom: str, tableau: NDArray[Any]) -> None:
        tableau = np.ascontiguousarray(tableau)
        position = self._aligner()
        self._sections[nom] = {
            "dtype": tableau.dtype.str,
            "offset": position,
            "taille": int(tableau.size),
        }
        self._flux.write(memoryview(tableau).cast("B"))

    def ajouter_morceaux(
        self, nom: str, dtype: DTypeLike, morceaux: Iterable[NDArray[Any]]
    ) -> None:
        """Section ecrite morceau par morceau : jamais materialisee en entier."""
        forme = np.dtype(dtype)
        position = self._aligner()
        total = 0
        for morceau in morceaux:
            bloc = np.ascontiguousarray(morceau, dtype=forme)
            if bloc.size:
                self._flux.write(memoryview(bloc).cast("B"))
                total += int(bloc.size)
        self._sections[nom] = {"dtype": forme.str, "offset": position, "taille": total}

    def reserver(self, nom: str, dtype: DTypeLike, taille: int) -> NDArray[Any]:
        """Section de `taille` elements, ecrite ensuite par memmap, hors du tas."""
        forme = np.dtype(dtype)
        position = self._aligner()
        self._sections[nom] = {"dtype": forme.str, "offset": position, "taille": taille}
        if taille == 0:
            return np.empty(0, dtype=forme)
        self._flux.flush()
        self._flux.truncate(position + taille * forme.itemsize)
        carte: np.memmap[Any, Any] = np.memmap(
            self._cible, dtype=forme, mode="r+", offset=position, shape=(taille,)
        )
        self._cartes.append(carte)
        return carte

    def terminer(self, entete: Mapping[str, Any]) -> None:
        for carte in self._cartes:
            carte.flush()
        self._cartes.clear()
        self._aligner()
        corps = json.dumps({"entete": dict(entete), "sections": self._sections}).encode("utf-8")
        self._flux.write(corps + _QUEUE.pack(len(corps)) + MAGIE)
        self._flux.flush()
        os.fsync(self._flux.fileno())
        self._flux.close()
        self._cible.chmod(MODE_FICHIER)

    def abandonner(self) -> None:
        self._cartes.clear()
        self._flux.close()


def lire_sections(chemin: Path) -> tuple[dict[str, Any], dict[str, NDArray[Any]]]:
    """Mappe le fichier. Les tableaux rendus gardent le mapping vivant par leur `base`.

    Leve `ValueError` si le fichier n'est pas complet, `OSError` s'il est illisible.
    """
    with chemin.open("rb") as flux:
        taille = os.fstat(flux.fileno()).st_size
        if taille < len(MAGIE) + _TAILLE_QUEUE:
            raise ValueError(f"fichier a sections tronque : {chemin.name}")
        carte = mmap.mmap(flux.fileno(), 0, access=mmap.ACCESS_READ)
    queue = carte[taille - _TAILLE_QUEUE :]
    if carte[: len(MAGIE)] != MAGIE or queue[_QUEUE.size :] != MAGIE:
        raise ValueError(f"fichier a sections incomplet : {chemin.name}")
    longueur = _QUEUE.unpack(queue[: _QUEUE.size])[0]
    debut = taille - _TAILLE_QUEUE - longueur
    if debut < len(MAGIE):
        raise ValueError(f"fichier a sections incoherent : {chemin.name}")
    document = json.loads(carte[debut : taille - _TAILLE_QUEUE])
    sections = {}
    for nom, info in document["sections"].items():
        forme = np.dtype(info["dtype"])
        compte = int(info["taille"])
        sections[nom] = (
            np.frombuffer(carte, dtype=forme, count=compte, offset=int(info["offset"]))
            if compte
            else np.empty(0, dtype=forme)
        )
    return document["entete"], sections


def table_textes(textes: Iterable[str]) -> tuple[NDArray[np.int64], NDArray[np.uint8]]:
    """(decalages, octets UTF-8) d'une sequence de chaines."""
    decalages = array("q", [0])
    tampon = bytearray()
    for texte in textes:
        # `surrogatepass` : une chaine venue du JSON peut porter un surrogate isole.
        tampon += texte.encode("utf-8", "surrogatepass")
        decalages.append(len(tampon))
    return np.array(decalages, dtype=np.int64), np.frombuffer(bytes(tampon), dtype=np.uint8)


def texte_de(decalages: NDArray[np.int64], octets: NDArray[np.uint8], i: int) -> str:
    return octets[decalages[i] : decalages[i + 1]].tobytes().decode("utf-8", "surrogatepass")


def lire_table(decalages: NDArray[np.int64], octets: NDArray[np.uint8]) -> list[str]:
    bornes = decalages.tolist()
    brut = octets.tobytes()
    return [
        brut[a:b].decode("utf-8", "surrogatepass")
        for a, b in zip(bornes, bornes[1:], strict=False)
    ]


def plages(indices: NDArray[np.integer[Any]]) -> list[tuple[int, int]]:
    """Plages [a, b) contigues d'une suite croissante d'indices."""
    if not len(indices):
        return []
    ruptures = np.flatnonzero(np.diff(indices) != 1) + 1
    debuts = np.concatenate(([0], ruptures))
    fins = np.concatenate((ruptures, [len(indices)]))
    return [
        (int(indices[d]), int(indices[f - 1]) + 1)
        for d, f in zip(debuts.tolist(), fins.tolist(), strict=True)
    ]


def rassembler_textes(
    decalages: NDArray[np.int64], octets: NDArray[np.uint8], indices: NDArray[np.integer[Any]]
) -> tuple[NDArray[np.int64], list[NDArray[np.uint8]]]:
    """Sous-table des chaines `indices` (croissants) : decalages + morceaux d'octets.

    Les morceaux sont des VUES du mapping, une par plage contigue : rien n'est copie
    avant l'ecriture.
    """
    longueurs = decalages[indices + 1] - decalages[indices]
    nouveaux = np.zeros(len(indices) + 1, dtype=np.int64)
    np.cumsum(longueurs, out=nouveaux[1:])
    morceaux = [octets[decalages[a] : decalages[b]] for a, b in plages(indices)]
    return nouveaux, morceaux


# ----------------------------------------------------------------- metadonnees


def _colonnes(metas: Iterable[MetaFragment]) -> dict[str, NDArray[Any]]:
    """Colonnes de `metas`, en memoire. Les chemins gardent leur ordre d'apparition :
    c'est l'ordre de `fragments_par_note`, dont les classements a egalite dependent."""
    chemins: dict[str, int] = {}
    titres: dict[str, int] = {}
    chemin_id = array("i")
    titre_id = array("i")
    rang = array("i")
    apercus_off = array("q", [0])
    apercus = bytearray()
    for meta in metas:
        chemin_id.append(chemins.setdefault(meta.chemin, len(chemins)))
        titre_id.append(titres.setdefault(meta.titre, len(titres)))
        rang.append(meta.rang)
        apercus += meta.apercu.encode("utf-8", "surrogatepass")
        apercus_off.append(len(apercus))
    ids = np.array(chemin_id, dtype=np.int32)
    chemins_off, chemins_octets = table_textes(chemins)
    titres_off, titres_octets = table_textes(titres)
    return {
        "chemin_id": ids,
        "titre_id": np.array(titre_id, dtype=np.int32),
        "rang": np.array(rang, dtype=np.int32),
        "chemins_off": chemins_off,
        "chemins": chemins_octets,
        "titres_off": titres_off,
        "titres": titres_octets,
        "apercus_off": np.array(apercus_off, dtype=np.int64),
        "apercus": np.frombuffer(bytes(apercus), dtype=np.uint8),
        **_index_notes(ids, len(chemins)),
    }


def _index_notes(ids: NDArray[np.int32], nb_notes: int) -> dict[str, NDArray[Any]]:
    comptes = np.bincount(ids, minlength=nb_notes).astype(np.int64)
    note_off = np.zeros(nb_notes + 1, dtype=np.int64)
    np.cumsum(comptes, out=note_off[1:])
    return {
        "note_lignes": np.argsort(ids, kind="stable").astype(np.int32),
        "note_off": note_off,
    }


class MetasCompactes(Sequence[MetaFragment]):
    """Sequence de `MetaFragment` construits a la demande depuis les colonnes.

    Se lit comme l'ancienne `list[MetaFragment]`. Un acces par ligne decode une chaine :
    les boucles chaudes passent par les colonnes (`chemin_ids`, `note_lignes`...).
    """

    __slots__ = (
        "_apercus",
        "_apercus_off",
        "_chemin_id",
        "_chemins_octets",
        "_chemins_off",
        "_note_lignes",
        "_note_off",
        "_rang",
        "_titre_id",
        "_titres",
        "_titres_off",
        "chemins",
    )

    def __init__(self, colonnes: Mapping[str, NDArray[Any]]) -> None:
        self._chemin_id = colonnes["chemin_id"]
        self._titre_id = colonnes["titre_id"]
        self._rang = colonnes["rang"]
        self._titres_off = colonnes["titres_off"]
        self._titres = colonnes["titres"]
        self._apercus_off = colonnes["apercus_off"]
        self._apercus = colonnes["apercus"]
        self._note_lignes = colonnes["note_lignes"]
        self._note_off = colonnes["note_off"]
        self._chemins_off = colonnes["chemins_off"]
        self._chemins_octets = colonnes["chemins"]
        self.chemins: list[str] = lire_table(self._chemins_off, self._chemins_octets)
        n = len(self._chemin_id)
        if not (
            len(self._titre_id) == len(self._rang) == len(self._note_lignes) == n
            and len(self._apercus_off) == n + 1
            and len(self._note_off) == len(self.chemins) + 1
        ):
            raise ValueError("colonnes de metadonnees desalignees")

    @classmethod
    def depuis_fragments(cls, metas: Iterable[MetaFragment]) -> MetasCompactes:
        return cls(_colonnes(metas))

    @classmethod
    def ouvrir(cls, chemin: Path, generation: int) -> MetasCompactes:
        """Mappe `fragments.<gen>.bin`. Leve `ValueError` s'il n'est pas de cette generation."""
        entete, sections = lire_sections(chemin)
        if int(entete.get("generation", -1)) != generation:
            raise ValueError(f"{chemin.name} : generation inattendue")
        return cls(sections)

    def __len__(self) -> int:
        return len(self._chemin_id)

    def _meta(self, i: int) -> MetaFragment:
        return MetaFragment(
            chemin=self.chemins[int(self._chemin_id[i])],
            rang=int(self._rang[i]),
            titre=self.titre(i),
            apercu=self.apercu(i),
        )

    def titre(self, i: int) -> str:
        return texte_de(self._titres_off, self._titres, int(self._titre_id[i]))

    def apercu(self, i: int) -> str:
        return texte_de(self._apercus_off, self._apercus, int(i))

    @overload
    def __getitem__(self, i: int) -> MetaFragment: ...

    @overload
    def __getitem__(self, i: slice) -> list[MetaFragment]: ...

    def __getitem__(self, i: int | slice) -> MetaFragment | list[MetaFragment]:
        if isinstance(i, slice):
            return [self._meta(j) for j in range(*i.indices(len(self)))]
        position = operator.index(i)  # accepte les entiers numpy de `fragments_par_note`
        if position < 0:
            position += len(self)
        if not 0 <= position < len(self):
            raise IndexError(position)
        return self._meta(position)

    def __iter__(self) -> Iterator[MetaFragment]:
        return self.selection(np.arange(len(self), dtype=np.int64))

    def blocs(self, taille: int = _BLOC) -> Iterator[list[tuple[str, int, str, str]]]:
        """(chemin, rang, titre, apercu) par blocs bornes, dans l'ordre des lignes."""
        chemins = self.chemins
        titres_off = self._titres_off
        titres = self._titres
        cache_titres: dict[int, str] = {}
        for debut in range(0, len(self), taille):
            fin = min(debut + taille, len(self))
            ids = self._chemin_id[debut:fin].tolist()
            rangs = self._rang[debut:fin].tolist()
            tids = self._titre_id[debut:fin].tolist()
            bornes = self._apercus_off[debut : fin + 1].tolist()
            a0 = bornes[0]
            brut = self._apercus[a0 : bornes[-1]].tobytes()
            sortie = []
            for k, (chemin, rang, tid) in enumerate(zip(ids, rangs, tids, strict=True)):
                titre = cache_titres.get(tid)
                if titre is None:
                    if len(cache_titres) > 65536:
                        cache_titres.clear()
                    titre = cache_titres[tid] = texte_de(titres_off, titres, tid)
                apercu = brut[bornes[k] - a0 : bornes[k + 1] - a0].decode(
                    "utf-8", "surrogatepass"
                )
                sortie.append((chemins[chemin], rang, titre, apercu))
            yield sortie

    def selection(self, lignes: NDArray[np.integer[Any]]) -> Iterator[MetaFragment]:
        """Fragments de `lignes`, dans cet ordre, par blocs bornes."""
        chemins = self.chemins
        for debut in range(0, len(lignes), _BLOC):
            bloc = lignes[debut : debut + _BLOC]
            ids = self._chemin_id[bloc].tolist()
            rangs = self._rang[bloc].tolist()
            titres = self._titre_id[bloc].tolist()
            hauts = self._apercus_off[bloc + 1].tolist()
            bas = self._apercus_off[bloc].tolist()
            for chemin, rang, titre, a, b in zip(ids, rangs, titres, bas, hauts, strict=True):
                yield MetaFragment(
                    chemin=chemins[chemin],
                    rang=rang,
                    titre=texte_de(self._titres_off, self._titres, titre),
                    apercu=self._apercus[a:b].tobytes().decode("utf-8", "surrogatepass"),
                )

    # Colonnes brutes, pour les boucles vectorisees (recherche, publication).

    @property
    def rangs(self) -> NDArray[np.int32]:
        return self._rang

    @property
    def chemin_ids(self) -> NDArray[np.int32]:
        return self._chemin_id

    @property
    def note_lignes(self) -> NDArray[np.int32]:
        return self._note_lignes

    @property
    def note_off(self) -> NDArray[np.int64]:
        return self._note_off

    @property
    def nb_notes(self) -> int:
        return len(self.chemins)

    def par_note(self) -> dict[str, NDArray[np.int32]]:
        """{chemin: lignes}, chemins dans l'ordre d'apparition, lignes croissantes."""
        bornes = self._note_off.tolist()
        return {
            chemin: self._note_lignes[bornes[i] : bornes[i + 1]]
            for i, chemin in enumerate(self.chemins)
        }

    def lignes_hors(self, chemins: Iterable[str]) -> NDArray[np.int64]:
        """Lignes de toutes les notes SAUF `chemins`, en ordre croissant."""
        retires = set(chemins)
        ids = [i for i, chemin in enumerate(self.chemins) if chemin in retires]
        if not ids:
            return np.arange(len(self), dtype=np.int64)
        return np.flatnonzero(~np.isin(self._chemin_id, ids))

    def lieu(self, i: int) -> tuple[str, int]:
        return self.chemins[int(self._chemin_id[i])], int(self._rang[i])

    # ------------------------------------------------------------- publication

    def ecrire_fusion(
        self,
        cible: Path,
        generation: int,
        garde: NDArray[np.int64],
        nouvelles: Sequence[MetaFragment],
    ) -> None:
        """Ecrit `fragments.<gen>.bin` = lignes `garde` de self + `nouvelles`, en colonnes.

        `garde` doit retirer des notes ENTIERES (c'est le cas de `lignes_hors`) : l'ordre
        d'apparition des notes gardees est alors celui de leurs identifiants.
        Aucun fragment garde n'est decode : apercus et titres sont recopies par plages
        d'octets depuis le mapping.
        """
        anciens_ids = self._chemin_id[garde]
        notes_gardees = np.unique(anciens_ids)
        remap_notes = np.full(len(self.chemins), -1, dtype=np.int32)
        remap_notes[notes_gardees] = np.arange(len(notes_gardees), dtype=np.int32)
        nouveaux_chemins: dict[str, int] = {}
        nouveaux_titres: dict[str, int] = {}
        for meta in nouvelles:
            nouveaux_chemins.setdefault(meta.chemin, len(notes_gardees) + len(nouveaux_chemins))
        titres_utilises = np.unique(self._titre_id[garde])
        remap_titres = np.full(len(self._titres_off) - 1, -1, dtype=np.int32)
        remap_titres[titres_utilises] = np.arange(len(titres_utilises), dtype=np.int32)
        for meta in nouvelles:
            nouveaux_titres.setdefault(meta.titre, len(titres_utilises) + len(nouveaux_titres))

        chemin_id = np.concatenate(
            (
                remap_notes[anciens_ids],
                np.array([nouveaux_chemins[m.chemin] for m in nouvelles], dtype=np.int32),
            )
        ).astype(np.int32, copy=False)
        titre_id = np.concatenate(
            (
                remap_titres[self._titre_id[garde]],
                np.array([nouveaux_titres[m.titre] for m in nouvelles], dtype=np.int32),
            )
        ).astype(np.int32, copy=False)
        rang = np.concatenate(
            (self._rang[garde], np.array([m.rang for m in nouvelles], dtype=np.int32))
        ).astype(np.int32, copy=False)

        def table(
            decalages: NDArray[np.int64],
            octets: NDArray[np.uint8],
            indices: NDArray[np.integer[Any]],
            ajouts: Iterable[str],
        ) -> tuple[NDArray[np.int64], list[NDArray[np.uint8]]]:
            off, morceaux = rassembler_textes(decalages, octets, indices)
            off_n, octets_n = table_textes(ajouts)
            return np.concatenate((off, off[-1] + off_n[1:])), [*morceaux, octets_n]

        chemins_off, chemins_m = table(
            self._chemins_off, self._chemins_octets, notes_gardees, nouveaux_chemins
        )
        titres_off, titres_m = table(self._titres_off, self._titres, titres_utilises,
                                     nouveaux_titres)
        apercus_off, apercus_m = table(
            self._apercus_off, self._apercus, garde, (m.apercu for m in nouvelles)
        )
        notes = _index_notes(chemin_id, len(notes_gardees) + len(nouveaux_chemins))

        ecrivain = Ecrivain(cible)
        try:
            ecrivain.ajouter("chemin_id", chemin_id)
            ecrivain.ajouter("titre_id", titre_id)
            ecrivain.ajouter("rang", rang)
            ecrivain.ajouter("chemins_off", chemins_off)
            ecrivain.ajouter_morceaux("chemins", np.uint8, chemins_m)
            ecrivain.ajouter("titres_off", titres_off)
            ecrivain.ajouter_morceaux("titres", np.uint8, titres_m)
            ecrivain.ajouter("apercus_off", apercus_off)
            ecrivain.ajouter_morceaux("apercus", np.uint8, apercus_m)
            ecrivain.ajouter("note_lignes", notes["note_lignes"])
            ecrivain.ajouter("note_off", notes["note_off"])
            ecrivain.terminer({"generation": generation, "fragments": int(len(chemin_id))})
        except BaseException:
            ecrivain.abandonner()
            raise


def ecrire_fragments(cible: Path, metas: Iterable[MetaFragment], generation: int) -> None:
    """Ecrit `fragments.<gen>.bin`. N'itere qu'une fois : `metas` peut etre un flux."""
    colonnes = _colonnes(metas)
    ecrivain = Ecrivain(cible)
    try:
        for nom, tableau in colonnes.items():
            ecrivain.ajouter(nom, tableau)
        ecrivain.terminer({"generation": generation, "fragments": len(colonnes["chemin_id"])})
    except BaseException:
        ecrivain.abandonner()
        raise


def chemins_de(chemin: Path, generation: int) -> list[str]:
    """Notes d'un `fragments.<gen>.bin`, sans decoder aucun fragment."""
    entete, sections = lire_sections(chemin)
    if int(entete.get("generation", -1)) != generation:
        raise ValueError(f"{chemin.name} : generation inattendue")
    return lire_table(sections["chemins_off"], sections["chemins"])


__all__ = [
    "Ecrivain",
    "MetaFragment",
    "MetasCompactes",
    "chemins_de",
    "ecrire_fragments",
    "lire_sections",
    "lire_table",
    "nom_fragments",
    "plages",
    "rassembler_textes",
    "table_textes",
]
