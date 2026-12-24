"""Index vectoriel et lexical du vault, et sa recherche hybride.

Format sur disque, dans `VAULT_MCP_INDEX` (defaut `/opt/vault-mcp/index`) :

  meta.json              manifeste + metadonnees alignees sur les lignes de la matrice.
                         { generation, vecteurs, backlinks, fragments: [...] }
  vectors.<gen>.npy      matrice float32 (n_fragments, 384), lignes normalisees L2
  backlinks.<gen>.json   { note_cible: [notes_sources] }, extrait des [[wikilinks]]
  .writers.lock          verrou EXCLUSIF de tout writer, sur read -> modify -> publish
  .publish.lock          verrou de la bascule : EXCLUSIF writer, PARTAGE lecteur

Plusieurs fichiers plutot qu'un seul JSON : l'ancien moteur relisait et reparsait un
JSON de 37,9 Mo a chaque requete. Avec le fragmentage, le nombre de vecteurs est
multiplie par ~5 ; `np.load(mmap_mode="r")` evite de tout charger en memoire.

COHERENCE DE LA GENERATION (mission 2026-09-10)
-----------------------------------------------
Avant : trois fichiers a noms fixes, publies par trois `replace()` successifs, et
`vectors.npy` -- ECRIT EN PREMIER -- servait de marqueur de generation aux lecteurs.
Deux defauts distincts en decoulaient :
  - un lecteur pouvait charger des vecteurs N+1 avec des metadonnees N, et
    `recherche_vectorielle` indexait alors `scores[lignes]` avec des lignes d'une
    autre generation : resultats faux ou `IndexError` ;
  - un crash entre le premier et le troisieme `replace()` laissait un triplet
    mi-N mi-N+1 que rien ne detectait quand le nombre de lignes coincidait.

`replace()` est atomique fichier par fichier, jamais pour un groupe. La coherence
vient donc de trois controles, chacun couvrant un cas que les autres ne couvrent pas :
  1. UN SEUL point de commit : les vecteurs et les backlinks portent leur generation
     dans leur nom, et `meta.json` -- qui les designe -- bascule en dernier et seul.
     Un crash avant sa bascule laisse la generation precedente complete ; un crash
     apres ne laisse que des orphelins, purges a la publication suivante ;
  2. `.publish.lock` : le writer tient l'exclusif le temps de la bascule et de la
     purge, le lecteur tient le partage pendant tout son chargement. Sans lui, la
     purge pourrait retirer un fichier qu'un lecteur froid s'apprete a ouvrir ;
  3. `Instantane` : une recherche epingle une generation pour toute sa duree, au
     lieu de re-tester le disque a chaque propriete touchee.

Le format herite (meta.json = simple liste, `vectors.npy` et `backlinks.json` a noms
fixes) reste lisible : la bascule se fait a la premiere publication du nouveau code.

LECTEURS SANS JSON (refonte perf 2026-10-30)
--------------------------------------------
Chaque generation publie aussi, AVANT le commit :
  fragments.<gen>.bin    metas en colonnes mappees (`meta_compacte`)
  bm25.<gen>.bin         CSR BM25 prete a mapper (`bm25_disque`), si la generation
                         precedente en avait une (sinon amorcage : full ou
                         `scripts/bm25_construire.py`)
puis, APRES le commit et sous le meme verrou exclusif :
  manifest.json          { generation, vecteurs, backlinks, fragments_bin, bm25_bin }

`meta.json` reste le point de commit, complet et au meme format (ecrit en flux) :
l'ancien code le relit tel quel. Les lecteurs neufs ne lisent que son ENTETE
(generation + noms, premiers octets) ; le manifeste n'est cru que s'il porte cette
generation -- un writer de l'ancien code (rollback) publie meta.json sans manifeste
ni .bin, et le lecteur retombe alors sur le JSON complet.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import errno
import fcntl
import gc
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from vault_mcp import bm25_disque
from vault_mcp.autorite import amplitude_autorite, facteur_autorite, historique
from vault_mcp.bm25_disque import Bm25Disque, nom_bm25, texte_bm25
from vault_mcp.chunk import fragmenter
from vault_mcp.embed import DIMENSIONS, vectoriser, vectoriser_un
from vault_mcp.lexical import IndexBM25, postings
from vault_mcp.meta_compacte import (
    MetaFragment,
    MetasCompactes,
    ecrire_fragments,
    nom_fragments,
    plages,
)
from vault_mcp.selection import indexable, notes, repertoire_vault

INDEX_DEFAUT = Path("/opt/vault-mcp/index")
FICHIER_VECTEURS = "vectors.npy"
FICHIER_META = "meta.json"
FICHIER_MANIFESTE = "manifest.json"
FICHIER_BACKLINKS = "backlinks.json"
FICHIER_VERROU_WRITERS = ".writers.lock"
FICHIER_VERROU_PUBLICATION = ".publish.lock"
# Lignes de vecteurs recopiees par bloc a la publication incrementale (~24 Mo).
_BLOC_VECTEURS = 16384
# Fragments serialises par bloc dans meta.json.
_BLOC_JSON = 8192
# Intervalle minimal entre deux recherches d'un bm25.<gen>.bin amorce apres coup.
_BM25_SONDE_S = 30.0


def _nom_vecteurs(generation: int) -> str:
    return f"vectors.{generation}.npy"


def _nom_backlinks(generation: int) -> str:
    return f"backlinks.{generation}.json"


# Aligne sur `scripts/reindex.py` : la longueur d apercu d un fragment.
APERCU_CARACTERES = 240

# `[[Note]]`, `[[Note|alias]]`, `[[Note#ancre]]`
_WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
_MOT = re.compile(r"\w{2,}", re.UNICODE)

# Nombre de rechargements consecutifs toleres avant de declarer l'index incoherent.
_ESSAIS_CHARGEMENT = 4

# Sentinelle rendue par un lecteur de contenu : « je ne sais pas lire cette note,
# laisse-la telle quelle dans l'index ». Distinct de `None`, qui veut dire
# « retire-la » -- confondre les deux effacerait une note valide sur une erreur
# d'entree/sortie transitoire.
IGNORER: object = object()


class VerrouOccupe(RuntimeError):
    """Un autre writer detient le verrou. L'appelant doit differer, pas forcer."""


def repertoire_index() -> Path:
    return Path(os.environ.get("VAULT_MCP_INDEX", str(INDEX_DEFAUT)))


@dataclass(frozen=True)
class Resultat:
    chemin: str
    titre: str
    apercu: str
    score: float
    origine: str


def extraire_wikilinks(contenu: str) -> list[str]:
    return [m.group(1).strip() for m in _WIKILINK.finditer(contenu)]


# --------------------------------------------------------------------- verrous


def _ouvrir_verrou(repertoire: Path, nom: str) -> int:
    """Ouvre (et cree) le fichier de verrou. Jamais supprime, jamais tronque :
    remplacer l'inode ferait travailler deux processus sur deux verrous distincts."""
    repertoire.mkdir(parents=True, exist_ok=True)
    return os.open(repertoire / nom, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o660)


