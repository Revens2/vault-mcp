"""File d'attente durable des conversations à analyser.

Pourquoi une base et pas un simple parcours de répertoire à la volée : l'analyse est
faite par une tâche externe qui n'a aucune mémoire d'un run à l'autre et qui peut
mourir au milieu d'un lot. L'état « cette conversation attend une analyse » doit
survivre à ça, et à un redémarrage du serveur MCP.

L'événement est matérialisé dès que la conversation devient éligible — capturée,
arrivée dans le miroir, sanitization A terminée, pas d'analyse pour son hash courant.
Le schéma porte déjà `event_id`, `sequence`, `created_at`, `source_path`,
`source_hash` et `status` : brancher un vrai webhook plus tard consiste à lire la
table après `sequence`, sans rien refondre. Aujourd'hui le consommateur interroge
(polling), parce qu'une tâche ChatGPT native ne peut pas être réveillée par un MCP.

Identité logique d'une analyse : (source_path, source_sha256, analysis_version).
Même identité → jamais retraité. Source modifiée → nouveau hash → nouvel événement.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

ANALYSIS_VERSION = "convia-analysis-v1"

RAW_ROOT = Path(os.environ.get("CONVIA_RAW_ROOT", "/srv/vault-mirror/raw/assets/ConvIA"))
ANALYSIS_SUBPATH = "raw/assets/ConvIA-Analysis"
DB_PATH = Path(os.environ.get("CONVIA_QUEUE_DB", "/var/lib/vault-mcp/convia.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_analysis (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT    NOT NULL,
    source_path  TEXT    NOT NULL,
    source_hash  TEXT    NOT NULL,
    source_agent TEXT    NOT NULL,
    session_id   TEXT    NOT NULL DEFAULT '',
    title        TEXT    NOT NULL DEFAULT '',
    updated_at   TEXT    NOT NULL DEFAULT '',
    size_bytes   INTEGER NOT NULL DEFAULT 0,
    version      TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'pending',
    analysed_at  TEXT,
    analysis_path TEXT,
    blocked_reason TEXT NOT NULL DEFAULT '',
    blocked_at   TEXT,
    UNIQUE (source_path, source_hash, version)
);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_analysis (status, event_id);

CREATE TABLE IF NOT EXISTS blocked_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT    NOT NULL,
    source_path TEXT    NOT NULL,
    source_hash TEXT    NOT NULL,
    action      TEXT    NOT NULL,
    reason      TEXT    NOT NULL DEFAULT '',
    actor       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_blocked_events_path ON blocked_events (source_path, id);

CREATE TABLE IF NOT EXISTS scan_state (
    cle    TEXT PRIMARY KEY,
    valeur TEXT NOT NULL
);

-- Triage anti-bruit (2026-10-10, append-only) : journal des skips/undo.
-- Table creee par le meme executescript idempotent que le reste du schema :
-- les bases existantes sont migrees au premier connect(), sans reprise manuelle.
CREATE TABLE IF NOT EXISTS triage_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT    NOT NULL,
    source_path TEXT    NOT NULL,
    source_hash TEXT    NOT NULL,
    action      TEXT    NOT NULL,
    reason      TEXT    NOT NULL DEFAULT '',
    classifier_version TEXT NOT NULL DEFAULT '',
    actor       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_triage_events_path ON triage_events (source_path, id);
"""


class QueueError(RuntimeError):
    pass


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    # WAL : le scanner écrit pendant que les outils MCP lisent, sans se bloquer.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    _migrate_blocked_columns(conn)
    return conn


