# PLAN — Refonte perf RAG vault-mcp (2026-10-30) — CRITICAL

Worktree : `C:\projet\vault-mcp-wt-perf` (branche `perf/rag-refonte-20261030`, base origin/main + snapshot prod non commité).
Rollback code : `C:/Users/Juliann/AppData/Local/Temp/vmcp-prod/vmcp-src.tgz` (= /opt/vault-mcp sources au 2026-10-30 11:07) et `/tmp/vmcp-src.tgz` sur vps-etude.
Ébauche existante : `C:\projet\vault-mcp-wt-memoire\vault_mcp\meta_compacte.py` (metas en colonnes mmap, projection par génération, meta.json reste point de commit).

## Constat (mesuré 2026-10-30)
- 4 vCPU / 24 G / swap 12 G disque à 7,5 G, PSI cpu 45 %, IO full 10 %.
- Index 669k fragments / 25,5k notes ; meta.json 279 Mo JSON chargé en objets Python par 8787 (vault-mcp), 8811 (vault-ro, contexte), worker, vault-frais (toutes les 60 s).
- Worker : réécrit 1 Go vecteurs + 279 Mo JSON par lot → pics 5-8 G, OOM réconciliation ; vault-mcp ~30 OOM/nuit.
- 8811 (vault-ro des agents) : 2,4 G en swap, figé (fautes de page sous GIL), timeouts.
- rag-v2-qwen-backfill : 25 % CPU 24/7, embedded=0 (EmbedError). V2 backend → port 8830 mort.
- Embedding all-MiniLM-L6-v2 (anglais) sur vault FR : qualité sémantique limitée.

## Critères d'acceptation
1. Aucun OOM kernel/cgroup sur unités RAG sur 24 h ; NRestarts vault-mcp stable.
2. RSS anonyme : 8787 et 8811 < 1,5 G chacun ; worker < 1,5 G pour un lot ; swap total < 3 G.
3. search_vault via vault-ro p95 < 2 s ; context_status < 1 s.
4. PSI cpu some avg300 < 20 % hors full reindex.
5. Pertinence : jeu de requêtes de référence au moins aussi bon qu'avant (top-5).
6. Tests pytest verts.

## Phases
A. Soulagement ops immédiat (réversible, drop-ins 99-*) : stop backfill Qwen en échec ; vault-frais 60 s → 5 min ; rate-limit du .path worker ; V2 backend off pour 8811 ; zram ; protéger 8811 du swap après réduction RAM. Interdit : MemoryHigh.
B. Code : metas compactes mmap (meta_compacte) lues par serveurs/worker/frais ; publication incrémentale sans réécrire tout ; BM25 non reconstruit de zéro à chaque génération ou rechargé paresseusement ; vault-frais sans parse JSON. Tests + bench local.
C. Déploiement B (backup, une unité à la fois, vérif mémoire/latence, rollback tarball).
D. Qualité : selon audit corpus (doublons ConvIA, chunking, modèle multilingue) ; mesure avant/après.
E. Vérif 24 h + doc Vault (signaler à l'utilisateur, Vault RO).