def _prendre(descripteur: int, operation: int, attente_s: float | None) -> bool:
    """`flock` non bloquant, eventuellement re-essaye jusqu'a `attente_s`.

    Pas de `flock` bloquant : un writer bloque 2 h sur le full quotidien
    immobiliserait la boucle asyncio du MCP. On sonde, on rend la main.
    """
    limite = None if attente_s is None else time.monotonic() + attente_s
    while True:
        try:
            fcntl.flock(descripteur, operation | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise
            if limite is None or time.monotonic() >= limite:
                return False
            time.sleep(0.5)


@contextlib.contextmanager
def verrou_writers(repertoire: Path | None = None, attente_s: float | None = None) -> Iterator[None]:
    """Verrou EXCLUSIF de tout writer de l'index, sur read -> modify -> publish.

    Il rend impossible le scenario de perte silencieuse :
      le full lit la generation N, l'incremental publie N+1, le full publie N.

    `attente_s=None` : echec immediat (`VerrouOccupe`). C'est le mode des writers
    interactifs et du worker -- ils n'attendent pas derriere un full de 2 h, ils
    laissent leurs chemins dans la file durable et repassent plus tard.
    """
    repertoire = repertoire or repertoire_index()
    descripteur = _ouvrir_verrou(repertoire, FICHIER_VERROU_WRITERS)
    try:
        if not _prendre(descripteur, fcntl.LOCK_EX, attente_s):
            raise VerrouOccupe("un autre writer de l'index est en cours")
        try:
            yield
        finally:
            fcntl.flock(descripteur, fcntl.LOCK_UN)
    finally:
        os.close(descripteur)


@contextlib.contextmanager
def _verrou_publication(repertoire: Path, operation: int) -> Iterator[None]:
    descripteur = _ouvrir_verrou(repertoire, FICHIER_VERROU_PUBLICATION)
    try:
        # Attente bornee genereusement : cote writer on attend au pire la duree du
        # chargement d'un lecteur (~1 s), cote lecteur au pire trois `replace()`.
        if not _prendre(descripteur, operation, 60.0):
            raise RuntimeError("verrou de publication de l'index non obtenu")
        try:
            yield
        finally:
            fcntl.flock(descripteur, fcntl.LOCK_UN)
    finally:
        os.close(descripteur)


# ---------------------------------------------------------------- publication


def _fsync_repertoire(repertoire: Path) -> None:
    descripteur = os.open(repertoire, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(descripteur)
    finally:
        os.close(descripteur)


# L'index contient le vault en clair. Les droits sont poses EXPLICITEMENT et non
# laisses au umask du writer : le service, le full et le worker ont trois unites
# systemd distinctes, donc trois umask possibles, et un fichier publie en 0664 par
# l'un rendrait tout le vault lisible par n'importe quel compte de la machine.
MODE_INDEX = 0o600


def _ecrire_npy(cible: Path, vecteurs: NDArray[np.float32]) -> None:
    with cible.open("wb") as flux:
        np.save(flux, vecteurs)
        flux.flush()
        os.fsync(flux.fileno())
    os.chmod(cible, MODE_INDEX)


def _ecrire_npy_flux(cible: Path, lignes: int, blocs: Iterable[NDArray[np.float32]]) -> None:
    """`.npy` float32 (lignes, DIMENSIONS) ecrit bloc par bloc : jamais la matrice en tas.

    Meme format que `np.save` (entete 1.0) : l'ancien code le relit a l'identique.
    """
    ecrites = 0
    with cible.open("wb") as flux:
        np.lib.format.write_array_header_1_0(
            flux, {"descr": "<f4", "fortran_order": False, "shape": (lignes, DIMENSIONS)}
        )
        for bloc in blocs:
            tableau = np.ascontiguousarray(bloc, dtype="<f4")
            if not tableau.size:
                continue
            if tableau.ndim != 2 or tableau.shape[1] != DIMENSIONS:
                raise ValueError(f"bloc de vecteurs de forme {tableau.shape}")
            flux.write(memoryview(tableau).cast("B"))
            ecrites += tableau.shape[0]
        if ecrites != lignes:
            raise ValueError(f"{ecrites} lignes de vecteurs ecrites pour {lignes} annoncees")
        flux.flush()
        os.fsync(flux.fileno())
    os.chmod(cible, MODE_INDEX)


def _blocs_gardes(
    vecteurs: NDArray[np.float32], garde: NDArray[np.int64]
) -> Iterator[NDArray[np.float32]]:
    """Lignes `garde` (croissantes) d'une matrice mappee, en vues contigues bornees."""
    for a, b in plages(garde):
        for debut in range(a, b, _BLOC_VECTEURS):
            yield vecteurs[debut : min(debut + _BLOC_VECTEURS, b)]


def _ecrire_json(cible: Path, donnees: object) -> None:
    with cible.open("w", encoding="utf-8") as flux:
        flux.write(json.dumps(donnees, ensure_ascii=False))
        flux.flush()
        os.fsync(flux.fileno())
    os.chmod(cible, MODE_INDEX)


def _ecrire_meta_flux(
    cible: Path, entete: Mapping[str, object], metas: MetasCompactes
) -> None:
    """`meta.json` au format historique, serialise par blocs de fragments.

    Remplace `json.dumps` d'une liste de 669k dictionnaires (pic de plusieurs Go) :
    seul un bloc de `_BLOC_JSON` fragments existe en objets Python a un instant donne.
    Les cles gardent l'ordre de `asdict(MetaFragment)` et l'entete precede les
    fragments : `_lire_entete` lit ainsi la generation dans les premiers octets.
    """
    tete = json.dumps(dict(entete), ensure_ascii=False)
    with cible.open("w", encoding="utf-8") as flux:
        flux.write(tete[:-1] + ', "fragments": [')
        premier = True
        for bloc in metas.blocs(_BLOC_JSON):
            if not bloc:
                continue
            texte = json.dumps(
                [{"chemin": c, "rang": r, "titre": t, "apercu": a} for c, r, t, a in bloc],
                ensure_ascii=False,
            )
            if not premier:
                flux.write(", ")
            flux.write(texte[1:-1])
            premier = False
        flux.write("]}")
        flux.flush()
        os.fsync(flux.fileno())
    os.chmod(cible, MODE_INDEX)


def _lire_entete(repertoire: Path) -> dict[str, Any] | None:
    """Entete de `meta.json` (generation, vecteurs, backlinks) sans parser les fragments.

    `None` : index absent, format herite (simple liste) ou entete inattendu -- le
    lecteur retombe alors sur le JSON complet.
    """
    try:
        with (repertoire / FICHIER_META).open("rb") as flux:
            debut = flux.read(4096).decode("utf-8", "ignore").lstrip()
    except OSError:
        return None
    if not debut.startswith("{"):
        return None
    position = debut.find('"fragments"')
    if position < 0:
        return None
    try:
        document = json.loads(debut[:position].rstrip().rstrip(",") + "}")
    except ValueError:
        return None
    if not isinstance(document, dict) or not isinstance(document.get("generation"), int):
        return None
    return document


def lire_manifeste(repertoire: Path) -> dict[str, Any] | None:
    try:
        document = json.loads((repertoire / FICHIER_MANIFESTE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def designation(repertoire: Path) -> dict[str, Any] | None:
    """Fichiers de la generation publiee, sans parser les fragments de `meta.json`.

    L'autorite est l'entete de `meta.json` (le point de commit). Le manifeste n'est
    cru que s'il porte la MEME generation : un writer de l'ancien code ne le met pas
    a jour, et un manifeste perime designerait des fichiers deja purges. A defaut,
    les noms des projections se deduisent de la generation.
    """
    entete = _lire_entete(repertoire)
    if entete is None:
        return None
    generation = int(entete["generation"])
    sortie: dict[str, Any] = {
        "generation": generation,
        "vecteurs": entete.get("vecteurs", FICHIER_VECTEURS),
        "backlinks": entete.get("backlinks", FICHIER_BACKLINKS),
        "fragments_bin": nom_fragments(generation),
        "bm25_bin": nom_bm25(generation),
    }
    manifeste = lire_manifeste(repertoire)
    if manifeste is not None and manifeste.get("generation") == generation:
        for cle in ("fragments_bin", "bm25_bin"):
            if isinstance(manifeste.get(cle), str):
                sortie[cle] = manifeste[cle]
    return sortie


def chemins_publies(repertoire: Path) -> list[str] | None:
    """Notes de l'index publie, lues dans la table des chemins du `.bin` (pas de JSON).

    `None` si la generation publiee n'a pas de projection (writer herite) : a
    l'appelant de retomber sur `meta.json`.
    """
    from vault_mcp.meta_compacte import chemins_de

    cible = designation(repertoire)
    for _ in range(3):
        if cible is None:
            return None
        try:
            return chemins_de(repertoire / cible["fragments_bin"], int(cible["generation"]))
        except FileNotFoundError:
            # Soit la generation n'a pas de projection (writer herite), soit une
            # publication l'a purgee entre l'entete et l'ouverture : on relit.
            suivante = designation(repertoire)
            if suivante == cible:
                return None
            cible = suivante
        except (OSError, ValueError):
            return None
    return None


def _generation_courante(repertoire: Path) -> int:
    """Generation publiee, ou 0 si l'index est absent ou au format herite."""
    entete = _lire_entete(repertoire)
    return int(entete["generation"]) if entete is not None else 0


def _purger_generations(repertoire: Path, generation: int) -> None:
    """Supprime les fichiers des generations qui ne sont plus referencees.

    Appelee VERROU DE PUBLICATION EXCLUSIF TENU : aucun lecteur ne peut etre en
    train de resoudre un nom de fichier a cet instant. Un lecteur qui a deja
    ouvert l'ancien `vectors.<gen>.npy` garde son mapping valide -- l'inode
    survit a la disparition de son nom.
    """
    garder = {
        _nom_vecteurs(generation),
        _nom_backlinks(generation),
        nom_fragments(generation),
        nom_bm25(generation),
    }
    for motif in (
        "vectors.*.npy", "backlinks.*.json", "fragments.*.bin", "bm25.*.bin",
        FICHIER_VECTEURS, FICHIER_BACKLINKS,
    ):
        for fichier in repertoire.glob(motif):
            if fichier.name in garder or ".tmp." in fichier.name:
                continue
            with contextlib.suppress(OSError):
                fichier.unlink()


def _ecrire_manifeste(repertoire: Path, contenu: Mapping[str, object], jeton: str) -> None:
    tmp = repertoire / f"manifest.tmp.{jeton}.json"
    try:
        _ecrire_json(tmp, dict(contenu))
        tmp.replace(repertoire / FICHIER_MANIFESTE)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _publier(
    repertoire: Path,
    lignes: int,
    ecrire_vecteurs: Callable[[Path], None],
    ecrire_metas: Callable[[Path, int], None],
    backlinks: Mapping[str, list[str]],
    ecrire_bm25: Callable[[Path, int], None] | None,
) -> int:
    """Ecrit une generation complete puis la commite par `meta.json`. Rend la generation.

    Ordre : vecteurs, backlinks, fragments.bin, bm25.bin (noms definitifs, portant la
    generation, references par personne) -> fsync du repertoire -> meta.json
    temporaire -> [verrou exclusif] COMMIT (replace de meta.json) -> manifeste ->
    purge. Un crash avant le commit laisse la generation precedente intacte ; apres,
    seulement des orphelins ou un manifeste perime, que `designation` ignore.
    """
    repertoire.mkdir(parents=True, exist_ok=True)
    # Identifiant strictement croissant : `time.time_ns()` seul reculerait si
    # l'horloge recule, et deux publications d'une meme nanoseconde sont
    # theoriquement possibles.
    generation = max(time.time_ns(), _generation_courante(repertoire) + 1)
    jeton = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    fichier_vecteurs = repertoire / _nom_vecteurs(generation)
    fichier_backlinks = repertoire / _nom_backlinks(generation)
    fichier_fragments = repertoire / nom_fragments(generation)
    fichier_bm25 = repertoire / nom_bm25(generation)
    tmp_meta = repertoire / f"meta.tmp.{jeton}.json"
    commis = False
    try:
        ecrire_vecteurs(fichier_vecteurs)
        _ecrire_json(fichier_backlinks, backlinks)
        ecrire_metas(fichier_fragments, generation)
        metas = MetasCompactes.ouvrir(fichier_fragments, generation)
        if len(metas) != lignes:
            raise ValueError(
                f"index incoherent : {lignes} vecteurs pour {len(metas)} metadonnees"
            )
        bm25_ok = False
        if ecrire_bm25 is not None:
            # Optimisation, jamais un prerequis : un echec laisse les serveurs sur
            # le build BM25 historique, la generation est publiee quand meme.
            try:
                ecrire_bm25(fichier_bm25, generation)
                bm25_ok = True
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("bm25 disque non ecrit", exc_info=True)
                with contextlib.suppress(OSError):
                    fichier_bm25.unlink()
        # Les DONNEES des fichiers sont durables (fsync a l'ecriture), pas encore
        # leurs entrees de repertoire. Sans ce fsync, une coupure juste apres la
        # bascule pourrait laisser un meta.json durable qui designe des fichiers
        # introuvables au redemarrage.
        _fsync_repertoire(repertoire)
        entete = {
            "generation": generation,
            "vecteurs": fichier_vecteurs.name,
            "backlinks": fichier_backlinks.name,
        }
        _ecrire_meta_flux(tmp_meta, entete, metas)
        del metas
        with _verrou_publication(repertoire, fcntl.LOCK_EX):
            tmp_meta.replace(repertoire / FICHIER_META)  # COMMIT
            commis = True
            _fsync_repertoire(repertoire)
            try:
                _ecrire_manifeste(
                    repertoire,
                    {
                        **entete,
                        "fragments_bin": fichier_fragments.name,
                        "bm25_bin": fichier_bm25.name if bm25_ok else None,
                        "fragments": lignes,
                    },
                    jeton,
                )
            except OSError:
                # Le commit est fait : un manifeste perime est ignore par les lecteurs.
                logging.getLogger(__name__).warning("manifeste non ecrit", exc_info=True)
            _purger_generations(repertoire, generation)
            _fsync_repertoire(repertoire)
    except BaseException:
        if not commis:
            # Rien n'a ete commite : les fichiers de cette generation ne sont
            # references par personne, on ne laisse pas de dechets derriere soi.
            for orphelin in (fichier_vecteurs, fichier_backlinks, fichier_fragments, fichier_bm25):
                with contextlib.suppress(OSError):
                    orphelin.unlink()
        raise
    finally:
        with contextlib.suppress(OSError):
            tmp_meta.unlink()
    return generation


def sauvegarder(
    repertoire: Path,
    vecteurs: NDArray[np.float32],
    metas: Sequence[MetaFragment],
    backlinks: dict[str, list[str]],
    textes: Sequence[str] | None = None,
) -> None:
    """Publie une generation complete de l'index, en UN SEUL point de bascule.

    POURQUOI PAS TROIS `replace()`
    ------------------------------
    `replace()` est atomique fichier par fichier, jamais pour les trois ensemble.
    Un crash entre le premier et le troisieme laissait un triplet mi-N mi-N+1 que
    rien ne detectait quand le nombre de lignes coincidait -- index silencieusement
    faux, jusqu'au full suivant.

    Les vecteurs, backlinks et projections portent donc le numero de generation dans
    leur NOM, et `meta.json` -- qui les designe -- est le seul point de commit.

    Chaque writer ecrit dans des temporaires qui lui sont propres (pid + uuid) :
    un nom fixe partage laisserait deux writers ecrire dans le meme inode, dont
    l'un vient d'etre publie par l'autre.

    `textes` (texte complet de chaque fragment, aligne sur `metas`) : si fourni, le
    BM25 de la generation est construit et publie avec elle (full reindex).
    """
    if vecteurs.shape[0] != len(metas):
        raise ValueError(
            f"index incoherent : {vecteurs.shape[0]} vecteurs pour {len(metas)} metadonnees"
        )
    if textes is not None and len(textes) != len(metas):
        raise ValueError("textes BM25 non alignes sur les metadonnees")
    ecrire_bm25: Callable[[Path, int], None] | None = None
    if textes is not None:
        textes_bm25 = textes

        def ecrire_bm25(cible: Path, generation: int) -> None:
            bm25_disque.ecrire_complet(
                cible,
                generation,
                (
                    texte_bm25(m.chemin, m.titre, t)
                    for m, t in zip(metas, textes_bm25, strict=True)
                ),
            )

    _publier(
        repertoire,
        int(vecteurs.shape[0]),
        lambda cible: _ecrire_npy(cible, vecteurs),
        lambda cible, generation: ecrire_fragments(cible, metas, generation),
        backlinks,
        ecrire_bm25,
    )


# ----------------------------------------------------------------- instantane


@dataclass(frozen=True)
class Instantane:
    """Triplet coherent, epingle pour toute la duree d'une operation de lecture."""

    signature: int
    generation: int
    vecteurs: NDArray[np.float32]
    metas: MetasCompactes
    backlinks: dict[str, list[str]]
    bm25: Bm25Disque | None = None
    _par_note: dict[str, NDArray[np.int32]] = field(default_factory=dict, repr=False)
    _noms: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _cache: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def fragments_par_note(self) -> dict[str, NDArray[np.int32]]:
        if not self._par_note and len(self.metas):
            self._par_note.update(self.metas.par_note())
        return self._par_note

    @property
    def noms_vers_chemins(self) -> dict[str, list[str]]:
        if not self._noms:
            for chemin in self.metas.chemins:
                nom = chemin.rsplit("/", 1)[-1].removesuffix(".md")
                self._noms.setdefault(nom, []).append(chemin)
        return self._noms

    def indexables(self) -> NDArray[np.bool_]:
        """Masque par note (ordre de `metas.chemins`) de `selection.indexable`.

        Un index publie avant une nouvelle exclusion garde ces chemins jusqu'au full :
        le filtre doit vivre a la LECTURE. Calcule une fois par generation.
        """
        masque = self._cache.get("indexables")
        if masque is None:
            masque = np.fromiter(
                (indexable(c) for c in self.metas.chemins), dtype=bool,
                count=self.metas.nb_notes,
            )
            self._cache["indexables"] = masque
        return masque

    def agreger(
        self, scores: NDArray[np.float32], moyenne: bool = True
    ) -> tuple[NDArray[np.float32], NDArray[np.float64] | None, NDArray[np.int64]]:
        """Par note : (max, moyenne, ligne du PREMIER fragment maximal), en numpy.

        Remplace la boucle Python sur 25k notes de `fragments_par_note`. Les lignes
        d'une note sont croissantes (`note_lignes` = tri stable) : la ligne rendue est
        celle que donnait `lignes[np.argmax(scores[lignes])]`.
        """
        metas = self.metas
        lignes = metas.note_lignes
        debuts = metas.note_off[:-1]
        comptes = np.diff(metas.note_off)
        s = scores[lignes]
        if not len(debuts):
            vide = np.empty(0, dtype=np.float32)
            return vide, (np.empty(0) if moyenne else None), np.empty(0, dtype=np.int64)
        if np.isnan(s).any():
            s = np.nan_to_num(s, nan=-np.inf)
        maxima = np.maximum.reduceat(s, debuts)
        moyennes = (
            np.add.reduceat(s.astype(np.float64), debuts) / comptes if moyenne else None
        )
        positions = np.flatnonzero(s == np.repeat(maxima, comptes))
        premiers = positions[np.searchsorted(positions, debuts)]
        return maxima, moyennes, lignes[premiers].astype(np.int64)


# Reconstruction BM25 au plus une fois par intervalle : le worker incremental publie
# souvent, et chaque construction coute ~80 s de CPU sur l'index reel.
BM25_INTERVALLE_S = float(os.environ.get("VAULT_MCP_BM25_INTERVALLE_S", "900"))
BM25_SYNCHRONE_MAX = 5000

# Cache disque du BM25 (cache incremental, 2026-10-30) : sur 668 909 fragments le
# build complet relit et re-tokenise tout le miroir (~10-15 min sous charge), donc il
# entrait en collision avec la publication suivante et etait jete en boucle. Le cache
# conserve les postings par fragment et l'etat (mtime, taille) de chaque note : un
# rebuild ne re-tokenise que les notes modifiees, et un redemarrage recharge le cache
# au lieu de tout recalculer.
FICHIER_BM25_CACHE = "bm25.cache.npz"
BM25_CACHE_VERSION = 2
BM25_CACHE_ACTIF = os.environ.get("VAULT_MCP_BM25_CACHE", "1").strip().lower() not in (
    "0", "false", "non", "off",
)
# Vocabulaire append-only : les mots disparus gardent leur ligne. Au-dela de 25 % de
# lignes mortes (ou 20 000), le cache est ignore et le vocabulaire reparti a zero,
# sinon il grossit sans fin au fil des notes reecrites.
BM25_VOCAB_MORT_MAX = 0.25


POOL_MIN = int(os.environ.get("VAULT_MCP_POOL_MIN", "150"))

# Suffixe hash des exports ConvIA (`_8fbb0de7.md`) : meme conversation re-exportee,
# ou meme question rejouee, sous des noms qui ne different que par lui.
_SUFFIXE_HASH = re.compile(r"[_-][0-9a-f]{8}\.md$")


def cle_quasi_doublon(chemin: str) -> str:
    return _SUFFIXE_HASH.sub("", chemin.rsplit("/", 1)[-1]).lower()


def sans_quasi_doublons(classes: Sequence[tuple[str, float]], limit: int) -> list[tuple[str, float]]:
    """Garde le premier de chaque famille de transcripts `raw/` quasi identiques.

    Audit 2026-09-25 : 4 copies de la meme conversation occupaient 4 places du top.
    Seul `raw/` est concerne ; une note hors raw/ n'est jamais ecartee mais marque
    sa cle (un transcript homonyme d'une fiche passe donc apres elle).
    """
    sortie: list[tuple[str, float]] = []
    vues: set[str] = set()
    for chemin, score in classes:
        cle = cle_quasi_doublon(chemin)
        if chemin.startswith("raw/") and cle in vues:
            continue
        vues.add(cle)
        sortie.append((chemin, score))
        if len(sortie) >= limit:
            break
    return sortie


def poids_autorite() -> float:
    """Poids du prior d'autorite dans la fusion (0 = desactive). Voir `autorite.py`."""
    return float(os.environ.get("VAULT_MCP_POIDS_AUTORITE", "2.0"))


@dataclass(frozen=True)
class _Bm25:
    generation: int
    construit_a: float
    # (chemin, rang) par ligne BM25 : ne retient pas les MetaFragment (apercu,
    # titre) de la generation du build, qui survit jusqu'a 15 min a la suivante.
    lieux: list[tuple[str, int]]
    index: IndexBM25


@dataclass(frozen=True)
class _CacheBm25:
    """Postings par fragment persistes, reutilisables d'une generation a l'autre.

    Les chemins sont stockes une fois (NUL-joins), pas 668 909 tuples Python : le
    cache fait ~450 Mo et se charge en quelques secondes au lieu de 30 s de pickle.
    """

    signature: int
    vocab: list[str]
    chemins: list[str]
    note_ids: NDArray[np.int32]
    rangs: NDArray[np.int32]
    offsets: NDArray[np.int64]
    ids: NDArray[np.int32]
    tf: NDArray[np.int32]
    longueurs: NDArray[np.float32]
    notes_meta: dict[str, tuple[int, int]]
    n: int

    def lieux(self) -> list[tuple[str, int]]:
        return [(self.chemins[int(i)], int(r)) for i, r in zip(self.note_ids, self.rangs)]

    def index(self) -> IndexBM25:
        docs = np.repeat(
            np.arange(self.n, dtype=np.int32), np.diff(self.offsets).astype(np.int64)
        )
        return IndexBM25.assembler(
            {mot: i for i, mot in enumerate(self.vocab)},
            [self.ids], [self.tf], [docs], self.longueurs, self.n,
        )


def _encoder(valeurs: Sequence[str]) -> NDArray[np.uint8]:
    """Liste de chaines -> un seul blob (les chemins ne contiennent jamais NUL)."""
    return np.frombuffer("\x00".join(valeurs).encode("utf-8"), dtype=np.uint8)


def _decoder(blob: NDArray[np.uint8]) -> list[str]:
    texte = blob.tobytes().decode("utf-8")
    return texte.split("\x00") if texte else []


def _charger_libc() -> ctypes.CDLL | None:
    try:
        nom = ctypes.util.find_library("c")
        libc = ctypes.CDLL(nom) if nom else None
    except OSError:
        return None
    return libc if libc is not None and hasattr(libc, "malloc_trim") else None


_LIBC = _charger_libc()


def liberer_memoire() -> None:
    """Rend a l'OS la memoire liberee apres un rechargement ou un build BM25.

    Sans cela, glibc garde les pages des centaines de milliers de petits objets
    d'une ancienne generation dans ses arenas : le RSS monte d'un palier a chaque
    publication et ne redescend jamais (figement sous MemoryHigh, 27-28/09/2026).
    """
    gc.collect()
    if _LIBC is not None:
        _LIBC.malloc_trim(0)


def textes_complets(metas: Sequence[MetaFragment], racine: Path) -> list[str]:
    """Texte complet de chaque fragment, re-fragmente depuis le miroir.

    `fragmenter` est deterministe : (chemin, rang) designe le meme fragment tant que
    la note n'a pas change. Note absente, illisible ou modifiee depuis l'indexation
    (debut de texte different de l'apercu) : on garde titre + apercu, soit exactement
    ce que voyait l'ancien lexical.
    """
    voulues = {m.chemin for m in metas}
    par_note: dict[str, dict[int, str]] = {}
    for fichier in notes(racine) if racine.is_dir() else []:
        relatif = fichier.relative_to(racine).as_posix()
        if relatif not in voulues:
            continue
        try:
            contenu = fichier.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        par_note[relatif] = {f.rang: f.texte for f in fragmenter(relatif, contenu)}
    sortie: list[str] = []
    for meta in metas:
        texte = par_note.get(meta.chemin, {}).get(meta.rang)
        debut = meta.apercu[:200]
        if texte is None or not texte[:200].replace("\n", " ").startswith(debut):
            texte = f"{meta.titre} {meta.apercu}"
        sortie.append(texte)
    return sortie


class Index:
    """Index charge en lecture seule. `vecteurs` est mappe en memoire, pas copie."""

    def __init__(self, repertoire: Path | None = None) -> None:
        self._repertoire = repertoire or repertoire_index()
        self._instantane: Instantane | None = None
        self._bm25: _Bm25 | None = None
        self._bm25_verrou = threading.Lock()
        # Single-flight : apres une publication, un seul thread relit meta.json
        # (161 Mo) ; les autres attendent et reprennent son instantane.
        self._charge_verrou = threading.Lock()

    @property
    def repertoire(self) -> Path:
        return self._repertoire

    @property
    def disponible(self) -> bool:
        return (self._repertoire / FICHIER_META).exists()

    def _signature_disque(self) -> int | None:
        """mtime_ns de `meta.json`, le SEUL point de bascule de `sauvegarder()`.

        `_ns` : sur un full de 2 h suivi d'un batch incremental, deux publications
        peuvent tomber dans la meme seconde. La resolution seconde ferait servir
        l'ancienne generation jusqu'a la suivante.
        """
        try:
            return (self._repertoire / FICHIER_META).stat().st_mtime_ns
        except OSError:
            return None

    def _charger(self) -> Instantane:
        """Charge une generation coherente, verrou de publication PARTAGE tenu.

        Voie normale (refonte 2026-10-30) : l'entete de `meta.json` designe la
        generation, dont `fragments.<gen>.bin` est MAPPE -- aucun objet par
        fragment, aucun parse du JSON de 279 Mo. Repli sur le JSON complet si la
        projection manque (index publie par l'ancien code, format herite) : la
        lecture reste correcte, seulement plus couteuse.

        La verification de forme reste utile face a un index herite laisse
        incoherent par l'ancien ordre de publication : mieux vaut echouer
        bruyamment que servir des resultats silencieusement faux.
        """
        dernier = ""
        for _ in range(_ESSAIS_CHARGEMENT):
            with _verrou_publication(self._repertoire, fcntl.LOCK_SH):
                signature = self._signature_disque()
                if signature is None:
                    raise RuntimeError("index absent, lancer scripts/reindex.py")
                cible = designation(self._repertoire)
                metas: MetasCompactes | None = None
                if cible is not None:
                    generation = int(cible["generation"])
                    nom_vecteurs = str(cible["vecteurs"])
                    nom_backlinks = str(cible["backlinks"])
                    try:
                        metas = MetasCompactes.ouvrir(
                            self._repertoire / cible["fragments_bin"], generation
                        )
                    except (OSError, ValueError, KeyError):
                        metas = None
                if metas is None:
                    generation, metas, nom_vecteurs, nom_backlinks = self._charger_json()
                vecteurs: NDArray[np.float32] = np.load(
                    self._repertoire / nom_vecteurs, mmap_mode="r"
                )
                fichier_backlinks = self._repertoire / nom_backlinks
                backlinks = (
                    json.loads(fichier_backlinks.read_text(encoding="utf-8"))
                    if fichier_backlinks.exists()
                    else {}
                )
                bm25 = self._ouvrir_bm25(generation, len(metas))
            if vecteurs.shape[0] == len(metas):
                return Instantane(
                    signature=signature,
                    generation=generation,
                    vecteurs=vecteurs,
                    metas=metas,
                    backlinks=backlinks,
                    bm25=bm25,
                )
            dernier = f"{vecteurs.shape[0]} vecteurs pour {len(metas)} metadonnees"
        raise RuntimeError(f"index incoherent sur disque : {dernier}")

    def _charger_json(self) -> tuple[int, MetasCompactes, str, str]:
        """Repli : parse complet de `meta.json`, converti aussitot en colonnes."""
        document = json.loads((self._repertoire / FICHIER_META).read_text(encoding="utf-8"))
        if isinstance(document, list):
            generation, brut = 0, document
            nom_vecteurs, nom_backlinks = FICHIER_VECTEURS, FICHIER_BACKLINKS
        else:
            generation = int(document.get("generation", 0))
            brut = document["fragments"]
            nom_vecteurs = document.get("vecteurs", FICHIER_VECTEURS)
            nom_backlinks = document.get("backlinks", FICHIER_BACKLINKS)
        del document
        metas = MetasCompactes.depuis_fragments(MetaFragment(**m) for m in brut)
        del brut
        return generation, metas, nom_vecteurs, nom_backlinks

    def _ouvrir_bm25(self, generation: int, n: int) -> Bm25Disque | None:
        if generation <= 0:
            return None
        fichier = self._repertoire / nom_bm25(generation)
        try:
            return Bm25Disque.ouvrir(fichier, generation, n)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError):
            logging.getLogger(__name__).warning("bm25 disque illisible : %s", fichier.name)
            return None

    def _courant(self) -> Instantane:
        """Instantane a jour. Recharge uniquement si la generation a change."""
        actuelle = self._signature_disque()
        if actuelle is None:
            # Index jamais construit : inoffensif, pas une erreur. Les outils de
            # lecture doivent rendre « rien » et non planter.
            self._instantane = None
            return Instantane(
                signature=-1,
                generation=0,
                vecteurs=np.empty((0, DIMENSIONS), dtype=np.float32),
                metas=MetasCompactes.depuis_fragments([]),
                backlinks={},
            )
        courant = self._instantane
        if courant is not None and actuelle == courant.signature:
            return courant
        with self._charge_verrou:
            courant = self._instantane
            if courant is None or self._signature_disque() != courant.signature:
                # Lacher l'ancienne generation AVANT de charger la nouvelle :
                # sinon deux copies de meta.json coexistent au pic.
                self._instantane = None
                del courant
                nouveau = self._charger()
                self._instantane = nouveau
                liberer_memoire()
                return nouveau
            return courant

    def invalider(self) -> None:
        """Force la relecture au prochain acces (a appeler apres avoir pris le verrou)."""
        self._instantane = None

    # ------------------------------------------------------------- proprietes

    @property
    def vecteurs(self) -> NDArray[np.float32]:
        return self._courant().vecteurs

    @property
    def metas(self) -> MetasCompactes:
        return self._courant().metas

    @property
    def backlinks(self) -> dict[str, list[str]]:
        return self._courant().backlinks

    @property
    def fragments_par_note(self) -> dict[str, NDArray[np.int32]]:
        return self._courant().fragments_par_note

    @property
    def noms_vers_chemins(self) -> dict[str, list[str]]:
        return self._courant().noms_vers_chemins

    def chemins_indexes(self) -> set[str]:
        """Notes de l'index publie, depuis la table des chemins (aucun fragment decode)."""
        return set(self._courant().metas.chemins)

    # --------------------------------------------------------------- recherche

    def _classement_vecteur(
        self, instantane: Instantane, q: NDArray[np.float32], mix: bool
    ) -> tuple[NDArray[np.int64], NDArray[np.float64], NDArray[np.int64]]:
        """(notes ordonnees, score par note, meilleure ligne par note), notes indexables.

        `mix=False` : moyenne des fragments ; `mix=True` : 0,5 max + 0,5 moyenne.
        Tri stable par score decroissant : a egalite, ordre d'apparition des notes,
        comme l'ancien `list.sort` sur le dictionnaire `fragments_par_note`.
        """
        # Vecteurs normalises des deux cotes : le produit scalaire EST le cosinus.
        scores = np.asarray(instantane.vecteurs, dtype=np.float32) @ q
        maxima, moyennes, meilleures = instantane.agreger(scores)
        if moyennes is None:  # pragma: no cover - agreger(moyenne=True)
            raise RuntimeError("moyennes absentes")
        note = 0.5 * maxima.astype(np.float64) + 0.5 * moyennes if mix else moyennes
        candidates = np.flatnonzero(instantane.indexables())
        ordre = candidates[np.argsort(-note[candidates], kind="stable")]
        return ordre, note, meilleures

    def recherche_vectorielle(self, requete: str, limit: int = 10) -> list[Resultat]:
        if not self.disponible:
            return []
        instantane = self._courant()
        if not len(instantane.metas):
            return []
        q = vectoriser_un(requete)
        # Le score d'une note est la *moyenne* de ses fragments, pas leur maximum.
        # Avec le maximum, une note de 14 fragments a 14 tirages pour en placer un
        # haut la ou une fiche courte en a 3 : les dumps longs gagnent mecaniquement.
        # Mesure sur le jeu de reference : max 5/20, moyenne 9/20.
        #
        # Filtre `indexable` a la LECTURE (cf. `Instantane.indexables`) : mesure du
        # 2026-09-18, sans lui 11 des 54 reponses du banc contenaient un chemin de
        # corbeille dans leur top-10.
        ordre, note, meilleures = self._classement_vecteur(instantane, q, mix=False)
        metas = instantane.metas
        sortie: list[Resultat] = []
        for k in ordre[:limit].tolist():
            ligne = int(meilleures[k])
            sortie.append(
                Resultat(
                    chemin=metas.chemins[k],
                    titre=metas.titre(ligne),
                    # L'apercu vient du *meilleur* fragment, pas d'un fragment moyen :
                    # c'est celui-la que le lecteur veut voir.
                    apercu=metas.apercu(ligne),
                    score=float(note[k]),
                    origine="vecteur",
                )
            )
        return sortie

    def recherche_lexicale(self, requete: str, limit: int = 10) -> list[Resultat]:
        """Comptage de mots-cles. Complement du vectoriel sur les termes rares.

        La recherche vectorielle est mauvaise sur un identifiant exact (`ORA-01555`,
        un nom de fichier) : le modele n'a jamais vu ce token. Le lexical la rattrape.
        """
        mots = {m.lower() for m in _MOT.findall(requete)}
        if not mots:
            return []
        instantane = self._courant()
        # Voie fraiche en tete : une note pas encore indexee n'a pas d'autre chance.
        indexees = instantane.fragments_par_note
        resultats: list[Resultat] = [r for r in _frais(requete, limit) if r.chemin not in indexees]
        autorises = dict(zip(instantane.metas.chemins, instantane.indexables().tolist(),
                             strict=True))
        for bloc in instantane.metas.blocs():
            for chemin, _, titre, apercu in bloc:
                # Meme garde que `recherche_hybride` : cf. `recherche_vectorielle`.
                if not autorises[chemin]:
                    continue
                corpus = f"{titre} {apercu} {chemin}".lower()
                touches = sum(1 for mot in mots if mot in corpus)
                if touches:
                    resultats.append(
                        Resultat(
                            chemin=chemin,
                            titre=titre,
                            apercu=apercu,
                            score=touches / len(mots),
                            origine="lexical",
                        )
                    )
        resultats.sort(key=lambda r: -r.score)
        return _dedupliquer(resultats, limit)

    def recherche_hybride(self, requete: str, limit: int = 10) -> list[Resultat]:
        """Fusion par rang reciproque vecteur (mix) + BM25 plein texte, prior d'autorite.

        Mesure 2026-09-14 (scripts/eval_retrieval.py, 40 requetes, index reel) : voir
        docs/eval-retrieval.md. Retombe sur l'ancien lexical tant que le BM25 n'est pas pret.
        """
        instantane = self._courant()
        # Pool plancher : le dedoublonnage ecarte des candidats, et un top 5 avec un
        # pool de 25 perdait des notes que le pool de 150 retrouvait (audit 2026-09-25).
        pool = max(limit * 5, POOL_MIN)
        # Voie fraiche (vault_mcp.frais) : notes du miroir que l'index publie ne
        # reflete pas encore -- ConvIA arrivees par rclone, lots en attente d'embedding.
        frais = _frais(requete, pool)
        if not len(instantane.metas):
            return frais[:limit]
        bm25 = self._bm25_pret(instantane)
        if bm25 is None:
            # Voie froide (BM25 pas encore pret) : meme prior d'autorite multiplicatif,
            # applique AVANT la troncature pour pouvoir remonter un canon.
            fusion = fusion_rang_reciproque(
                self.recherche_vectorielle(requete, limit * 2),
                self.recherche_lexicale(requete, limit * 2),
                limit * 4,
            )
            amplitude = amplitude_autorite()
            if amplitude and not historique(requete):
                fusion = sorted(
                    (
                        Resultat(r.chemin, r.titre, r.apercu,
                                 r.score * facteur_autorite(r.chemin, amplitude), r.origine)
                        for r in fusion
                    ),
                    key=lambda r: -r.score,
                )
            return fusion[:limit]
        q = vectoriser_un(requete)
        # mix : la moyenne seule noie une note courte et precise, le max seul
        # favorise les dumps longs. Mesure : MRR 0,468 contre 0,249 (moyenne).
        ordre, _, meilleures = self._classement_vecteur(instantane, q, mix=True)
        metas = instantane.metas
        if isinstance(bm25, Bm25Disque):
            lexical = self._classement_bm25_disque(bm25, requete, instantane, pool)
        else:
            lexical = self._classement_bm25(bm25, requete, instantane, pool)

        cumul: dict[str, float] = {}
        ligne_de: dict[str, int] = {}
        for rang, k in enumerate(ordre[:pool].tolist()):
            chemin = metas.chemins[k]
            cumul[chemin] = cumul.get(chemin, 0.0) + 1.0 / (61 + rang)
            ligne_de[chemin] = int(meilleures[k])
        for rang, (chemin, ligne) in enumerate(lexical):
            cumul[chemin] = cumul.get(chemin, 0.0) + 1.0 / (61 + rang)
            ligne_de.setdefault(chemin, ligne)
        # La voie fraiche remplace a elle seule vecteur ET BM25 pour une note ABSENTE
        # de l'index : son poids compense l'absence de seconde liste. Une note deja
        # indexee garde son classement d'index (garde aussi cote worker, cf. frais.py) :
        # le lui cumuler faisait regresser le banc -- mesure en prod 2026-09-14.
        poids_frais = _poids_frais()
        recents: dict[str, Resultat] = {}
        indexees = instantane.fragments_par_note
        for rang, resultat in enumerate(r for r in frais if r.chemin not in indexees):
            cumul[resultat.chemin] = cumul.get(resultat.chemin, 0.0) + poids_frais / (61 + rang)
            recents.setdefault(resultat.chemin, resultat)
        amplitude = amplitude_autorite()
        if amplitude and not historique(requete):
            for chemin in cumul:
                cumul[chemin] *= facteur_autorite(chemin, amplitude)
        ordonnes = sans_quasi_doublons(sorted(cumul.items(), key=lambda kv: -kv[1]), limit)
        sortie: list[Resultat] = []
        for chemin, score in ordonnes:
            if chemin in recents:
                # Le contenu frais est plus recent que l'apercu indexe.
                r = recents[chemin]
                sortie.append(Resultat(chemin, r.titre, r.apercu, score, "frais"))
            else:
                ligne = ligne_de[chemin]
                sortie.append(
                    Resultat(chemin, metas.titre(ligne), metas.apercu(ligne), score, "hybride")
                )
        return sortie

    # ----------------------------------------------------------- BM25 plein texte

    def _bm25_disque(self, instantane: Instantane) -> Bm25Disque | None:
        """BM25 publie avec la generation, ou amorce apres coup (sonde bornee)."""
        if instantane.bm25 is not None:
            return instantane.bm25
        if instantane.generation <= 0:
            return None
        trouve = instantane._cache.get("bm25")
        if trouve is not None:
            return trouve  # type: ignore[no-any-return]
        maintenant = time.monotonic()
        if maintenant - instantane._cache.get("bm25_sonde", -_BM25_SONDE_S) < _BM25_SONDE_S:
            return None
        instantane._cache["bm25_sonde"] = maintenant
        trouve = self._ouvrir_bm25(instantane.generation, len(instantane.metas))
        if trouve is not None:
            instantane._cache["bm25"] = trouve
        return trouve

    def _bm25_pret(self, instantane: Instantane) -> _Bm25 | Bm25Disque | None:
        """BM25 disponible, eventuellement d'une generation anterieure.

        Voie normale (2026-10-30) : `bm25.<gen>.bin`, publie par le writer avec la
        generation, simplement MAPPE -- rien n'est construit dans le serveur.

        Repli historique (generation sans bm25.bin : publiee par l'ancien code, ou pas
        encore amorcee) : le BM25 est reconstruit depuis le miroir (le texte complet
        n'est pas dans l'index), en arriere-plan, au plus une fois par
        `BM25_INTERVALLE_S` ; une generation anterieure reste servie en attendant --
        son classement est au niveau NOTE, filtre sur les notes encore presentes,
        donc toujours valide. Petit index (tests) : construction synchrone.
        """
        disque = self._bm25_disque(instantane)
        if disque is not None:
            # Lacher un BM25 historique encore en tas (plusieurs centaines de Mo).
            if self._bm25 is not None and not self._bm25_verrou.locked():
                self._bm25 = None
            return disque
        courant = self._bm25
        perime = courant is None or (
            courant.generation != instantane.signature
            and time.monotonic() - courant.construit_a >= BM25_INTERVALLE_S
        )
        # Garde anti-emballement (2026-09-21) : ne pas lancer une reconstruction
        # de plusieurs minutes sur une generation deja perimee sur disque. Chaque
        # build epingle son `Instantane` (~350 Mo de metas + mmap) pendant toute
        # sa duree ; construire sur du perime accumule les generations en RAM.
        frais = instantane.signature == self._signature_disque()
        if perime and frais and not self._bm25_verrou.locked():
            if len(instantane.metas) <= BM25_SYNCHRONE_MAX:
                self._construire_bm25(instantane)
            else:
                threading.Thread(
                    target=self._construire_bm25, args=(instantane,), daemon=True
                ).start()
        return self._bm25

    def _construire_bm25(self, instantane: Instantane) -> None:
        if not self._bm25_verrou.acquire(blocking=False):
            return
        try:
            if instantane.signature != self._signature_disque():
                # Devenu perime pendant l'attente du verrou : ne rien construire.
                return
            lieux = [(m.chemin, m.rang) for m in instantane.metas]
            cache = self._lire_cache_bm25()
            if (
                cache is not None
                and cache.signature == instantane.signature
                and cache.n == len(instantane.metas)
            ):
                # Redemarrage ou rebuild sur la meme generation : recharger au lieu
                # de relire tout le miroir.
                self._bm25 = _Bm25(instantane.signature, time.monotonic(), lieux, cache.index())
                logging.getLogger(__name__).info(
                    "BM25 recharge du cache (%d fragments)", len(lieux)
                )
                return
            construit = self._construire_bm25_incremental(instantane, lieux, cache)
            if construit is None:
                return
            self._bm25 = construit
        except Exception:  # noqa: BLE001 -- le lexical historique reste servi
            logging.getLogger(__name__).exception("construction BM25 echouee")
        finally:
            self._bm25_verrou.release()
            liberer_memoire()

    def _construire_bm25_incremental(
        self, instantane: Instantane, lieux: list[tuple[str, int]], cache: _CacheBm25 | None
    ) -> _Bm25 | None:
        """Build incremental : seules les notes dont (mtime, taille) a change sont relues.

        Un fragment sans note lisible retombe sur `titre + apercu`, exactement comme
        `textes_complets`. Le texte complet n'est jamais conserve en memoire plus
        longtemps qu'une note : le pic RAM ne depend plus de la taille du vault.
        """
        vocab: dict[str, int] = {}
        ancien_par_note: dict[str, dict[int, int]] = {}
        if cache is not None:
            compte = np.bincount(cache.ids, minlength=len(cache.vocab))
            morts = int(np.count_nonzero(compte == 0))
            if morts > max(20_000, int(len(cache.vocab) * BM25_VOCAB_MORT_MAX)):
                logging.getLogger(__name__).info(
                    "cache BM25 trop de lignes mortes (%d/%d), reconstruction a zero",
                    morts, len(cache.vocab),
                )
                cache = None
        if cache is not None:
            for i, mot in enumerate(cache.vocab):
                vocab[mot] = i
        if cache is not None:
            for k in range(cache.n):
                ancien_par_note.setdefault(cache.chemins[int(cache.note_ids[k])], {})[
                    int(cache.rangs[k])
                ] = k

        souhaites: dict[str, list[MetaFragment]] = {}
        for meta in instantane.metas:
            souhaites.setdefault(meta.chemin, []).append(meta)

        fragments: dict[tuple[str, int], tuple[NDArray[np.int32], NDArray[np.int32], int]] = {}
        notes_meta: dict[str, tuple[int, int]] = {}
        relues = 0
        racine = repertoire_vault()
        for fichier in notes(racine) if racine.is_dir() else []:
            relatif = fichier.relative_to(racine).as_posix()
            attendus = souhaites.get(relatif)
            if not attendus:
                continue
            try:
                etat = fichier.stat()
            except OSError:
                continue
            vieux = ancien_par_note.get(relatif)
            if (
                cache is not None
                and vieux is not None
                and cache.notes_meta.get(relatif) == (etat.st_mtime_ns, etat.st_size)
                and {m.rang for m in attendus} <= vieux.keys()
            ):
                for meta in attendus:
                    i = vieux[meta.rang]
                    debut, fin = int(cache.offsets[i]), int(cache.offsets[i + 1])
                    fragments[(relatif, meta.rang)] = (
                        cache.ids[debut:fin], cache.tf[debut:fin], int(cache.longueurs[i]),
                    )
                notes_meta[relatif] = (etat.st_mtime_ns, etat.st_size)
                continue
            try:
                contenu = fichier.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            morceaux = {f.rang: f.texte for f in fragmenter(relatif, contenu)}
            relues += 1
            for meta in attendus:
                texte = morceaux.get(meta.rang)
                if texte is None or not texte[:200].replace("\n", " ").startswith(meta.apercu[:200]):
                    texte = f"{meta.titre} {meta.apercu}"
                fragments[(relatif, meta.rang)] = postings(
                    f"{meta.chemin} {meta.titre} {texte}", vocab
                )
            notes_meta[relatif] = (etat.st_mtime_ns, etat.st_size)

        termes_parts: list[NDArray[np.int32]] = []
        tf_parts: list[NDArray[np.int32]] = []
        docs_parts: list[NDArray[np.int32]] = []
        longueurs = np.zeros(len(instantane.metas), dtype=np.float32)
        for i, meta in enumerate(instantane.metas):
            postings_frag = fragments.get((meta.chemin, meta.rang))
            if postings_frag is None:
                # Note absente ou illisible : repli identique a `textes_complets`.
                postings_frag = postings(
                    f"{meta.chemin} {meta.titre} {meta.titre} {meta.apercu}", vocab
                )
            uniques, comptes, longueur = postings_frag
            longueurs[i] = longueur
            if not len(uniques):
                continue
            termes_parts.append(uniques)
            tf_parts.append(comptes)
            docs_parts.append(np.full(len(uniques), i, dtype=np.int32))
        # Aucune note relue ni ajoutee/retiree : le cache disque est deja a jour, le
        # reecrire (~450 Mo) userait le SSD pour rien toutes les 15 min.
        inchange = (
            cache is not None
            and relues == 0
            and len(notes_meta) == len(souhaites)
            and len(cache.notes_meta) == len(souhaites)
        )
        if instantane.signature != self._signature_disque():
            # Un publish a eu lieu pendant la lecture du miroir : ne pas assigner ce
            # build perime, mais garder le cache : les postings par note restent
            # valides et le prochain build finira en secondes au lieu de repartir de
            # zero (sinon un build plus long que l'intervalle de publication boucle).
            if not inchange:
                self._ecrire_cache_bm25(
                    instantane.signature, lieux, vocab, termes_parts, tf_parts, docs_parts,
                    longueurs, notes_meta,
                )
            return None
        if inchange and self._bm25 is not None and self._bm25.lieux == lieux:
            # Publish sans changement de note : memes postings, memes ids de vocab,
            # aucun besoin de reconstruire la CSR (argsort de 50 M de postings).
            return _Bm25(instantane.signature, time.monotonic(), lieux, self._bm25.index)
        index = IndexBM25.assembler(
            vocab, termes_parts, tf_parts, docs_parts, longueurs, len(instantane.metas)
        )
        if not inchange:
            self._ecrire_cache_bm25(
                instantane.signature, lieux, vocab, termes_parts, tf_parts, docs_parts,
                longueurs, notes_meta,
            )
        return _Bm25(instantane.signature, time.monotonic(), lieux, index)

    def _lire_cache_bm25(self) -> _CacheBm25 | None:
        if not BM25_CACHE_ACTIF:
            return None
        fichier = self._repertoire / FICHIER_BM25_CACHE
        try:
            with np.load(fichier, allow_pickle=False) as archive:
                if int(archive["version"]) != BM25_CACHE_VERSION:
                    return None
                notes_chemins = _decoder(archive["notes_chemins"])
                notes_mtime = archive["notes_mtime"].tolist()
                notes_taille = archive["notes_taille"].tolist()
                return _CacheBm25(
                    signature=int(archive["signature"]),
                    vocab=_decoder(archive["vocab"]),
                    chemins=_decoder(archive["chemins"]),
                    note_ids=archive["note_ids"],
                    rangs=archive["rangs"],
                    offsets=archive["offsets"],
                    ids=archive["ids"],
                    tf=archive["tf"],
                    longueurs=archive["longueurs"],
                    notes_meta={
                        chemin: (int(mtime), int(taille))
                        for chemin, mtime, taille in zip(notes_chemins, notes_mtime, notes_taille)
                    },
                    n=int(archive["n"]),
                )
        except FileNotFoundError:
            return None
        except (OSError, KeyError, ValueError, EOFError):
            logging.getLogger(__name__).warning("cache BM25 illisible, reconstruction", exc_info=True)
            return None

    def _ecrire_cache_bm25(
        self,
        signature: int,
        lieux: list[tuple[str, int]],
        vocab: dict[str, int],
        termes_parts: Sequence[NDArray[np.int32]],
        tf_parts: Sequence[NDArray[np.int32]],
        docs_parts: Sequence[NDArray[np.int32]],
        longueurs: NDArray[np.float32],
        notes_meta: dict[str, tuple[int, int]],
    ) -> None:
        """Persiste les postings : le prochain build ne re-tokenise que le delta."""
        if not BM25_CACHE_ACTIF:
            return
        tmp = self._repertoire / (FICHIER_BM25_CACHE + ".tmp")
        try:
            tailles = np.zeros(len(lieux), dtype=np.int64)
            for part, docs in zip(termes_parts, docs_parts):
                tailles[int(docs[0])] = len(part)
            offsets = np.zeros(len(lieux) + 1, dtype=np.int64)
            np.cumsum(tailles, out=offsets[1:])
            ids = (
                np.concatenate(termes_parts) if termes_parts else np.empty(0, dtype=np.int32)
            )
            tf = np.concatenate(tf_parts) if tf_parts else np.empty(0, dtype=np.int32)
            identifiants: dict[str, int] = {}
            chemins: list[str] = []
            note_ids = np.empty(len(lieux), dtype=np.int32)
            rangs = np.empty(len(lieux), dtype=np.int32)
            for k, (chemin, rang) in enumerate(lieux):
                note_id = identifiants.get(chemin)
                if note_id is None:
                    note_id = len(chemins)
                    identifiants[chemin] = note_id
                    chemins.append(chemin)
                note_ids[k] = note_id
                rangs[k] = rang
            fichiers = list(notes_meta)
            with open(tmp, "wb") as fh:
                np.savez(
                    fh,
                    version=np.int64(BM25_CACHE_VERSION),
                    signature=np.int64(signature),
                    n=np.int64(len(lieux)),
                    vocab=_encoder(list(vocab)),
                    chemins=_encoder(chemins),
                    note_ids=note_ids,
                    rangs=rangs,
                    offsets=offsets,
                    ids=ids,
                    tf=tf,
                    longueurs=longueurs,
                    notes_chemins=_encoder(fichiers),
                    notes_mtime=np.array(
                        [notes_meta[c][0] for c in fichiers], dtype=np.int64
                    ),
                    notes_taille=np.array(
                        [notes_meta[c][1] for c in fichiers], dtype=np.int64
                    ),
                )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._repertoire / FICHIER_BM25_CACHE)
        except Exception:  # noqa: BLE001 -- le cache est une optimisation, jamais un prerequis
            logging.getLogger(__name__).warning("ecriture du cache BM25 impossible", exc_info=True)
            with contextlib.suppress(OSError):
                tmp.unlink()

    @staticmethod
    def _classement_bm25(
        bm25: _Bm25, requete: str, instantane: Instantane, limit: int
    ) -> list[tuple[str, int]]:
        scores = bm25.index.scores(requete)
        touches = np.nonzero(scores)[0]
        meilleur: dict[str, tuple[float, int]] = {}
        for i in touches[np.argsort(-scores[touches], kind="stable")]:
            chemin, rang = bm25.lieux[int(i)]
            if chemin in meilleur:
                continue
            lignes = instantane.fragments_par_note.get(chemin)
            if lignes is None or not indexable(chemin):
                continue
            rangs = instantane.metas.rangs[lignes]
            egaux = np.flatnonzero(rangs == rang)
            ligne = int(lignes[int(egaux[0])] if len(egaux) else lignes[0])
            meilleur[chemin] = (float(scores[i]), ligne)
            if len(meilleur) >= limit:
                break
        return [(chemin, ligne) for chemin, (_, ligne) in meilleur.items()]

    @staticmethod
    def _classement_bm25_disque(
        bm25: Bm25Disque, requete: str, instantane: Instantane, limit: int
    ) -> list[tuple[str, int]]:
        """Notes par meilleur fragment BM25, en numpy (lignes BM25 = lignes d'index).

        Meme ordre que l'ancien parcours des fragments par score decroissant (tri
        stable) en gardant le premier de chaque note : score max de la note, puis a
        egalite la plus petite ligne atteignant ce max.
        """
        scores = bm25.scores(requete)
        maxima, _, meilleures = instantane.agreger(scores, moyenne=False)
        candidates = np.flatnonzero((maxima > 0) & instantane.indexables())
        if not len(candidates):
            return []
        ordre = candidates[np.lexsort((meilleures[candidates], -maxima[candidates]))][:limit]
        chemins = instantane.metas.chemins
        return [(chemins[k], int(meilleures[k])) for k in ordre.tolist()]

    # ------------------------------------------------------------ reindexation

    def reindexer_note(self, chemin: str, contenu: str) -> dict[str, object]:
        """Reindexe UNE note. Conserve pour compatibilite : delegue au batch."""
        return self.reindexer_notes({chemin: contenu})

    def reindexer_notes(
        self,
        changements: Mapping[str, str | None],
        *,
        attente_verrou_s: float | None = None,
    ) -> dict[str, object]:
        """Reindexe N notes en UNE seule publication, contenus deja lus.

        `changements` : chemin (relatif au vault, separateurs POSIX) -> contenu
        ACTUEL, ou `None` pour retirer la note de l'index (suppression, ou source
        disparue du miroir apres un renommage). `None` n'est PAS simule par une
        note vide : une note vide produirait un fragment vide indexable, une
        suppression doit retirer les lignes.
        """
        return self.reindexer_chemins(
            list(changements), lambda chemin: changements[chemin],
            attente_verrou_s=attente_verrou_s,
        )

    def reindexer_chemins(
        self,
        chemins: Sequence[str],
        lecteur: Callable[[str], str | None | object],
        *,
        attente_verrou_s: float | None = None,
    ) -> dict[str, object]:
        """Reindexe N chemins en UNE seule publication, contenus lus SOUS verrou.

        `lecteur(chemin)` rend le contenu courant, `None` pour retirer la note, ou
        `IGNORER` pour laisser la note telle quelle (source illisible).

        La lecture DOIT se faire sous verrou. Un worker qui attend la fin d'un full
        de 2 h avec des contenus lus avant l'attente republierait par-dessus le full
        un etat vieux de deux heures -- exactement la perte que le verrou est cense
        empecher.

        Le dictionnaire construit porte le last-write-wins : une note modifiee dix
        fois pendant la fenetre de coalescence n'est vectorisee qu'une fois.

        Leve `VerrouOccupe` si un autre writer travaille et `attente_verrou_s` est
        ecoule -- l'appelant doit alors laisser ses chemins dans la file durable,
        surtout pas forcer.
        """
        if not self.disponible:
            raise RuntimeError("index absent, lancer scripts/reindex.py")
        if not chemins:
            return {"etat": "sans_objet", "notes": 0}

        with verrou_writers(self._repertoire, attente_verrou_s):
            changements: dict[str, str | None] = {}
            ignores: list[str] = []
            for chemin in dict.fromkeys(chemins):
                contenu = lecteur(chemin)
                if contenu is IGNORER:
                    # Le chemin n'a pas ete traite : l'appelant ne doit pas
                    # l'acquitter, sinon la modification disparait de la file et
                    # n'est plus rattrapee que par le full quotidien.
                    ignores.append(chemin)
                    continue
                if contenu is not None and not isinstance(contenu, str):
                    raise RuntimeError(f"contenu invalide pour {chemin}")
                changements[chemin] = contenu
            if not changements:
                return {"etat": "sans_objet", "notes": 0, "ignores": ignores}

            # Generation sous verrou : rechargement seulement si elle a change (le
            # worker vient souvent de la charger pour `ecarts_miroir`). L'entete de
            # meta.json est relu, en plus de la signature mtime : deux publications
            # dans le meme tic d'horloge du systeme de fichiers ne trompent pas.
            instantane = self._courant()
            entete = _lire_entete(self._repertoire)
            if (int(entete["generation"]) if entete else 0) != instantane.generation:
                self.invalider()
                instantane = self._courant()
            anciens = instantane.metas
            avant_fragments = len(anciens)
            avant_notes = anciens.nb_notes
            cibles = set(changements)

            # 1. Fragments des contenus actuels, strictement comme scripts/reindex.py.
            textes: list[str] = []
            nouvelles: list[MetaFragment] = []
            for chemin, contenu in changements.items():
                if contenu is None:
                    continue
                for fragment in fragmenter(chemin, contenu):
                    textes.append(fragment.texte)
                    nouvelles.append(
                        MetaFragment(
                            chemin=fragment.chemin,
                            rang=fragment.rang,
                            titre=fragment.titre,
                            apercu=fragment.texte[:APERCU_CARACTERES].replace("\n", " "),
                        )
                    )
            vecteurs_nouveaux = (
                vectoriser(textes) if textes else np.empty((0, DIMENSIONS), dtype=np.float32)
            )

            # 2. Lignes des AUTRES notes, conservees a l'identique -- recopiees par
            #    blocs depuis les fichiers mappes de la generation courante, sans
            #    jamais materialiser la matrice ni les metadonnees (pics 5-8 Go avant).
            garde = anciens.lignes_hors(cibles)
            lignes = len(garde) + len(nouvelles)
            vecteurs_anciens = instantane.vecteurs

            def ecrire_vecteurs(cible: Path) -> None:
                _ecrire_npy_flux(
                    cible, lignes, [*_blocs_gardes(vecteurs_anciens, garde), vecteurs_nouveaux]
                )

            def ecrire_metas(cible: Path, generation: int) -> None:
                anciens.ecrire_fusion(cible, generation, garde, nouvelles)

            bm25_ancien = self._bm25_disque(instantane) or self._ouvrir_bm25(
                instantane.generation, avant_fragments
            )
            ecrire_bm25: Callable[[Path, int], None] | None = None
            if bm25_ancien is not None:
                base = bm25_ancien

                def ecrire_bm25(cible: Path, generation: int) -> None:
                    bm25_disque.ecrire_fusion(
                        cible, generation, base, garde,
                        (
                            texte_bm25(m.chemin, m.titre, t)
                            for m, t in zip(nouvelles, textes, strict=True)
                        ),
                    )

            # 3. Backlinks : on retire TOUTES les notes du lot des listes de sources,
            #    puis on rejoue la contribution courante de celles qui existent encore.
            backlinks: dict[str, list[str]] = {}
            for cible, sources in instantane.backlinks.items():
                restantes = [source for source in sources if source not in cibles]
                if restantes:
                    backlinks[cible] = restantes
            for chemin, contenu in changements.items():
                if contenu is None:
                    continue
                for cible in extraire_wikilinks(contenu):
                    if chemin not in backlinks.setdefault(cible, []):
                        backlinks[cible].append(chemin)

            _publier(
                self._repertoire, lignes, ecrire_vecteurs, ecrire_metas, backlinks, ecrire_bm25
            )
            notes_apres = (
                avant_notes
                - sum(1 for c in cibles if c in instantane.fragments_par_note)
                + len({m.chemin for m in nouvelles})
            )
            self.invalider()
            liberer_memoire()

        supprimees = sum(1 for contenu in changements.values() if contenu is None)
        return {
            "etat": "applique",
            "ignores": ignores,
            "notes": len(changements),
            "notes_supprimees": supprimees,
            "chemins": sorted(changements)[:20],
            "fragments_avant": avant_fragments,
            "fragments_nouveaux": len(nouvelles),
            "fragments_apres": lignes,
            "notes_indexees_avant": avant_notes,
            "notes_indexees_apres": notes_apres,
            "cibles_backlinks": len(backlinks),
        }

    # ---------------------------------------------------------------- graphe

    def contexte_graphe(self, chemin: str, limite: int = 50) -> dict[str, object]:
        """Backlinks, liens sortants et voisins immediats d'une note."""
        instantane = self._courant()
        nom = chemin.rsplit("/", 1)[-1].removesuffix(".md")

        entrants = [c for c in instantane.backlinks.get(nom, []) if c != chemin][:limite]

        sortants: list[dict[str, object]] = []
        for cible, sources in instantane.backlinks.items():
            if chemin not in sources:
                continue
            resolus = instantane.noms_vers_chemins.get(cible, [])
            sortants.append(
                {
                    "cible": cible,
                    "chemins": resolus[:3],
                    # Un wikilink vers une note inexistante est courant dans Obsidian.
                    # Le signaler vaut mieux que le taire : c'est souvent une note a ecrire.
                    "resolu": bool(resolus),
                }
            )
            if len(sortants) >= limite:
                break

        return {
            "chemin": chemin,
            "existe": chemin in instantane.fragments_par_note,
            "backlinks": entrants,
            "nb_backlinks": len(instantane.backlinks.get(nom, [])),
            "liens_sortants": sortants,
            "nb_liens_sortants": len(sortants),
        }


def textes_bm25_miroir(metas: MetasCompactes, racine: Path) -> Iterator[str]:
    """Texte BM25 de chaque ligne, dans l'ordre des lignes, relu depuis le miroir.

    Meme regle que le build historique : note absente, illisible ou modifiee depuis
    l'indexation (debut de texte different de l'apercu) -> `titre + apercu`. Une
    seule note decoupee en memoire a la fois (les fragments d'une note sont
    contigus ; sinon elle est simplement relue).
    """
    courant: str | None = None
    morceaux: dict[int, str] = {}
    for bloc in metas.blocs():
        for chemin, rang, titre, apercu in bloc:
            if chemin != courant:
                courant = chemin
                morceaux = {}
                fichier = racine / chemin
                try:
                    contenu = fichier.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    contenu = None
                if contenu is not None:
                    morceaux = {f.rang: f.texte for f in fragmenter(chemin, contenu)}
            texte = morceaux.get(rang)
            if texte is None or not texte[:200].replace("\n", " ").startswith(apercu[:200]):
                texte = f"{titre} {apercu}"
            yield texte_bm25(chemin, titre, texte)


def amorcer_bm25(
    repertoire: Path | None = None, attente_s: float | None = None, forcer: bool = False
) -> dict[str, object]:
    """Ecrit `bm25.<gen>.bin` pour la generation PUBLIEE, s'il manque.

    A lancer une fois apres le deploiement (l'index en place n'a pas de BM25 disque),
    ou apres une publication de l'ancien code. Ensuite chaque publication
    incrementale le reporte d'elle-meme, et le full le reconstruit.

    Verrou writers tenu : aucune publication ne peut changer la generation pendant
    la relecture du miroir. Le fichier est ecrit sous un nom temporaire puis
    renomme : un serveur ne voit jamais de BM25 partiel (la queue du fichier a
    sections serait d'ailleurs invalide).
    """
    repertoire = repertoire or repertoire_index()
    with verrou_writers(repertoire, attente_s):
        index = Index(repertoire)
        if not index.disponible:
            return {"etat": "index_absent"}
        instantane = index._courant()
        generation = instantane.generation
        if generation <= 0:
            return {"etat": "format_herite", "detail": "publier une generation d'abord"}
        cible = repertoire / nom_bm25(generation)
        if cible.exists() and not forcer:
            return {"etat": "deja_present", "generation": generation}
        tmp = repertoire / f"bm25.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.bin"
        debut = time.monotonic()
        try:
            n = bm25_disque.ecrire_complet(
                tmp, generation, textes_bm25_miroir(instantane.metas, repertoire_vault())
            )
            if n != len(instantane.metas):
                raise RuntimeError(f"bm25 : {n} lignes pour {len(instantane.metas)} fragments")
            tmp.replace(cible)
            _fsync_repertoire(repertoire)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
        with _verrou_publication(repertoire, fcntl.LOCK_EX):
            manifeste = lire_manifeste(repertoire)
            if manifeste is not None and manifeste.get("generation") == generation:
                manifeste["bm25_bin"] = cible.name
                _ecrire_manifeste(repertoire, manifeste, f"{os.getpid()}.{uuid.uuid4().hex[:8]}")
        return {
            "etat": "ecrit",
            "generation": generation,
            "fragments": n,
            "duree_s": round(time.monotonic() - debut, 1),
        }


def fusion_rang_reciproque(
    a: list[Resultat], b: list[Resultat], limit: int, k: int = 60
) -> list[Resultat]:
    """RRF : score = somme de 1/(k + rang). Insensible a l'echelle des scores.

    Fusionner des scores bruts serait faux : un cosinus vit dans [-1, 1], un
    comptage de mots-cles dans [0, 1] avec une toute autre distribution.
    """
    cumul: dict[str, float] = {}
    vus: dict[str, Resultat] = {}
    for liste in (a, b):
        for rang, resultat in enumerate(liste):
            cumul[resultat.chemin] = cumul.get(resultat.chemin, 0.0) + 1.0 / (k + rang + 1)
            vus.setdefault(resultat.chemin, resultat)
    ordonnes = sorted(cumul.items(), key=lambda kv: -kv[1])
    return [
        Resultat(
            chemin=chemin,
            titre=vus[chemin].titre,
            apercu=vus[chemin].apercu,
            score=score,
            origine="hybride",
        )
        for chemin, score in ordonnes[:limit]
    ]


def _poids_frais() -> float:
    # 1.0 et non 2.0 : a 2.0 les revues/analyses non indexees evincaient la note
    # canonique du top 1 (sonde servie 2026-09-15 : MRR 0,62 a 2.0, 0,72 a 1.0).
    return float(os.environ.get("VAULT_MCP_POIDS_FRAIS", "1.0"))


def _frais(requete: str, limit: int) -> list[Resultat]:
    """Classement de la voie fraiche, vide si desactivee ou absente."""
    if not _poids_frais():
        return []
    # Import tardif : `frais` importe `Resultat` depuis ce module.
    from vault_mcp import frais

    return frais.rechercher(requete, limit)


def _dedupliquer(resultats: list[Resultat], limit: int) -> list[Resultat]:
    """Garde le meilleur fragment par note : sinon une note longue occupe tout le top."""
    vus: set[str] = set()
    sortie: list[Resultat] = []
    for r in resultats:
        if r.chemin in vus:
            continue
        vus.add(r.chemin)
        sortie.append(r)
        if len(sortie) >= limit:
            break
    return sortie


__all__ = [
    "DIMENSIONS",
    "FICHIER_MANIFESTE",
    "Index",
    "IGNORER",
    "Instantane",
    "MetaFragment",
    "Resultat",
    "VerrouOccupe",
    "extraire_wikilinks",
    "chemins_publies",
    "cle_quasi_doublon",
    "designation",
    "fusion_rang_reciproque",
    "sans_quasi_doublons",
    "repertoire_index",
    "sauvegarder",
    "verrou_writers",
]