def _migrate_blocked_columns(conn: sqlite3.Connection) -> None:
    """Bases créées avant le statut `blocked` : ajoute les colonnes manquantes.

    SQLite n'a pas de `ADD COLUMN IF NOT EXISTS` sur les vieilles versions :
    on inspecte le schéma, on n'ajoute que l'absent. Idempotent.
    """
    have = {row["name"] for row in conn.execute("PRAGMA table_info(pending_analysis)")}
    if "blocked_reason" not in have:
        conn.execute("ALTER TABLE pending_analysis ADD COLUMN blocked_reason TEXT"
                     " NOT NULL DEFAULT ''")
    if "blocked_at" not in have:
        conn.execute("ALTER TABLE pending_analysis ADD COLUMN blocked_at TEXT")
    conn.commit()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def _frontmatter_fields(path: Path) -> dict[str, str]:
    """Champs utiles du frontmatter, lus sans YAML.

    Volontairement naïf et borné aux 8 premiers Ko : le corpus est une entrée hostile
    (adr/0008) et un parseur YAML complet dessus est une surface d'attaque gratuite
    pour trois chaînes de caractères.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(8192)
    except OSError:
        return {}
    match = _FRONT.match(head)
    if not match:
        return {}
    out: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if line.startswith((" ", "-", "\t")) or ":" not in line:
            continue
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip().strip("'\"")
    return out


@dataclass
class PendingItem:
    event_id: int
    source_path: str
    source_agent: str
    session_id: str
    title: str
    updated_at: str
    source_hash: str
    size_bytes: int

    def as_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "path": self.source_path,
            "source": self.source_agent,
            "session_id": self.session_id,
            "title": self.title,
            "updated_at": self.updated_at,
            "hash": self.source_hash,
            "size_bytes": self.size_bytes,
        }


def _relative(path: Path) -> str:
    """Chemin tel que le Vault le nomme, pas le chemin disque du miroir."""
    try:
        return "raw/assets/ConvIA/" + str(path.relative_to(RAW_ROOT)).replace(os.sep, "/")
    except ValueError:
        return str(path)


def _is_conversation(path: Path) -> bool:
    """Vrai pour `raw/assets/ConvIA/<source>/<fichier>.md`.

    Un `.md` pose directement a la racine ConvIA n'est PAS une conversation :
    l'interpreter comme un provider créerait une source fantome (agent = nom du
    dossier racine, ex. « ConvIA » — incident canary E2E du 2026-09-07, file
    d'analyse polluée). L'invariant minimal — le chemin relatif doit contenir au
    moins `<source>/<fichier>` — suffit et reste extensible : n'importe quel
    nouveau dossier source est accepté sans liste fermée de providers.
    `_attachments/` (joints recopiés a cote des conversations) n'est pas non
    plus une conversation.
    """
    if "_attachments" in path.parts:
        return False
    try:
        return len(path.relative_to(RAW_ROOT).parts) >= 2
    except ValueError:
        return False


SUPERSEDED = "superseded"
BLOCKED = "blocked"
MISSING = "missing"

# Triage anti-bruit (2026-10-10) : statut DISTINCT, jamais `blocked`/`superseded`.
# Une ligne `analysis_skipped` est exclue de `list_pending`/`pending_count` (filtre
# `status = 'pending'`), ignoree par le scan et la reconciliation (seules les
# lignes `pending`/`missing` bougent), et ne redevient `pending` que via
# `triage_undo` (reversible, audite) ou par une NOUVELLE version source
# (nouveau hash -> nouvelle ligne `pending`). La source n'est jamais touchee,
# aucune ligne n'est supprimee.
SKIPPED = "analysis_skipped"
TRIAGE_ACTIONS = ("skipped", "requeued")

# Motifs de blocage : le consommateur ChatGPT ne peut définitivement pas
# lire/analyser la conversation (refus plateforme répété, lecture impossible).
# `blocked` est DURABLE : ni le scan ni une relecture ne le retire — seule une
# requeue admin (`requeue_blocked`) ou une NOUVELLE version de la source
# (nouveau hash → nouvelle ligne `pending`) remet l'unité en file. La ligne
# n'est jamais supprimée, la source jamais touchée.
BLOCKED_ACTIONS = ("blocked", "requeued", "missing", "reappeared")


def _supersede(conn: sqlite3.Connection, source_path: str, keep_hash: str) -> int:
    """Retire de la file les versions antérieures d'une conversation.

    Une conversation vivante change de hash à chaque capture : sans ce retrait,
    chaque ancienne version restait `pending` pour toujours, en TÊTE de file (ordre
    `event_id ASC`). Mesuré le 2026-09-12 : 396 lignes pending sur 908 portaient un
    hash que plus aucun fichier n'a, dont 41 des 50 premières servies par
    `list_pending(50)`. Un run dépensait alors son budget sur des versions mortes.
    La ligne est conservée (statut `superseded`), jamais supprimée.
    """
    cur = conn.execute(
        "UPDATE pending_analysis SET status = ? WHERE source_path = ? AND source_hash != ?"
        " AND version = ? AND status IN ('pending', 'missing')",
        (SUPERSEDED, source_path, keep_hash, ANALYSIS_VERSION),
    )
    return cur.rowcount or 0


def supersede_older_versions() -> int:
    """Rattrapage des files existantes : garde la seule version la plus récente."""
    conn = connect()
    try:
        cur = conn.execute(
            "UPDATE pending_analysis SET status = ? WHERE status = 'pending' AND version = ?"
            " AND EXISTS (SELECT 1 FROM pending_analysis n WHERE"
            " n.source_path = pending_analysis.source_path AND n.version = pending_analysis.version"
            " AND n.event_id > pending_analysis.event_id AND n.status != 'superseded')",
            (SUPERSEDED, ANALYSIS_VERSION),
        )
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def scan(limit: int = 0) -> dict[str, int]:
    """Réconcilie la file avec l'état du miroir. Idempotent.

    Ne calcule un hash que pour un fichier dont la taille ou le mtime a bougé depuis
    le dernier passage : sur 639 conversations, tout hacher à chaque tour coûterait
    plusieurs secondes pour aucune information nouvelle.
    """
    stats = {"vus": 0, "nouveaux": 0, "modifies": 0, "inchanges": 0,
             "reprises": 0, "mal_places": 0, "remplacees": 0,
             "manquantes": 0, "reparues": 0}
    if not RAW_ROOT.is_dir():
        return stats
    stats["reprises"] = reconcile_lost_analyses()
    stats["remplacees"] = supersede_older_versions()

    conn = connect()
    try:
        # ASC : la dernière ligne vue pour un chemin (la plus récente) gagne. En DESC,
        # c'était la plus ANCIENNE qui restait dans le dict, et un fichier modifié deux
        # fois était redéclaré « modifié » à chaque passage.
        known: dict[str, tuple[str, str]] = {
            row["source_path"]: (row["source_hash"], row["status"])
            for row in conn.execute(
                "SELECT source_path, source_hash, status FROM pending_analysis"
                " WHERE version = ? ORDER BY event_id ASC",
                (ANALYSIS_VERSION,),
            )
        }
        seen_paths: set[str] = set()
        for path in sorted(RAW_ROOT.rglob("*.md")):
            # Layout valide : <source>/<fichier>.md. Un .md a la racine ConvIA
            # ou sous _attachments/ est ignore (jamais en file, jamais en
            # source) ; les racines sont comptees pour observabilite.
            if not _is_conversation(path):
                if "_attachments" not in path.parts:
                    stats["mal_places"] += 1
                continue
            stats["vus"] += 1
            rel = _relative(path)
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            digest = sha256_of(path)
            previous = known.get(rel)
            if previous and previous[0] == digest:
                if previous[1] == SUPERSEDED:
                    # Revision disque COURANTE masquee : `mark_done` d'une version
                    # anterieure l'a passee `superseded` (`_supersede` vise tout hash
                    # different du hash analyse). Mesure 2026-10-09 : 59 revisions
                    # dont 10 avec croissance reelle, invisibles pour `list_pending`.
                    # Elle redevient la seule `pending` du chemin.
                    conn.execute(
                        "UPDATE pending_analysis SET status = 'pending' WHERE source_path = ?"
                        " AND source_hash = ? AND version = ? AND status = ?",
                        (rel, digest, ANALYSIS_VERSION, SUPERSEDED),
                    )
                    _supersede(conn, rel, digest)
                    stats["revelees"] = stats.get("revelees", 0) + 1
                    continue
                # Triage : une revision `analysis_skipped` au hash courant reste
                # skippee (comptee inchangee) ; seul un NOUVEAU hash recree du
                # `pending` plus bas. Ni `_supersede` ni la remontee ci-dessus
                # ne touchent aux lignes skippees.
                stats["inchanges"] += 1
                continue
            fields = _frontmatter_fields(path)
            agent = fields.get("source") or path.parent.name
            conn.execute(
                "INSERT OR IGNORE INTO pending_analysis"
                " (created_at, source_path, source_hash, source_agent, session_id,"
                "  title, updated_at, size_bytes, version, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,'pending')",
                (
                    _now(), rel, digest, agent, fields.get("session_id", ""),
                    fields.get("title", ""), fields.get("updated_at", ""),
                    size, ANALYSIS_VERSION,
                ),
            )
            # Retour a une version deja connue (A -> B -> A) : la ligne existe, retiree
            # quand B est arrivee. La remettre en file, sinon plus rien n'est servi.
            # Seulement `superseded` : une version `blocked` ne ressuscite jamais
            # seule — il faut une requeue admin explicite, ou une nouvelle version.
            conn.execute(
                "UPDATE pending_analysis SET status = 'pending' WHERE source_path = ?"
                " AND source_hash = ? AND version = ? AND status = ?",
                (rel, digest, ANALYSIS_VERSION, SUPERSEDED),
            )
            stats["remplacees"] += _supersede(conn, rel, digest)
            stats["modifies" if previous else "nouveaux"] += 1
            if limit and (stats["nouveaux"] + stats["modifies"]) >= limit:
                break
        divergent = _reconcile_missing(conn, seen_paths, completude_totale=not (
            limit and (stats["nouveaux"] + stats["modifies"]) >= limit))
        stats["manquantes"] += divergent["manquantes"]
        stats["reparues"] += divergent["reparues"]
        conn.execute(
            "INSERT INTO scan_state (cle, valeur) VALUES ('last_scan', ?)"
            " ON CONFLICT(cle) DO UPDATE SET valeur = excluded.valeur",
            (_now(),),
        )
        conn.commit()
    finally:
        conn.close()
    return stats


MIRROR_ROOT = Path(os.environ.get("CONVIA_MIRROR_ROOT", "/srv/vault-mirror"))
# Un depot accepte par le spool n est pas encore une note sur le Drive. Le pousseur
# est fiable mais pas infaillible, et une intention peut finir en echec longtemps
# apres. Au-dela de ce delai, une analyse annoncee ecrite mais introuvable dans le
# miroir est consideree perdue et la conversation repart en file. Large a dessein :
# Drive puis miroir prennent deja jusqu a 30 min, et un reindex en cours peut
# retarder le pousseur de plusieurs heures.
RECONCILE_AFTER_S = 24 * 3600


def reconcile_lost_analyses() -> int:
    """Remet en file les analyses marquees ecrites mais absentes du miroir.

    Sans ce filet, un echec du spool laisserait une conversation `done` sans note :
    silencieusement jamais analysee, et invisible dans le backlog.
    """
    conn = connect()
    remises = 0
    try:
        limite = datetime.now(UTC).timestamp() - RECONCILE_AFTER_S
        for row in conn.execute(
            "SELECT event_id, analysis_path, analysed_at FROM pending_analysis"
            " WHERE status = 'done' AND analysis_path IS NOT NULL"
        ):
            try:
                ecrit_a = datetime.strptime(
                    row["analysed_at"], "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=UTC).timestamp()
            except (TypeError, ValueError):
                continue
            if ecrit_a > limite:
                continue
            if (MIRROR_ROOT / row["analysis_path"]).is_file():
                continue
            cur = conn.execute(
                "UPDATE pending_analysis SET status = 'pending', analysed_at = NULL,"
                " analysis_path = NULL WHERE event_id = ? AND status = 'done'",
                (row["event_id"],),
            )
            remises += cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return remises


def _reconcile_missing(conn: sqlite3.Connection, seen_paths: set[str],
                       completude_totale: bool = True) -> dict[str, int]:
    """Parque les `pending` dont la source a disparu du miroir, sans rien perdre.

    Cause racine du backlog bloque (mesure le 2026-09-14) : une ligne `pending`
    dont le `source_path` n'existe plus sur disque restait `pending` pour
    toujours — `scan` ne la touchait pas (`_supersede` ne visait qu'un chemin
    present avec un nouveau hash) — et squattait la TETE de file (ordre
    `event_id ASC`), rendant `list_pending` + `read_for_analysis` inoperants
    sur les unites servies en premier.

    Statut `missing` : exclu de `list_pending` / `pending_count` (qui filtrent
    `status = 'pending'`), ligne conservee, transition auditee dans
    `blocked_events`, REVERSIBLE : si le fichier reparait avec le meme hash, la
    ligne repasse `pending` (action `reappeared`) ; avec un nouveau hash, la
    nouvelle ligne inseree par le scan gagne et l'ancienne est `superseded`
    (via `_supersede`, etendu aux lignes `missing`). Une absence temporaire du
    miroir (sync Drive, 30 min) ne perd donc jamais une conversation valide.
    La source n'est jamais touchee, aucune ligne n'est supprimee.

    `completude_totale=False` (scan interrompu par `limit`) : le sens
    `pending -> missing` est DESACTIVE — `seen_paths` partiel ne permet pas de
    distinguer « absent du miroir » de « pas encore balaye ». Le sens
    `missing -> pending` reste sur : un chemin vu existe reellement.
    """
    res = {"manquantes": 0, "reparues": 0}
    now = _now()
    rows = conn.execute(
        "SELECT event_id, source_path, source_hash, status FROM pending_analysis"
        " WHERE version = ? AND status IN ('pending', 'missing')"
        " ORDER BY event_id ASC",
        (ANALYSIS_VERSION,),
    ).fetchall()
    for row in rows:
        rel = row["source_path"]
        etat = row["status"]
        if etat == "pending" and rel not in seen_paths:
            if not completude_totale:
                continue
            conn.execute(
                "UPDATE pending_analysis SET status = ? WHERE event_id = ?",
                (MISSING, row["event_id"]),
            )
            conn.execute(
                "INSERT INTO blocked_events (at, source_path, source_hash, action,"
                " reason, actor) VALUES (?,?,?,?,?,?)",
                (now, rel, row["source_hash"], "missing",
                 "source absente du miroir", "scan"),
            )
            res["manquantes"] += 1
        elif etat == "missing" and rel in seen_paths:
            disk = _disk_of(rel)
            try:
                digest = sha256_of(disk) if disk.is_file() else None
            except OSError:
                continue
            if digest is None or digest != row["source_hash"]:
                continue
            conn.execute(
                "UPDATE pending_analysis SET status = 'pending' WHERE event_id = ?",
                (row["event_id"],),
            )
            conn.execute(
                "INSERT INTO blocked_events (at, source_path, source_hash, action,"
                " reason, actor) VALUES (?,?,?,?,?,?)",
                (now, rel, row["source_hash"], "reappeared",
                 "source reparue dans le miroir", "scan"),
            )
            res["reparues"] += 1
    return res


def _disk_of(rel: str) -> Path:
    """Chemin disque d'un `source_path` logique, confine sous RAW_ROOT."""
    prefix = "raw/assets/ConvIA/"
    suffix = rel[len(prefix):] if rel.startswith(prefix) else rel
    return RAW_ROOT / suffix


