"""Decoupage des notes en fragments indexables.

Pourquoi ce module existe : l'ancien moteur (`mcp-obsidian-semantic`) calculait **un
vecteur par note, sur ses 4 000 premiers caracteres**. Une note de 20 000 caracteres
n'existait donc, pour la recherche, que par son premier cinquieme. C'est la cause
principale du mauvais rappel -- bien avant le choix du modele.

Strategie : suivre la structure du document (titres markdown), puis fenetrer les
sections trop longues avec recouvrement. Le recouvrement evite qu'une phrase coupee
en deux au mauvais endroit disparaisse des deux fragments.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

# ~512 tokens pour all-MiniLM-L6-v2, a ~4 caracteres par token en francais.
# Le modele tronque au-dela de 256 tokens de toute facon : viser plus large ne
# ferait que perdre du texte silencieusement.
TAILLE_FENETRE = 1000
RECOUVREMENT = 200
TAILLE_MIN = 80

_TITRE = re.compile(r"^(#{1,6})\s+(.*)$", re.MULTILINE)
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)
_CHAMP_LISTE = re.compile(r"^(tags|aliases)\s*:\s*(.*)$", re.MULTILINE | re.IGNORECASE)
_LIGNE_LIEN = re.compile(r"^\s*[-*+]?\s*\[\[[^\]]+\]\]\s*$")

# Une section dont la quasi-totalite des lignes non vides sont des wikilinks est du
# balisage de navigation, pas du contenu. Seuil volontairement haut : on ecarte les
# sections « Sources liees » / « Voir aussi », pas un paragraphe qui cite des notes.
# Une section d une seule ligne qui n est qu un wikilink compte aussi : c est le cas
# le plus frequent dans ce vault, et le seuil a 2 lignes le laissait passer.
PART_LIENS_NAVIGATION = 0.8
LIGNES_MIN_NAVIGATION = 1

# --- Nettoyage du bruit (phase D, audit corpus 2026-10-30) -------------------------
# Une seule conversation ChatGPT-Web de 32,6 Mo, a 87 % de base64 (captures d ecran
# collees), produisait 41 604 fragments. Ce bruit n a aucune valeur de recherche et
# chaque fragment coute un vecteur, une ligne BM25 et une meta. Regles :
#  - data-URI et suites base64 >= 200 caracteres (lettres ET chiffres) -> marqueur ;
#  - ligne > 2000 caracteres qui n est pas de la prose -> 300 premiers + marqueur ;
#  - conversations (`raw/`) : bloc de code / sortie d outil > 15 lignes -> 15 + marqueur.
# Une note sans aucun de ces motifs ressort INCHANGEE (meme texte, memes fragments) :
# c est le cas de toutes les fiches canoniques normales (tests/test_corpus_chunk.py).
LIGNE_MAX = 2000
LIGNE_TRONQUEE = 300
CODE_LIGNES_MAX = 15
_DATA_URI = re.compile(r"data:[\w.+-]+/[\w.+-]+(?:;[\w.+=-]+)*;base64,[A-Za-z0-9+/=_-]*")
_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{200,}={0,2}")
_CLOTURE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
MARQUE_BASE64 = "[base64 retire]"
MARQUE_DATA_URI = "[data-uri retire]"

# --- Plafond par note des conversations brutes (phase D2) --------------------------
# 194 conversations a plus de 500 fragments faisaient 42,5 % de l index. Au-dela de
# PLAFOND fragments, une conversation n est plus mieux trouvee : elle est seulement
# plus lourde. Les fiches canoniques ne sont jamais plafonnees.
PREFIXES_PLAFONNES = ("raw/assets/ConvIA/", "raw/youtube/", "raw/assets/youtube/")
PLAFOND_CONV_DEFAUT = 120
# Sections prioritaires : messages de l utilisateur (la question, le vocabulaire de la
# requete future) et titres de conclusion. Les reponses de l assistant et les sorties
# d outils sont le gros du volume et se ressemblent d un tour a l autre.
_TITRE_PRIORITAIRE = re.compile(
    r"👤|\buser\b|utilisateur|\bhuman\b|d[ée]cision|conclusion|r[ée]sum[ée]|summary|"
    r"synth[eè]se|solution|r[ée]cap|[àa] retenir|next steps|prochaines? [ée]tapes?",
    re.IGNORECASE,
)


def nettoyage_actif() -> bool:
    """`VAULT_MCP_NETTOYAGE=0` desactive le nettoyage (mesure avant/apres)."""
    return os.environ.get("VAULT_MCP_NETTOYAGE", "1") != "0"


def plafond_conversation() -> int:
    """Fragments max par conversation brute ; 0 = pas de plafond."""
    try:
        return max(0, int(os.environ.get("VAULT_MCP_MAX_FRAG_CONV", str(PLAFOND_CONV_DEFAUT))))
    except ValueError:
        return PLAFOND_CONV_DEFAUT


def _base64_ou_rien(m: re.Match[str]) -> str:
    s = m.group(0)
    # Un tiret de 200 caracteres ou un mot colle n est pas du base64 : exiger un
    # melange lettres + chiffres evite de toucher a du texte legitime.
    if any(c.isdigit() for c in s) and any(c.isalpha() for c in s):
        return MARQUE_BASE64
    return s


def _est_prose(ligne: str) -> bool:
    """Paragraphe long ecrit d une traite (garde) contre dump/JSON/minifie (tronque)."""
    n = len(ligne)
    blancs = sum(1 for c in ligne if c.isspace())
    lettres = sum(1 for c in ligne if c.isalpha())
    return blancs / n >= 0.08 and lettres / n >= 0.6


def nettoyer(corps: str, conversation: bool = False) -> str:
    """Retire le bruit non indexable. Identite si aucun motif n est present."""
    texte = _DATA_URI.sub(MARQUE_DATA_URI, corps) if "base64," in corps else corps
    texte = _BASE64.sub(_base64_ou_rien, texte)
    lignes = texte.split("\n")
    if not conversation and all(len(ligne) <= LIGNE_MAX for ligne in lignes):
        return texte
    sortie: list[str] = []
    cloture = ""  # marque d ouverture du bloc de code courant ("" = hors bloc)
    dans_bloc = omises = 0
    for ligne in lignes:
        if len(ligne) > LIGNE_MAX and not _est_prose(ligne):
            ligne = f"{ligne[:LIGNE_TRONQUEE]} [... ligne tronquee, {len(ligne)} car.]"
        if not conversation:
            sortie.append(ligne)
            continue
        m = _CLOTURE.match(ligne)
        if not cloture:
            if m:
                cloture, dans_bloc, omises = m.group(1), 0, 0
            sortie.append(ligne)
            continue
        nue = ligne.strip()
        if m and nue[0] == cloture[0] and set(nue) == {cloture[0]} and len(nue) >= len(cloture):
            if omises:
                sortie.append(f"[... {omises} lignes omises]")
            sortie.append(ligne)
            cloture = ""
            continue
        dans_bloc += 1
        if dans_bloc <= CODE_LIGNES_MAX:
            sortie.append(ligne)
        else:
            omises += 1
    if cloture and omises:
        sortie.append(f"[... {omises} lignes omises]")
    return "\n".join(sortie)


def empreinte_corps(contenu: str) -> str:
    """sha256 du corps hors frontmatter, blancs normalises : detecte les copies
    dont seul le frontmatter differe (exports ConvIA re-horodates)."""
    corps = " ".join(retirer_frontmatter(contenu).split())
    return hashlib.sha256(corps.encode("utf-8")).hexdigest()


def metadonnees(contenu: str) -> str:
    """Tags et alias du frontmatter, en une ligne de mots-cles.

    `tags: [tools, synchronization, backup, cloud]` est exactement le vocabulaire
    qu'une requete emploie : le jeter revient a ignorer l'indexation faite a la main.
    """
    entete = _FRONTMATTER.match(contenu)
    if not entete:
        return ""
    mots: list[str] = []
    for champ in _CHAMP_LISTE.finditer(entete.group(1)):
        brut = champ.group(2).strip().strip("[]")
        mots.extend(m.strip().strip("\"'") for m in brut.split(",") if m.strip())
    return " ".join(dict.fromkeys(m for m in mots if m))


def est_navigation(section: str) -> bool:
    """Vrai si la section n'est qu'une liste de liens."""
    lignes = [ligne for ligne in section.splitlines() if ligne.strip()]
    if len(lignes) < LIGNES_MIN_NAVIGATION:
        return False
    liens = sum(1 for ligne in lignes if _LIGNE_LIEN.match(ligne))
    return liens / len(lignes) >= PART_LIENS_NAVIGATION


@dataclass(frozen=True)
class Fragment:
    """Un morceau de note, pret a etre vectorise."""

    chemin: str
    rang: int
    titre: str
    texte: str


def retirer_frontmatter(contenu: str) -> str:
    return _FRONTMATTER.sub("", contenu, count=1)


def _sections(contenu: str) -> list[tuple[str, str]]:
    """Decoupe par titres markdown. Renvoie [(titre, corps)]."""
    titres = list(_TITRE.finditer(contenu))
    if not titres:
        return [("", contenu)]

    sections: list[tuple[str, str]] = []
    preambule = contenu[: titres[0].start()].strip()
    if preambule:
        sections.append(("", preambule))

    for i, m in enumerate(titres):
        fin = titres[i + 1].start() if i + 1 < len(titres) else len(contenu)
        corps = contenu[m.end() : fin].strip()
        sections.append((m.group(2).strip(), corps))
    return sections


def _fenetrer(texte: str) -> list[str]:
    """Fenetres glissantes avec recouvrement, sur une section trop longue."""
    if len(texte) <= TAILLE_FENETRE:
        return [texte]
    pas = TAILLE_FENETRE - RECOUVREMENT
    morceaux: list[str] = []
    debut = 0
    while debut < len(texte):
        morceaux.append(texte[debut : debut + TAILLE_FENETRE])
        if debut + TAILLE_FENETRE >= len(texte):
            break
        debut += pas
    return morceaux


def fragmenter(chemin: str, contenu: str) -> list[Fragment]:
    """Transforme une note en liste de fragments indexables."""
    corps = retirer_frontmatter(contenu).strip()
    if corps and nettoyage_actif():
        corps = nettoyer(corps, conversation=chemin.startswith("raw/")).strip()
    if not corps:
        return []

    fragments: list[Fragment] = []

    # Fragment d'identite : nom de la note, tags et alias declares, premieres lignes.
    # Il porte ce qu'une fiche canonique a de plus distinctif, et il est court -- donc
    # dense. Sans lui, une fiche de deux sections dont une de navigation obtenait une
    # moyenne mediocre et disparaissait du classement.
    nom = chemin.rsplit("/", 1)[-1].removesuffix(".md")
    mots_cles = metadonnees(contenu)
    # On retire les diese : le balisage de titre n apporte rien au vecteur.
    debut = " ".join(corps.replace("#", " ").split())[:400]
    identite = " ".join(part for part in (nom, mots_cles, debut) if part).strip()
    if identite:
        fragments.append(Fragment(chemin=chemin, rang=0, titre=nom, texte=identite))
    # Parallele a `fragments` : premiere fenetre d un message utilisateur / d une
    # conclusion (sert au plafond des conversations, cf. `_plafonner`).
    prioritaires: list[bool] = [False] * len(fragments)
    for titre, section in _sections(corps):
        if not section.strip():
            continue
        if est_navigation(section):
            continue
        fenetres = _fenetrer(section)
        for rang_fenetre, morceau in enumerate(fenetres):
            texte = morceau.strip()
            # On ecarte la *queue* d'un fenetrage (residu de quelques caracteres, qui
            # produirait un vecteur bruite), jamais une section courte : une note breve
            # est du contenu legitime, et la jeter la rendrait introuvable.
            if rang_fenetre > 0 and len(texte) < TAILLE_MIN:
                continue
            # Le titre est prefixe au texte vectorise : il porte du contexte que le
            # corps seul n'a pas ("Installation" sous "Docker" != sous "Nginx").
            entete = f"{titre}\n" if titre else ""
            fragments.append(
                Fragment(
                    chemin=chemin,
                    rang=len(fragments),
                    titre=titre,
                    texte=(entete + texte).strip(),
                )
            )
            prioritaires.append(rang_fenetre == 0 and bool(_TITRE_PRIORITAIRE.search(titre)))
    plafond = plafond_conversation()
    if plafond and len(fragments) > plafond and chemin.startswith(PREFIXES_PLAFONNES):
        return _plafonner(fragments, prioritaires, plafond)
    return fragments


def _echantillon(indices: list[int], k: int) -> list[int]:
    """k indices regulierement espaces (deterministe, le premier toujours inclus)."""
    n = len(indices)
    if k >= n:
        return indices
    if k <= 0:
        return []
    return [indices[(i * n) // k] for i in range(k)]


def _plafonner(fragments: list[Fragment], prioritaires: list[bool], plafond: int) -> list[Fragment]:
    """Reduit une conversation a `plafond` fragments.

    Heuristique : 1) le fragment d identite (rang 0) est toujours garde ; 2) puis la
    premiere fenetre de chaque message utilisateur et de chaque section de
    conclusion/decision -- c est la que se trouvent la question posee et sa reponse
    retenue ; s il y en a trop, echantillon regulier parmi elles ; 3) le budget
    restant est un echantillon regulier du reste (reponses, sorties d outils), pour
    couvrir toute la longueur de la conversation et pas seulement son debut.
    L ordre du document est conserve et les rangs sont renumerotes 0..n-1 :
    `(chemin, rang)` reste deterministe pour un contenu donne.
    """
    # Le rang 0 est toujours le fragment d identite (cf. `fragmenter`).
    identite = [0]
    reste = [i for i in range(len(fragments)) if i not in identite]
    budget = plafond - len(identite)
    p1 = [i for i in reste if prioritaires[i]]
    p2 = [i for i in reste if not prioritaires[i]]
    gardes = _echantillon(p1, budget)
    gardes += _echantillon(p2, budget - len(gardes))
    choisis = sorted(identite + gardes)
    return [
        Fragment(chemin=f.chemin, rang=n, titre=f.titre, texte=f.texte)
        for n, f in enumerate(fragments[i] for i in choisis)
    ]
