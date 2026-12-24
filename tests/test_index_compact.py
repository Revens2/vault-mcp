"""Refonte perf 2026-10-30 : metas mappees, manifeste, BM25 disque, recherche numpy.

Trois garanties :
  - COMPATIBILITE ROLLBACK : tout index publie par le nouveau code reste lisible par
    l'ancien lecteur (meta.json complet, memes champs, vecteurs .npy float32) ;
  - LECTURE SANS JSON : le nouveau lecteur mappe `fragments.<gen>.bin` et retombe sur
    meta.json quand la generation a ete publiee par l'ancien writer ;
  - PARITE : recherche vectorielle, BM25 et classement identiques a l'ancien code sur
    un index synthetique de 50k fragments, y compris apres publication incrementale.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import numpy as np
import pytest

import vault_mcp.index as I
from vault_mcp.bm25_disque import Bm25Disque, nom_bm25
from vault_mcp.embed import DIMENSIONS
from vault_mcp.index import (
    FICHIER_MANIFESTE,
    FICHIER_META,
    Index,
    MetaFragment,
    chemins_publies,
    designation,
    sauvegarder,
)
from vault_mcp.lexical import IndexBM25
from vault_mcp.meta_compacte import MetasCompactes, nom_fragments
from vault_mcp.selection import indexable

MOTS = [f"mot{i}" for i in range(3000)] + ["ora-01555", "nginx", "été", "docker", "vps"]


def _texte(alea: random.Random, n: int) -> str:
    # Distribution a queue lourde : quelques mots tres frequents, beaucoup de rares.
    return " ".join(MOTS[min(int(alea.paretovariate(0.8)) - 1, len(MOTS) - 1)]
                    if alea.random() < 0.7 else alea.choice(MOTS) for _ in range(n))


def synthetique(
    fragments: int, graine: int = 7, par_note: int = 5
) -> tuple[np.ndarray, list[MetaFragment], list[str]]:
    alea = random.Random(graine)
    rng = np.random.default_rng(graine)
    metas: list[MetaFragment] = []
    textes: list[str] = []
    k = 0
    while len(metas) < fragments:
        dossier = ".trash/" if k % 97 == 0 else f"dossier{k % 23}/"
        chemin = f"{dossier}note é {k}.md"
        for rang in range(min(alea.randint(1, 2 * par_note), fragments - len(metas))):
            texte = _texte(alea, alea.randint(5, 60))
            metas.append(MetaFragment(chemin, rang, f"Titre {k % 500}", texte[:240]))
            textes.append(texte)
        k += 1
    vecteurs = rng.standard_normal((len(metas), DIMENSIONS)).astype(np.float32)
    vecteurs /= np.linalg.norm(vecteurs, axis=1, keepdims=True)
    return vecteurs, metas, textes


# ------------------------------------------------------------ references (ancien code)


def _ancien_lecteur(repertoire: Path) -> tuple[np.ndarray, list[MetaFragment], dict]:
    """Copie de `Index._charger` d'avant la refonte : ce que lit un rollback."""
    document = json.loads((repertoire / FICHIER_META).read_text(encoding="utf-8"))
    vecteurs = np.load(repertoire / document["vecteurs"], mmap_mode="r")
    backlinks = json.loads((repertoire / document["backlinks"]).read_text(encoding="utf-8"))
    metas = [MetaFragment(**m) for m in document["fragments"]]
    assert set(document) == {"generation", "vecteurs", "backlinks", "fragments"}
    assert vecteurs.dtype == np.float32 and vecteurs.shape == (len(metas), DIMENSIONS)
    return vecteurs, metas, backlinks


def _ancien_vectoriel(vecteurs, metas, q, limit, mix=False):
    par_note: dict[str, list[int]] = {}
    for ligne, meta in enumerate(metas):
        par_note.setdefault(meta.chemin, []).append(ligne)
    scores = np.asarray(vecteurs, dtype=np.float32) @ q
    classement = []
    for chemin, lignes in par_note.items():
        if not indexable(chemin):
            continue
        valeurs = scores[lignes]
        meilleur = int(np.argmax(valeurs))
        note = (0.5 * float(valeurs[meilleur]) + 0.5 * float(valeurs.mean())
                if mix else float(valeurs.mean()))
        classement.append((note, chemin, int(lignes[meilleur])))
    classement.sort(key=lambda t: -t[0])
    return [(c, ligne) for _, c, ligne in classement[:limit]]