def list_missing(limit: int = 50) -> list[dict[str, object]]:
    """Unites garees (`missing`), les plus anciennes d'abord. Lecture seule."""
    conn = connect()
    try:
        return [
            {"event_id": row["event_id"], "path": row["source_path"],
             "source": row["source_agent"], "session_id": row["session_id"],
             "title": row["title"], "hash": row["source_hash"]}
            for row in conn.execute(
                "SELECT event_id, source_path, source_agent, session_id, title,"
                " source_hash FROM pending_analysis"
                " WHERE status = ? AND version = ? ORDER BY event_id ASC LIMIT ?",
                (MISSING, ANALYSIS_VERSION, max(1, min(limit or 50, 200))),
            )
        ]
    finally:
        conn.close()


def list_pending(limit: int = 10, sources: list[str] | None = None) -> list[PendingItem]:
    conn = connect()
    try:
        # Défense en profondeur : même si un scan n'a pas encore retiré une ancienne
        # version, seule la plus récente ligne d'un chemin est servie. Une version
        # `blocked` (statut != 'superseded') masque aussi les anciennes `pending` :
        # le chemin bloqué ne revient jamais en tête de file par ses vieux hash.
        sql = ("SELECT * FROM pending_analysis p WHERE status = 'pending' AND version = ?"
               " AND NOT EXISTS (SELECT 1 FROM pending_analysis n"
               " WHERE n.source_path = p.source_path AND n.version = p.version"
               " AND n.event_id > p.event_id AND n.status != 'superseded')")
        params: list[object] = [ANALYSIS_VERSION]
        if sources:
            sql += " AND source_agent IN (%s)" % ",".join("?" * len(sources))
            params.extend(sources)
        # Le plus ancien d'abord : le backlog se vide par la tête, pas par la queue.
        sql += " ORDER BY event_id ASC LIMIT ?"
        params.append(max(1, min(limit or 10, 100)))
        return [
            PendingItem(
                event_id=row["event_id"], source_path=row["source_path"],
                source_agent=row["source_agent"], session_id=row["session_id"],
                title=row["title"], updated_at=row["updated_at"],
                source_hash=row["source_hash"], size_bytes=row["size_bytes"],
            )
            for row in conn.execute(sql, params)
        ]
    finally:
        conn.close()


