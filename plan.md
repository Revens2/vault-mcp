# PLAN — Incident CRITICAL Vault MCP 22/09/2026
Date: 2026-09-22 | Service: vault-mcp.service (~8Go) | Backend Python bloqué / Frontal Rust vivant / Worker activating 4h / nginx -t cassé
Pilotage: C:\projet\vault-mcp (clone local, /opt/vault-mcp = prod VPS inaccessible, C:\opt\vault-mcp = stub models uniquement) — READ-ONLY, aucun toucher prod/git dans ce plan.

## 1. Objectif technique
Restaurer liveness + mémoire bornée de vault-mcp sans perte de données : figer l'état vivant, trancher e501135/c01b1b2 vs régression f82a721, boucher la fuite mémoire Python (WAL/spool/embed/index non bornés), anti-thrash systemd, forensic auto, healthcheck E2E + watchdog, sortir index-worker de activating, réparer nginx -t, prouver par tests, livrer sur branch fix/vault-memory-liveness-20260922 + docs. Zéro action prod depuis Windows ; toute action mutante ultérieure via vps-sysadmin sur VPS.

## 2. Fichiers concernés (lire / modifier par agent principal, sauf mention read-only)
- Lire (read-only d'abord) : `vault_mcp/server.py`, `vault_mcp/convia_mcp.py`, `vault_mcp/wiki_jobs.py`, `vault_mcp/index.py`, `vault_mcp/embed.py`, `vault_mcp/store.py`, `vault_mcp/spool.py`, `vault_mcp/convia_queue.py`, `vault_mcp/telemetry.py`
- Systemd (proposer patch, appliquer via vps-sysadmin) : `deploy/systemd/*.service`, `deploy/systemd/*.timer` (vault-mcp.service, index-worker.service)
- Nginx (proposer, valider via vps-sysadmin) : `/etc/nginx/sites-available/vault-mcp` (prod), `deploy/opencode/*` si template local
- Tests : `tests/test_wiki_jobs.py`, `tests/test_convia_mcp.py`, `tests/test_index*.py` (à créer : test_memory_bounds.py, test_liveness.py)
- Pilotage (ce dossier) : `plan.md`, `progress.md`, `errors.md` — seuls fichiers modifiables dans cette mission
- Git (lecture seule ici : `git log --oneline e501135 c01b1b2 f82a721`, `git show --stat`, `git diff e501135..f82a721`) — branch cible : `fix/vault-memory-liveness-20260922`

## 3. Plan d'action pas-à-pas (13 phases atomiques)
- [ ] P01 Snapshot read-only : `systemctl show vault-mcp index-worker`, `journalctl --since -4h`, `ps -o pid,rss,etime`, `ss -tlnp`, `curl /healthz`, `sqlite3 WAL size`, `df/du spool`. Aucun restart/kill/nginx reload. Livrable: snapshot daté dans progress.md LIVE STATE.
- [ ] P02 Vérif correctifs e501135/c01b1b2 vs f82a721 : `git log --graph --oneline -20`, `git show --stat e501135 c01b1b2 f82a721`, `git diff e501135..f82a721 -- vault_mcp/`. Trancher : fix mémoire avorté ou régression réintroduite. Consigner SHA dans progress.md GIT SHA-PR.
- [ ] P03 Profilage borné (5 min max, cap RAM) : `tracemalloc` + `pytest -k memory --memray` ou `psutil` top, WAL + spool size, requêtes lentes. Timeout strict, pas de profiling en prod chargée. Livrable: MEMORY BEFORE.
- [ ] P04 Patch mémoire : borner extraction (JSON<=200Ko, sections<=50Ko, entities<=100), LRU embed, close/commit WAL systématique, streaming read_job, tmp pid+threadid. Fichiers : wiki_jobs.py, embed.py, store.py, spool.py.
- [ ] P05 Systemd anti-thrash : `MemoryMax=1G MemoryHigh=800M Restart=on-failure RestartSec=10 StartLimitIntervalSec=300 StartLimitBurst=3 OOMScoreAdjust`. Pas de `Restart=always` sans backoff. Appliqué via vps-sysadmin uniquement.
- [ ] P06 Forensic auto : script `scripts/collect-forensic.sh` (journald + coredump + `gcore` borné + `sqlite3 integrity_check` + manifest). Déclenché pre-restart, sortie `/var/log/vault-mcp/forensic-<ts>/` cap 500Mo + rotation.
- [ ] P07 Healthcheck E2E : `/healthz` (liveness) + `/readyz` (DB+WAL+spool+worker) avec timeout 2s, testés par `curl -f` et `pytest tests/test_liveness.py`. Frontal Rust doit refléter backend Python (pas de 200 masquant).
- [ ] P08 Watchdog : `vault-watchdog.timer` (toutes les 60s) + service qui curl readyz, `systemctl try-restart` si 3 échecs, alerte log. Éviter double-restart avec systemd StartLimit.
- [ ] P09 Index-worker : sortir de activating 4h : `systemctl status`, `TimeoutStartSec=120`, `Type=notify/simple` correct, idempotence claim/merge, reaper leases expirés (fix starvation 2026-09-09). Pas de kill -9 sans forensic P06.
- [ ] P10 Nginx : `nginx -t` cassé : `nginx -T`, `git diff` conf, `include` cassé/cert expiré/upstream mort. Corriger conf, `nginx -t && systemctl reload nginx` via vps-sysadmin uniquement, rollback conf versionnée.
- [ ] P11 Tests : unit (`test_wiki_jobs`, `test_convia_mcp`), nouveaux `test_memory_bounds` (payload 5Mo, 10k entities), `test_liveness` (readyz KO si WAL verrouillé), charge 100 claims. Tous verts avant PR.
- [ ] P12 Git branch `fix/vault-memory-liveness-20260922` : branch depuis main sain, commit atomiques (patch+tests+systemd+nginx+watchdog), push + PR avec SHA, CI verte. Interdit dans cette mission (plan seul) — exécution par agent principal.
- [ ] P13 Docs & clôture : runbook restart safe, post-mortem, MEMORY AFTER, màj README/CHANGELOG. Clôture seulement si critères de sortie OK + 14 questions validées.

## 4. Gating & Validation
- Commandes exactes avant validation d'étape : `python -m pytest tests/test_wiki_jobs.py tests/test_convia_mcp.py -q` (ciblé), `python -m pytest -q` (complet), `ruff check vault_mcp/ tests/` (linter), `mypy vault_mcp/` (typecheck si configuré), `nginx -t` (via vps-sysadmin), `curl -f http://127.0.0.1:<port>/readyz` (E2E).
- Critères de sortie : RSS stable <800Mo/24h, aucun OOM/restart sauvage 48h, readyz <2s p99, worker active(running) + leases sans starvation, nginx -t OK + reload OK, tests 100% verts, PR mergée avec SHA tracé, rollback testé.
- Validation finale (14 questions) : 1) snapshot P01 archivé ? 2) e501135/c01b1b2 vs f82a721 tranché avec diff cité ? 3) top allocator mémoire identifié ? 4) bornes extraction/WAL/SPOOL en place ? 5) MemoryMax+backoff systemd actifs ? 6) forensic auto déclenché et <500Mo ? 7) /healthz vs /readyz distinguent Rust/Python ? 8) watchdog restart prouvé sans flap ? 9) worker sorti de activating avec cause racine ? 10) nginx -t vert + reload sans drop ? 11) tests mémoire+liveness verts ? 12) branch fix/... poussée avec SHA-PR tracé ? 13) rollback (systemd+nginx+DB) rejoué à blanc ? 14) post-mortem + runbook à jour ?

[APPEND-ONLY BLOCK - STATE & TODO]
- [x] Étape 0 : Carto déléguée à decouverte — ÉCHEC (subagent_depth=1, nesting interdit) ; repli read-only direct justifié 1 ligne
- [x] Étape 1 : plan.md écrit à C:\projet\vault-mcp\plan.md
- [x] Étape 2 : progress.md + errors.md initialisés
