"""Selection des notes indexables du miroir.

Extrait de `scripts/reindex.py` pour que le full ET le worker incremental
appliquent EXACTEMENT les memes regles. Deux listes d'exclusion divergentes
produiraient un worker qui reindexe en boucle des notes que le full retire --
et un `reindex.py --check` qui ne converge jamais.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

VAULT_DEFAUT = Path("/srv/vault-mirror")

# Repertoires sans valeur semantique : etat local d Obsidian, zones de travail
# d outils, et les journaux LiveSync (jusqu a 1,3 Mo piece de bruit pur).
EXCLUS = (
    ".trash-mcp/",
    ".obsidian/",
    ".trash/",
    # Corbeille de la publication Wiki : 2 065 fragments indexes au 2026-09-14, qui
    # remontaient devant les fiches vivantes (`entities/VPS Étude.md` supprimee).
    ".trash-wiki-publish/",
    ".temp/",
    ".git/",
    ".staging/",
    # Outillage, pas de la connaissance. Indexes par erreur au premier passage :
    # 5 185 fragments (11,5 % de l index) de configuration d agents et de commandes.
    ".claude/",
    ".hermes/",
    ".mdinbox/",
)

# Fichiers generes ou agregats : leur contenu est deja indexe ailleurs, et leur
# taille leur donne un poids sans rapport avec leur valeur (index.md = 152 fragments).
FICHIERS_EXCLUS = ("index.md", "log.md")

# Transcripts produits par les evaluations RAG elles-memes (bancs e2e qui posent
# une question golden a un modele avec un CONTEXTE injecte), re-exportes par ConvIA.
# 267 notes au 2026-09-25, souvent en 4-8 copies quasi identiques : elles
# remontaient en tete (audit 2026-09-25, n23) et contaminaient les etiquettes.
# Seul le nom est teste : `indexable` ne voit que le chemin.
EVAL_RAG = re.compile(r"^raw/assets/ConvIA/[^/]+/\d{4}-\d{2}-\d{2}_(?:rag-v2-answer-eval|question)-")


# Sessions de sous-agents qui CHERCHAIENT dans le Vault (retriever, web-researcher) :
# bruit autoreferent, elles remontaient en mode vecteur sur n importe quelle requete
# technique. Et analyses de sessions `local-command-caveat` : ~640 gabarits de ~800
# octets, 546 corps identiques (audit corpus 2026-10-30).
SESSIONS_BRUIT = re.compile(
    r"^raw/assets/ConvIA(?:-Analysis)?/.*(?:obsidian-context-retriever|web-researcher)[^/]*$"
    r"|^raw/assets/ConvIA-Analysis/.*local-command-caveat[^/]*$",
    re.IGNORECASE,
)

# Transcripts BRUTS `local-command-caveat` : 5 205 sessions Claude CLI dont le titre
# vient du premier message (une commande locale, `/effort`...). 99 % font ~1,2 Ko
# (commande seule), mais 19 depassent 20 Ko et sont de vraies sessions de travail
# (jusqu a 450 Ko) : seule la TAILLE les distingue, donc la regle vit dans `notes()`
# et `retenu()` (stat), pas dans `indexable()` (chemin seul).
CAVEAT_BRUT = re.compile(r"^raw/assets/ConvIA/.*local-command-caveat[^/]*$", re.IGNORECASE)
CAVEAT_TAILLE_MAX = 20_000

# Familles : meme dossier, meme nom, seul le suffixe hash differe
# (`2026-09-20_question-sata_8fbb0de7.md`, ConvIA-Analysis `..._78480131__analyse.md`,
# wiki/sources `x.md` / `x-fbe2f57a.md`). ATTENTION : le hash ConvIA est l id de
# session, donc une famille regroupe surtout des sessions DISTINCTES au titre
# generique (« conversation-cli », « projet » : 2 a 134 Ko dans une meme famille).
# On n ecarte donc un membre que s il a la taille d un membre plus recent deja garde
# (+/- 5 % ou 256 octets) : meme titre + meme jour + meme taille = question rejouee
# ou re-generation, pas une autre conversation. Suffixe `_<8hex>` (hash parfois tout
# en chiffres) ou `-<8hex>` avec au moins une lettre (`rapport-20261030.md` = date).
_SUFFIXE_FAMILLE = re.compile(
    r"(?:_[0-9a-f]{8}|-(?=[0-9]{0,7}[a-f])[0-9a-f]{8})(__analyse)?\.md$"
)
PREFIXES_FAMILLES = ("raw/", "wiki/sources/")
TOLERANCE_TAILLE = 0.05
TOLERANCE_OCTETS = 256


def familles_actives() -> bool:
    """`VAULT_MCP_DEDUP_FAMILLES=0` : indexer tous les membres d une famille."""
    return os.environ.get("VAULT_MCP_DEDUP_FAMILLES", "1") != "0"


def cle_famille(relatif: str) -> str | None:
    """Cle de famille, ou None si le chemin n est pas soumis au dedoublonnage."""
    if not relatif.startswith(PREFIXES_FAMILLES):
        return None
    dossier, _, nom = relatif.rpartition("/")
    m = _SUFFIXE_FAMILLE.search(nom)
    base = nom[: m.start()] + (m.group(1) or "") if m else nom.removesuffix(".md")
    return f"{dossier}/{base}".lower()


def _meme_taille(a: int, b: int) -> bool:
    return abs(a - b) <= max(TOLERANCE_OCTETS, TOLERANCE_TAILLE * max(a, b))


def _gagnants(chemins: list[tuple[str, Path]]) -> set[str]:
    """Chemins retenus parmi (relatif, absolu) apres les regles par `stat`.

    1) caveat brut < CAVEAT_TAILLE_MAX ecarte ; 2) dans une famille, du plus recent
    (mtime, puis nom) au plus ancien, un membre est ecarte s il a la taille d un
    membre deja garde. Seuls les caveats et les familles a >= 2 notes sont `stat`-es.
    Deterministe pour un etat donne du miroir.
    """
    familles = familles_actives()
    groupes: dict[str, list[tuple[str, Path]]] = {}
    gardes: set[str] = set()
    for relatif, absolu in chemins:
        if CAVEAT_BRUT.match(relatif):
            try:
                if absolu.stat().st_size < CAVEAT_TAILLE_MAX:
                    continue
            except OSError:
                continue
        cle = cle_famille(relatif) if familles else None
        if cle is None:
            gardes.add(relatif)
        else:
            groupes.setdefault(cle, []).append((relatif, absolu))
    for membres in groupes.values():
        if len(membres) == 1:
            gardes.add(membres[0][0])
            continue
        etats: list[tuple[int, str, int]] = []  # (mtime, relatif, taille)
        for relatif, absolu in membres:
            try:
                st = absolu.stat()
            except OSError:
                continue
            etats.append((st.st_mtime_ns, relatif, st.st_size))
        tailles: list[int] = []
        for _, relatif, taille in sorted(etats, reverse=True):
            if any(_meme_taille(taille, t) for t in tailles):
                continue
            tailles.append(taille)
            gardes.add(relatif)
    return gardes


def retenu(relatif: str, racine: Path | None = None) -> bool:
    """Meme decision que `notes()` pour UN chemin (regles par `stat`).

    Pour le worker incremental (`lecteur_miroir`) : sans ce test, il re-indexerait a
    chaque reconciliation les notes que `notes()` ecarte. Cout : un `stat`, plus un
    `scandir` du seul dossier parent pour un membre de famille.
    """
    cle = cle_famille(relatif) if familles_actives() else None
    if cle is None and not CAVEAT_BRUT.match(relatif):
        return True
    racine = racine or repertoire_vault()
    if cle is None:
        return bool(_gagnants([(relatif, racine / relatif)])) or not (racine / relatif).exists()
    dossier = relatif.rpartition("/")[0]
    try:
        freres = [
            (f"{dossier}/{e.name}", Path(e.path))
            for e in os.scandir(racine / dossier)
            if e.name.endswith(".md")
            and cle_famille(f"{dossier}/{e.name}") == cle
            and indexable(f"{dossier}/{e.name}")
        ]
    except OSError:
        return True
    if not any(r == relatif for r, _ in freres):
        return True  # absent du miroir : la decision appartient a l appelant
    return relatif in _gagnants(freres)


def repertoire_vault() -> Path:
    return Path(os.environ.get("VAULT_MCP_VAULT", str(VAULT_DEFAUT)))


def indexable(relatif: str) -> bool:
    """`relatif` : chemin POSIX relatif a la racine du miroir.

    Le test `.md` n'est pas redondant avec `notes()` : le worker incremental
    recoit des chemins venus du spool d'ecriture, qui accepte aussi des fichiers
    non-markdown. Sans ce test, une piece jointe deposee par le MCP serait
    vectorisee alors que le full ne la voit pas -- et `reindex.py --check` la
    signalerait comme orpheline a chaque passage.
    """
    nom = relatif.rsplit("/", 1)[-1]
    return not (
        not relatif.endswith(".md")
        or relatif.startswith(EXCLUS)
        or nom.startswith("livesync_log_")
        or relatif in FICHIERS_EXCLUS
        or EVAL_RAG.match(relatif) is not None
        or SESSIONS_BRUIT.match(relatif) is not None
    )


def notes(racine: Path) -> list[Path]:
    """Notes indexables du miroir apres les regles par `stat` (cf. `_gagnants`)."""
    candidats = [
        (relatif, chemin)
        for chemin in sorted(racine.rglob("*.md"))
        if indexable(relatif := chemin.relative_to(racine).as_posix())
    ]
    gardes = _gagnants(candidats)
    return [chemin for relatif, chemin in candidats if relatif in gardes]


__all__ = [
    "CAVEAT_BRUT",
    "CAVEAT_TAILLE_MAX",
    "EVAL_RAG",
    "EXCLUS",
    "FICHIERS_EXCLUS",
    "PREFIXES_FAMILLES",
    "SESSIONS_BRUIT",
    "VAULT_DEFAUT",
    "cle_famille",
    "familles_actives",
    "indexable",
    "notes",
    "repertoire_vault",
    "retenu",
]