def pending_count() -> int:
    """Nombre de conversations réellement à analyser (dernière version seulement).

    Pas `status()` : lui parcourt deux fois tout le miroir, pour un seul entier.
    """
    conn = connect()
    try:
        row = conn.execute(
            "SELECT COUNT(DISTINCT source_path) n FROM pending_analysis"
            " WHERE status = 'pending' AND version = ?", (ANALYSIS_VERSION,),
        ).fetchone()
        return int(row["n"] or 0)
    finally:
        conn.close()


def find_entry(source_path: str, source_hash: str) -> sqlite3.Row | None:
    conn = connect()
    try:
        return conn.execute(
            "SELECT * FROM pending_analysis WHERE source_path = ? AND source_hash = ?"
            " AND version = ?",
            (source_path, source_hash, ANALYSIS_VERSION),
        ).fetchone()
    finally:
        conn.close()


def mark_done(source_path: str, source_hash: str, analysis_path: str,
              source_agent: str = "") -> bool:
    """Marque l'identité analysée, et retire ses versions antérieures de la file.

    Si le hash lu n'a pas encore de ligne (fichier modifié après le dernier scan,
    analyse faite sur la version ACTUELLE), la ligne est créée `done` : sinon
    l'analyse était déposée mais la ligne listée restait `pending` et le compteur
    ne bougeait pas.
    """
    conn = connect()
    try:
        now = _now()
        cur = conn.execute(
            "UPDATE pending_analysis SET status = 'done', analysed_at = ?, analysis_path = ?"
            " WHERE source_path = ? AND source_hash = ? AND version = ? AND status != 'done'",
            (now, analysis_path, source_path, source_hash, ANALYSIS_VERSION),
        )
        changed = cur.rowcount > 0
        if not changed:
            cur = conn.execute(
                "INSERT OR IGNORE INTO pending_analysis"
                " (created_at, source_path, source_hash, source_agent, version, status,"
                "  analysed_at, analysis_path) VALUES (?,?,?,?,?,'done',?,?)",
                (now, source_path, source_hash, source_agent or "", ANALYSIS_VERSION,
                 now, analysis_path),
            )
            changed = cur.rowcount > 0
        _supersede(conn, source_path, source_hash)
        conn.commit()
        return changed
    finally:
        conn.close()