def _ancien_bm25_classement(index_bm25, metas, requete, limit):
    scores = index_bm25.scores(requete)
    touches = np.nonzero(scores)[0]
    meilleur: dict[str, int] = {}
    for i in touches[np.argsort(-scores[touches], kind="stable")]:
        chemin = metas[int(i)].chemin
        if chemin in meilleur or not indexable(chemin):
            continue
        meilleur[chemin] = int(i)
        if len(meilleur) >= limit:
            break
    return list(meilleur.items())


def _bm25_ref(metas, textes):
    return IndexBM25.construire([f"{m.chemin} {m.titre} {t}" for m, t in zip(metas, textes)])


# ----------------------------------------------------------------------- fixtures


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VAULT_MCP_POIDS_FRAIS", "0")
    rng = np.random.default_rng(99)

    def vectoriser(textes):
        v = rng.standard_normal((len(textes), DIMENSIONS)).astype(np.float32)
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    monkeypatch.setattr(I, "vectoriser", vectoriser)
    requetes: dict[str, np.ndarray] = {}

    def vectoriser_un(texte):
        if texte not in requetes:
            requetes[texte] = vectoriser([texte])[0]
        return requetes[texte]

    monkeypatch.setattr(I, "vectoriser_un", vectoriser_un)
    return vectoriser_un


# ------------------------------------------------------------------- compatibilite


def test_publication_lisible_par_ancien_et_nouveau_lecteur(tmp_path: Path, stubs) -> None:
    vecteurs, metas, textes = synthetique(2000)
    sauvegarder(tmp_path, vecteurs, metas, {"Cible": ["a.md"]}, textes=textes)
    index = Index(tmp_path)
    index.reindexer_notes({
        metas[0].chemin: "# Neuf\nnginx et docker [[Cible]]\n\n## Deux\nora-01555",
        "nouvelle/note.md": "# Nouvelle\ncontenu frais [[Autre]]",
        metas[-1].chemin: None,
    })

    v_anc, m_anc, b_anc = _ancien_lecteur(tmp_path)
    relu = Index(tmp_path)
    m_neuf = list(relu.metas)
    assert m_neuf == m_anc
    assert np.array_equal(np.asarray(relu.vecteurs), np.asarray(v_anc))
    assert relu.backlinks == b_anc
    assert "nouvelle/note.md" in relu.fragments_par_note
    assert metas[-1].chemin not in relu.fragments_par_note
    # Le nouveau lecteur n'a PAS parse meta.json : sa vue vient du .bin mappe.
    generation = relu._courant().generation
    assert (tmp_path / nom_fragments(generation)).exists()
    assert (tmp_path / nom_bm25(generation)).exists()
    assert relu._courant().bm25 is not None
    manifeste = json.loads((tmp_path / FICHIER_MANIFESTE).read_text(encoding="utf-8"))
    assert manifeste["generation"] == generation
    assert manifeste["fragments"] == len(m_anc)
    # Une seule generation sur disque apres purge.
    assert len(list(tmp_path.glob("fragments.*.bin"))) == 1
    assert len(list(tmp_path.glob("bm25.*.bin"))) == 1
    assert not list(tmp_path.glob("*.tmp.*"))
    assert sorted(chemins_publies(tmp_path)) == sorted({m.chemin for m in m_anc})


def test_generation_de_l_ancien_writer_relue_par_json(tmp_path: Path) -> None:
    """Rollback du writer seul : meta.json neuf, sans .bin ni manifeste a jour."""
    vecteurs, metas, _ = synthetique(300)
    sauvegarder(tmp_path, vecteurs, metas, {})
    ancien_manifeste = (tmp_path / FICHIER_MANIFESTE).read_text(encoding="utf-8")
    index = Index(tmp_path)
    assert len(index.metas) == 300

    # Ce que publie l'ancien code : vecteurs + backlinks + meta.json complet.
    generation = int(json.loads(ancien_manifeste)["generation"]) + 5
    np.save(tmp_path / f"vectors.{generation}.npy", vecteurs[:100])
    (tmp_path / f"backlinks.{generation}.json").write_text("{}", encoding="utf-8")
    (tmp_path / FICHIER_META).write_text(json.dumps({
        "generation": generation,
        "vecteurs": f"vectors.{generation}.npy",
        "backlinks": f"backlinks.{generation}.json",
        "fragments": [m.__dict__ for m in metas[:100]],
    }, ensure_ascii=False), encoding="utf-8")

    assert designation(tmp_path)["generation"] == generation  # manifeste perime ignore
    assert chemins_publies(tmp_path) is None
    assert list(index.metas) == metas[:100]
    assert index._courant().generation == generation
    assert index._courant().bm25 is None


