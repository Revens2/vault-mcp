# progress — refonte perf RAG

STATE B/E fait (code) | next: Phase C déploiement (writer d'abord, puis bm25_construire.py, puis lecteurs) | blocker: aucun

Fait :
- Phase A ops ; Phase D (chunk/selection/autorite) intégrée.
- Phase B code (worktree, non commité) :
  - `vault_mcp/meta_compacte.py` (nouveau) : metas en colonnes mmap `fragments.<gen>.bin`, fusion incrémentale sans décoder.
  - `vault_mcp/bm25_disque.py` (nouveau) : CSR BM25 `bm25.<gen>.bin` écrite par le writer (fusion incrémentale en 2 passes bornées), mmap côté serveurs, scores identiques au bit.
  - `vault_mcp/index.py` : lecteur sans JSON (entête meta.json + manifest.json), publication streaming (npy par blocs, meta.json par blocs), manifest après commit, purge .bin, recherche agrégée numpy, prior autorité multiplicatif (phase D, voies BM25 et froide), `amorcer_bm25`.
  - `vault_mcp/frais.py` chemins_indexes via .bin + cache par mtime ; `scripts/index_worker.py` set de chemins + `retenu()` ; `scripts/reindex.py` passe les textes (BM25 au full) ; `scripts/bm25_construire.py` (amorçage).
  - Tests : `tests/test_index_compact.py` (rollback, repli JSON, crash manifeste, parité 50k, parité BM25 après incrémental, amorçage). pytest : 743 passed, 20 failed (oauth_rotation, préexistants).

Décisions : meta.json reste point de commit, complet, même format (écrit en flux) ; autorité = entête meta.json (manifest cru seulement si même génération) ; signature = mtime meta.json ; pas de float16 (ancien code ferait une copie float32 1 Go par requête) ; tf BM25 uint16.

Déploiement (phase C) : 1) code complet (writer+lecteurs, un seul paquet) avec worker arrêté ; 2) laisser publier un lot (crée .bin/manifest, sans bm25) ; 3) `scripts/bm25_construire.py` (~10 min, verrou writers) ; 4) redémarrer 8787 puis 8811 ; vérifier RSS. Rollback : tarball ; ancien code relit tout (testé) ; orphelins fragments.*.bin/bm25.*.bin/manifest.json à supprimer à la main.
Bench : .bench-tmp/bench.sh (WSL) — voir rapport.