def mark_blocked(source_path: str, reason: str, actor: str = "",
                 expected_hash: str = "") -> dict[str, object] | None:
    """Sort durablement une unité de la file : elle ne sera plus jamais servie.

    Ne touche ni au fichier source ni aux compteurs `done` : seule la ligne
    `pending` la plus récente du chemin passe à `blocked`, avec le motif et
    l'horodatage conservés, plus une entrée d'audit dans `blocked_events`.
    Les versions antérieures encore `pending` (file héritée) sont retirées
    comme `superseded` : le chemin ne doit plus rien exposer en tête de file.
    Rend la ligne bloquée, ou None si rien n'était en attente pour ce chemin.

    `expected_hash` (le `hash` rendu par `list_pending`) épingle la version
    visée : s'il ne correspond plus à la plus récente `pending` (source
    modifiée entre le list et le refus de lecture), RIEN n'est bloqué et
    QueueError est levée — bloquer la nouvelle version pour un refus qui
    concernait l'ancienne serait exactement la perte que ce mécanisme
    existe pour empêcher.
    """
    conn = connect()
    try:
        row = conn.execute(
            "SELECT event_id, source_hash FROM pending_analysis"
            " WHERE source_path = ? AND version = ? AND status = 'pending'"
            " ORDER BY event_id DESC LIMIT 1",
            (source_path, ANALYSIS_VERSION),
        ).fetchone()
        if row is None:
            return None
        if expected_hash and expected_hash != row["source_hash"]:
            raise QueueError(
                "hash périmé : la conversation a changé depuis le list "
                f"(visé {expected_hash[:12]}…, actuel {row['source_hash'][:12]}…)."
                " Relister avant de bloquer ; la version courante reste en file."
            )
        now = _now()
        motif = (reason or "").strip()[:500]
        _supersede(conn, source_path, str(row["source_hash"]))
        conn.execute(
            "UPDATE pending_analysis SET status = ?, blocked_reason = ?, blocked_at = ?"
            " WHERE event_id = ?",
            (BLOCKED, motif, now, row["event_id"]),
        )
        conn.execute(
            "INSERT INTO blocked_events (at, source_path, source_hash, action, reason, actor)"
            " VALUES (?,?,?,?,?,?)",
            (now, source_path, row["source_hash"], "blocked", motif, actor[:120]),
        )
        conn.commit()
        return {"event_id": row["event_id"], "source_path": source_path,
                "source_hash": row["source_hash"], "reason": motif, "blocked_at": now}
    finally:
        conn.close()