def test_crash_entre_commit_et_manifeste(tmp_path: Path, stubs, monkeypatch) -> None:
    vecteurs, metas, textes = synthetique(200)
    sauvegarder(tmp_path, vecteurs, metas, {}, textes=textes)
    index = Index(tmp_path)

    def echouer(*_a, **_k):
        raise OSError("disque plein simule")

    monkeypatch.setattr(I, "_ecrire_manifeste", echouer)
    index.reindexer_notes({"z.md": "# Z\nzeta"})
    monkeypatch.undo()
    relu = Index(tmp_path)
    assert "z.md" in relu.fragments_par_note
    assert relu._courant().generation == designation(tmp_path)["generation"]
    assert relu._courant().bm25 is not None


def test_fragments_bin_tronque_retombe_sur_json(tmp_path: Path) -> None:
    vecteurs, metas, _ = synthetique(50)
    sauvegarder(tmp_path, vecteurs, metas, {})
    generation = designation(tmp_path)["generation"]
    fichier = tmp_path / nom_fragments(generation)
    fichier.write_bytes(fichier.read_bytes()[:-10])
    assert list(Index(tmp_path).metas) == metas


def test_metas_compactes_fusion_preserve_l_ordre(tmp_path: Path) -> None:
    _, metas, _ = synthetique(500)
    compactes = MetasCompactes.depuis_fragments(metas)
    retires = {metas[0].chemin, metas[250].chemin}
    garde = compactes.lignes_hors(retires)
    nouvelles = [MetaFragment("x/neuf.md", 0, "Titre 1", "apercu é"),
                 MetaFragment("x/neuf.md", 1, "Autre", "")]
    compactes.ecrire_fusion(tmp_path / "f.bin", 3, garde, nouvelles)
    relu = MetasCompactes.ouvrir(tmp_path / "f.bin", 3)
    attendu = [m for m in metas if m.chemin not in retires] + nouvelles
    assert list(relu) == attendu
    assert relu.chemins == list(dict.fromkeys(m.chemin for m in attendu))
    attendu_par_note: dict[str, list[int]] = {}
    for i, m in enumerate(attendu):
        attendu_par_note.setdefault(m.chemin, []).append(i)
    assert {c: v.tolist() for c, v in relu.par_note().items()} == attendu_par_note


# ------------------------------------------------------------------------- parite


REQUETES = ["mot1 mot2 nginx", "ora-01555", "docker vps mot250", "été mot7 mot2999",
            "mot0", "mot42 mot43 mot44 mot45", "inexistant"]


def test_parite_recherche_50k(tmp_path: Path, stubs) -> None:
    vecteurs, metas, textes = synthetique(50_000)
    sauvegarder(tmp_path, vecteurs, metas, {}, textes=textes)
    index = Index(tmp_path)
    instantane = index._courant()
    assert isinstance(instantane.bm25, Bm25Disque)
    ref = _bm25_ref(metas, textes)

    for requete in REQUETES:
        q = stubs(requete)
        # Vectoriel (moyenne) et vecteur du mode hybride (mix).
        attendu = _ancien_vectoriel(vecteurs, metas, q, 10)
        obtenu = index.recherche_vectorielle(requete, 10)
        assert [r.chemin for r in obtenu] == [c for c, _ in attendu]
        assert [r.apercu for r in obtenu] == [metas[ligne].apercu for _, ligne in attendu]
        ordre, _, meilleures = index._classement_vecteur(instantane, q, mix=True)
        assert [(instantane.metas.chemins[k], int(meilleures[k])) for k in ordre[:150]] == (
            _ancien_vectoriel(vecteurs, metas, q, 150, mix=True)
        )
        # BM25 : scores identiques AU BIT, classement identique.
        assert np.array_equal(instantane.bm25.scores(requete), ref.scores(requete))
        assert Index._classement_bm25_disque(instantane.bm25, requete, instantane, 150) == (
            _ancien_bm25_classement(ref, metas, requete, 150)
        )