def requeue_blocked(source_path: str, actor: str = "",
                    expected_hash: str = "") -> dict[str, object] | None:
    """Remet en file la dernière unité bloquée d'un chemin (admin / nouvel essai).

    La cause du blocage reste lisible (`blocked_reason`) : c'est l'historique,
    pas un état. Rend la ligne remise en file, ou None si rien n'était bloqué.

    Même prudence qu'au blocage : `expected_hash` (le `hash` rendu par
    `list_blocked`) épingle l'unité visée ; en cas de désaccord (nouvelle
    version bloquée entre-temps), rien n'est remis en file et QueueError
    est levée.
    """
    conn = connect()
    try:
        row = conn.execute(
            "SELECT event_id, source_hash, blocked_reason FROM pending_analysis"
            " WHERE source_path = ? AND version = ? AND status = ?"
            " ORDER BY event_id DESC LIMIT 1",
            (source_path, ANALYSIS_VERSION, BLOCKED),
        ).fetchone()
        if row is None:
            return None
        if expected_hash and expected_hash != row["source_hash"]:
            raise QueueError(
                "hash périmé : l'unité bloquée a changé depuis le list "
                f"(visé {expected_hash[:12]}…, actuel {row['source_hash'][:12]}…)."
                " Relister avant de remettre en file."
            )
        now = _now()
        conn.execute(
            "UPDATE pending_analysis SET status = 'pending' WHERE event_id = ?",
            (row["event_id"],),
        )
        conn.execute(
            "INSERT INTO blocked_events (at, source_path, source_hash, action, reason, actor)"
            " VALUES (?,?,?,?,?,?)",
            (now, source_path, row["source_hash"], "requeued",
             str(row["blocked_reason"] or ""), actor[:120]),
        )
        conn.commit()
        return {"event_id": row["event_id"], "source_path": source_path,
                "source_hash": row["source_hash"], "requeued_at": now}
    finally:
        conn.close()


def list_blocked(limit: int = 50) -> list[dict[str, object]]:
    """Unités bloquées, les plus récentes d'abord. Lecture seule.

    Point d'entrée du jour où un worker de rattrapage local existera : il
    réclamera ici, jamais dans `list_pending` (réservé au consommateur ChatGPT).
    """
    conn = connect()
    try:
        return [
            {"event_id": row["event_id"], "path": row["source_path"],
             "source": row["source_agent"], "session_id": row["session_id"],
             "title": row["title"], "hash": row["source_hash"],
             "reason": row["blocked_reason"], "blocked_at": row["blocked_at"]}
            for row in conn.execute(
                "SELECT event_id, source_path, source_agent, session_id, title,"
                " source_hash, blocked_reason, blocked_at FROM pending_analysis"
                " WHERE status = ? AND version = ? ORDER BY event_id DESC LIMIT ?",
                (BLOCKED, ANALYSIS_VERSION, max(1, min(limit or 50, 200))),
            )
        ]
    finally:
        conn.close()


def blocked_events(source_path: str, limit: int = 50) -> list[dict[str, object]]:
    """Journal d'audit des blocages / remises en file d'un chemin."""
    conn = connect()
    try:
        return [
            dict(r) for r in conn.execute(
                "SELECT at, source_path, source_hash, action, reason, actor"
                " FROM blocked_events WHERE source_path = ? ORDER BY id DESC LIMIT ?",
                (source_path, max(1, min(limit or 50, 200))),
            )
        ]
    finally:
        conn.close()


def _lease_db_path() -> Path:
    """Base des baux, lue a chaque appel (tests + env du runner)."""
    return Path(os.environ.get("CONVIA_WORKER_DB", "/var/lib/convia-worker/leases.db"))


def _active_lease(source_path: str) -> dict[str, object] | None:
    """Bail non expire sur le chemin, ou None. Lecture seule (mode ro : aucun
    journal WAL cree, meme sur une base appartenant a un autre uid).

    Erreur d'acces (base absente/inlisible) -> QueueError fail-closed : skipper
    sans voir les baux risquerait de passer sous un claim concurrent.
    """
    db = _lease_db_path()
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise QueueError("baux illisibles (%s) : triage refuse, relister" % db) from exc
    try:
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT source_path, source_hash, owner, token, acquired_at, expires_at"
                " FROM leases WHERE source_path = ?",
                (source_path,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise QueueError("baux illisibles (%s) : triage refuse, relister" % db) from exc
        if row is None:
            return None
        if float(row["expires_at"]) <= time.time():
            return None
        return dict(row)
    finally:
        conn.close()


def triage_skip(source_path: str, expected_hash: str, reason: str,
                classifier_version: str, actor: str = "triage") -> dict[str, object] | None:
    """Passe UNE identite (`source_path`, `source_hash`, version) en `analysis_skipped`.

    CAS strict : seule la ligne `pending` la plus recente du chemin, avec le hash
    epingle, transite. Hash perime, ligne non-`pending` (done/skipped/blocked/
    missing/superseded), ou bail actif du consumer sur ce chemin -> RIEN n'est
    ecrit (QueueError fail-open, ou None si plus rien en attente). Chaque skip
    reussi est journalise dans `triage_events` (raison/version/hash/acteur).
    Ne touche ni a `blocked`, ni aux autres lignes, ni a la source.
    """
    conn = connect()
    try:
        row = conn.execute(
            "SELECT event_id, source_hash FROM pending_analysis"
            " WHERE source_path = ? AND version = ? AND status = 'pending'"
            " ORDER BY event_id DESC LIMIT 1",
            (source_path, ANALYSIS_VERSION),
        ).fetchone()
        if row is None:
            return None
        if expected_hash and expected_hash != row["source_hash"]:
            raise QueueError(
                "hash périmé : la conversation a changé depuis le list "
                f"(visé {expected_hash[:12]}…, actuel {row['source_hash'][:12]}…)."
                " Relister avant de trier ; la version courante reste en file."
            )
        bail = _active_lease(source_path)
        if bail is not None:
            raise QueueError(
                "bail actif (%s, jeton %s) : le consumer traite cette conversation,"
                " triage refuse, relister plus tard." % (bail["owner"], bail["token"])
            )
        motif = (reason or "").strip()[:120]
        if not motif:
            raise QueueError("motif exigé : pourquoi cette conversation est-elle sans intérêt ?")
        version = (classifier_version or "").strip()[:80]
        if not version:
            raise QueueError("version du classifieur exigée (traçabilité).")
        now = _now()
        cur = conn.execute(
            "UPDATE pending_analysis SET status = ? WHERE event_id = ? AND status = 'pending'",
            (SKIPPED, row["event_id"]),
        )
        if (cur.rowcount or 0) < 1:
            raise QueueError("transition concurrente : la ligne n'est plus pending, relister.")
        conn.execute(
            "INSERT INTO triage_events (at, source_path, source_hash, action,"
            " reason, classifier_version, actor) VALUES (?,?,?,?,?,?,?)",
            (now, source_path, row["source_hash"], "skipped",
             motif, version, actor[:120]),
        )
        conn.commit()
        return {"event_id": row["event_id"], "source_path": source_path,
                "source_hash": row["source_hash"], "reason": motif,
                "classifier_version": version, "skipped_at": now}
    finally:
        conn.close()


def triage_undo(source_path: str, expected_hash: str = "",
                actor: str = "triage") -> dict[str, object] | None:
    """Rollback d'un skip : `analysis_skipped` -> `pending`, audite (`requeued`).

    Meme prudence CAS que `triage_skip` : hash epingle, seule la ligne skippee la
    plus recente transite. Rend la ligne remise en file, ou None si rien n'etait skippe.
    """
    conn = connect()
    try:
        row = conn.execute(
            "SELECT event_id, source_hash FROM pending_analysis"
            " WHERE source_path = ? AND version = ? AND status = ?"
            " ORDER BY event_id DESC LIMIT 1",
            (source_path, ANALYSIS_VERSION, SKIPPED),
        ).fetchone()
        if row is None:
            return None
        if expected_hash and expected_hash != row["source_hash"]:
            raise QueueError(
                "hash périmé : l'unité skippée a changé depuis le list "
                f"(visé {expected_hash[:12]}…, actuel {row['source_hash'][:12]}…)."
                " Relister avant de remettre en file."
            )
        now = _now()
        cur = conn.execute(
            "UPDATE pending_analysis SET status = 'pending' WHERE event_id = ? AND status = ?",
            (row["event_id"], SKIPPED),
        )
        if (cur.rowcount or 0) < 1:
            raise QueueError("transition concurrente : la ligne n'est plus skippée, relister.")
        conn.execute(
            "INSERT INTO triage_events (at, source_path, source_hash, action,"
            " reason, classifier_version, actor) VALUES (?,?,?,?,?,?,?)",
            (now, source_path, row["source_hash"], "requeued", "", "", actor[:120]),
        )
        conn.commit()
        return {"event_id": row["event_id"], "source_path": source_path,
                "source_hash": row["source_hash"], "requeued_at": now}
    finally:
        conn.close()


def list_skipped(limit: int = 50) -> list[dict[str, object]]:
    """Unités skippées par le triage, les plus récentes d'abord. Lecture seule."""
    conn = connect()
    try:
        return [
            {"event_id": row["event_id"], "path": row["source_path"],
             "source": row["source_agent"], "session_id": row["session_id"],
             "title": row["title"], "hash": row["source_hash"]}
            for row in conn.execute(
                "SELECT event_id, source_path, source_agent, session_id, title,"
                " source_hash FROM pending_analysis"
                " WHERE status = ? AND version = ? ORDER BY event_id DESC LIMIT ?",
                (SKIPPED, ANALYSIS_VERSION, max(1, min(limit or 50, 200))),
            )
        ]
    finally:
        conn.close()


def triage_events(source_path: str, limit: int = 50) -> list[dict[str, object]]:
    """Journal d'audit des skips / remises en file d'un chemin."""
    conn = connect()
    try:
        return [
            dict(r) for r in conn.execute(
                "SELECT at, source_path, source_hash, action, reason,"
                " classifier_version, actor FROM triage_events"
                " WHERE source_path = ? ORDER BY id DESC LIMIT ?",
                (source_path, max(1, min(limit or 50, 200))),
            )
        ]
    finally:
        conn.close()


def status() -> dict[str, object]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) n FROM pending_analysis WHERE version = ? GROUP BY status",
            (ANALYSIS_VERSION,),
        ).fetchall()
        counts = {row["status"]: row["n"] for row in rows}
        oldest = conn.execute(
            "SELECT created_at, source_path FROM pending_analysis"
            " WHERE status = 'pending' AND version = ? ORDER BY event_id ASC LIMIT 1",
            (ANALYSIS_VERSION,),
        ).fetchone()
        last = conn.execute(
            "SELECT analysed_at, analysis_path FROM pending_analysis"
            " WHERE status = 'done' ORDER BY analysed_at DESC LIMIT 1"
        ).fetchone()
        by_source = {
            row["source_agent"]: row["n"]
            for row in conn.execute(
                "SELECT source_agent, COUNT(*) n FROM pending_analysis"
                " WHERE status = 'pending' AND version = ? GROUP BY source_agent",
                (ANALYSIS_VERSION,),
            )
        }
        scan_row = conn.execute(
            "SELECT valeur FROM scan_state WHERE cle = 'last_scan'"
        ).fetchone()
        return {
            "analysis_version": ANALYSIS_VERSION,
            "analysis_pending": counts.get("pending", 0),
            "analysis_done": counts.get("done", 0),
            "analysis_superseded": counts.get(SUPERSEDED, 0),
            "analysis_blocked": counts.get(BLOCKED, 0),
            "analysis_missing": counts.get(MISSING, 0),
            "analysis_skipped": counts.get(SKIPPED, 0),
            "pending_by_source": by_source,
            "oldest_analysis_pending": dict(oldest) if oldest else None,
            "last_analysis": dict(last) if last else None,
            "last_scan": scan_row["valeur"] if scan_row else None,
            "raw_root": str(RAW_ROOT),
            "corpus_files": _corpus_count(),
            "corpus_age_s": _corpus_age_s(),
        }
    finally:
        conn.close()