def test_parite_bm25_apres_publication_incrementale(tmp_path: Path, stubs) -> None:
    vecteurs, metas, textes = synthetique(20_000, graine=3)
    sauvegarder(tmp_path, vecteurs, metas, {}, textes=textes)
    index = Index(tmp_path)
    alea = random.Random(5)
    chemins = sorted({m.chemin for m in metas})
    modifies = alea.sample(chemins, 5)
    changements: dict[str, str | None] = {
        c: f"# Neuf {c}\n{_texte(alea, 80)} motinedit\n\n## B\n{_texte(alea, 30)}"
        for c in modifies[:4]
    }
    changements[modifies[4]] = None
    changements["neuve/x.md"] = "# X\nmotinedit ora-01555 nouveau-mot-jamais-vu"
    index.reindexer_notes(changements)

    relu = Index(tmp_path)
    instantane = relu._courant()
    assert isinstance(instantane.bm25, Bm25Disque)
    # Reference : BM25 reconstruit de zero sur l'etat publie.
    from vault_mcp.chunk import fragmenter

    gardes = [(m, t) for m, t in zip(metas, textes) if m.chemin not in changements]
    nouveaux = [
        (MetaFragment(f.chemin, f.rang, f.titre, ""), f.texte)
        for c, contenu in changements.items() if contenu is not None
        for f in fragmenter(c, contenu)
    ]
    ref_metas = [m for m, _ in gardes] + [m for m, _ in nouveaux]
    ref = _bm25_ref(ref_metas, [t for _, t in gardes] + [t for _, t in nouveaux])
    assert [(m.chemin, m.rang) for m in relu.metas] == [(m.chemin, m.rang) for m in ref_metas]
    for requete in [*REQUETES, "motinedit", "nouveau-mot-jamais-vu"]:
        assert np.array_equal(instantane.bm25.scores(requete), ref.scores(requete)), requete
    hybride = relu.recherche_hybride("nouveau-mot-jamais-vu", 5)
    # Seule note portant ce mot : 1re du BM25 disque, donc dans le top hybride.
    assert "neuve/x.md" in [r.chemin for r in hybride]
    assert Index._classement_bm25_disque(
        instantane.bm25, "nouveau-mot-jamais-vu", instantane, 5
    )[0][0] == "neuve/x.md"


def test_amorcage_bm25_depuis_le_miroir(tmp_path: Path, monkeypatch) -> None:
    miroir = tmp_path / "miroir"
    index_dir = tmp_path / "index"
    (miroir / "a").mkdir(parents=True)
    contenus = {"a/un.md": "# Un\nnginx docker\n\n## Deux\nora-01555 vps", "a/deux.md": "# D\nvps"}
    from vault_mcp.chunk import fragmenter

    metas, textes = [], []
    for chemin, contenu in contenus.items():
        (miroir / chemin).write_text(contenu, encoding="utf-8")
        for f in fragmenter(chemin, contenu):
            metas.append(MetaFragment(f.chemin, f.rang, f.titre, f.texte[:240].replace("\n", " ")))
            textes.append(f.texte)
    vecteurs = np.zeros((len(metas), DIMENSIONS), dtype=np.float32)
    sauvegarder(index_dir, vecteurs, metas, {})  # sans textes : pas de BM25 disque
    assert Index(index_dir)._courant().bm25 is None
    monkeypatch.setenv("VAULT_MCP_VAULT", str(miroir))
    assert I.amorcer_bm25(index_dir)["etat"] == "ecrit"
    assert I.amorcer_bm25(index_dir)["etat"] == "deja_present"
    bm25 = Index(index_dir)._courant().bm25
    assert bm25 is not None
    ref = _bm25_ref(metas, textes)
    assert np.array_equal(bm25.scores("ora-01555 vps"), ref.scores("ora-01555 vps"))