def _corpus_count() -> int:
    if not RAW_ROOT.is_dir():
        return 0
    return sum(1 for p in RAW_ROOT.rglob("*.md") if _is_conversation(p))


def _corpus_age_s() -> float | None:
    """Âge de la conversation la plus récente : c'est la sonde de fraîcheur de la chaîne.

    Une capture Windows arrêtée laisse tous les timers en succès en tournant à vide —
    c'est arrivé du 16 au 22 août 2026. Seule la fraîcheur du produit le montre.
    Seules les conversations `<source>/<fichier>.md` comptent : un .md pose a la
    racine ConvIA (canary, artefact) ne doit ni gonfler le corpus ni le rajeunir.
    """
    if not RAW_ROOT.is_dir():
        return None
    # `newest is None` distingue « aucun fichier » de « fichier daté de l epoch ».
    # Un `if newest:` confondrait les deux et rendrait None sur un corpus present
    # mais date de 1970 -- exactement le cas qu on cherche a signaler.
    newest: float | None = None
    for path in RAW_ROOT.rglob("*.md"):
        if not _is_conversation(path):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        newest = mtime if newest is None else max(newest, mtime)
    return round(time.time() - newest, 1) if newest is not None else None


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "status":
        print(json.dumps(status(), indent=1, ensure_ascii=False))
    elif len(sys.argv) > 1 and sys.argv[1] == "blocked":
        print(json.dumps(list_blocked(), indent=1, ensure_ascii=False))
    elif len(sys.argv) > 2 and sys.argv[1] == "requeue":
        res = requeue_blocked(sys.argv[2], actor="cli")
        print(json.dumps(res or {"requeued": False, "path": sys.argv[2]},
                         indent=1, ensure_ascii=False))
    else:
        print(json.dumps(scan(), indent=1))
