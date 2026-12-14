import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

import psycopg2
import privacy
from psycopg2.extras import Json
from psycopg2.pool import ThreadedConnectionPool

pool = ThreadedConnectionPool(1, 5, os.environ["DATABASE_URL"])


@contextmanager
def cursor():
    conn = pool.getconn()
    try:
        with conn:
            with conn.cursor() as cur:
                yield cur
    finally:
        pool.putconn(conn)


# --- Plafonds d'utilisation --------------------------------------------------
class QuotaExceeded(Exception):
    """Plafond atteint. `scope` vaut « user » (plafond de l'utilisateur) ou « global »."""

    def __init__(self, scope):
        super().__init__(scope)
        self.scope = scope


def reserve_quota(user_id, user_calls, user_tokens, global_calls, global_tokens):
    """Réserve un appel pour la journée (UTC) : plafond de l'utilisateur, puis plafond global.

    Les deux réservations se font dans une même transaction : si l'une est refusée, rien n'est
    compté. Lève QuotaExceeded sinon.
    """
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO user_usage (user_id, day, calls, tokens)
            VALUES (%s, (now() AT TIME ZONE 'utc')::date, 1, 0)
            ON CONFLICT (user_id, day) DO UPDATE SET calls = user_usage.calls + 1
            WHERE user_usage.calls < %s AND user_usage.tokens < %s
            RETURNING calls
            """,
            (user_id, user_calls, user_tokens),
        )
        if cur.fetchone() is None:
            raise QuotaExceeded("user")
        cur.execute(
            """
            INSERT INTO api_usage (day, calls, tokens)
            VALUES ((now() AT TIME ZONE 'utc')::date, 1, 0)
            ON CONFLICT (day) DO UPDATE SET calls = api_usage.calls + 1
            WHERE api_usage.calls < %s AND api_usage.tokens < %s
            RETURNING calls
            """,
            (global_calls, global_tokens),
        )
        if cur.fetchone() is None:
            raise QuotaExceeded("global")


def add_tokens(user_id, count):
    """Ajoute les tokens consommés au compteur de l'utilisateur et au compteur global."""
    with cursor() as cur:
        cur.execute(
            """
            UPDATE api_usage SET tokens = tokens + %s
            WHERE day = (now() AT TIME ZONE 'utc')::date
            """,
            (count,),
        )
        cur.execute(
            """
            UPDATE user_usage SET tokens = tokens + %s
            WHERE user_id = %s AND day = (now() AT TIME ZONE 'utc')::date
            """,
            (count, user_id),
        )


def reserve_provider(provider, max_calls, max_tokens):
    """Réserve un appel auprès d'un fournisseur d'IA (plafond tous utilisateurs confondus)."""
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO provider_usage (provider, day, calls, tokens)
            VALUES (%s, (now() AT TIME ZONE 'utc')::date, 1, 0)
            ON CONFLICT (provider, day) DO UPDATE SET calls = provider_usage.calls + 1
            WHERE provider_usage.calls < %s AND provider_usage.tokens < %s
            RETURNING calls
            """,
            (provider, max_calls, max_tokens),
        )
        return cur.fetchone() is not None


def add_provider_tokens(provider, count):
    with cursor() as cur:
        cur.execute(
            """
            UPDATE provider_usage SET tokens = tokens + %s
            WHERE provider = %s AND day = (now() AT TIME ZONE 'utc')::date
            """,
            (count, provider),
        )


# --- Historique --------------------------------------------------------------
# Chaque utilisateur a des conversations (table `chats`). La conversation active est la plus
# récemment utilisée : `/nouveau` en crée une, ouvrir une ancienne la remet en tête.
# En mode privé (table `private_mode`), rien n'est écrit dans `conversations` : seul un
# contexte temporaire (`private_context`) est gardé quelques minutes.
PRIVATE_CONTEXT_MINUTES = int(os.environ.get("PRIVATE_CONTEXT_MINUTES", "30"))
TITLE_MAX_CHARS = 40
# Conversations inactives supprimées après N jours (0 = jamais), selon le rôle.
RETENTION_DAYS_OWNER = int(os.environ.get("RETENTION_DAYS_OWNER", "90"))
RETENTION_DAYS_TESTER = int(os.environ.get("RETENTION_DAYS_TESTER", "30"))
MAX_OPEN_TASKS = int(os.environ.get("MAX_OPEN_TASKS", "50"))
MAX_MEMORIES = int(os.environ.get("MAX_MEMORIES", "30"))
TASK_RETENTION_DAYS = int(os.environ.get("TASK_RETENTION_DAYS", "90"))  # tâches closées ; 0 = jamais


def make_title(text):
    title = " ".join(str(text or "").split())
    if len(title) > TITLE_MAX_CHARS:
        title = title[: TITLE_MAX_CHARS - 1].rstrip() + "…"
    return title or None


def _lock_chats(cur, user_id):
    # Évite deux conversations créées en même temps pour le même utilisateur.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"chats:{user_id}",))


def _latest_chat(cur, user_id):
    cur.execute(
        "SELECT id FROM chats WHERE user_id = %s ORDER BY updated_at DESC, id DESC LIMIT 1",
        (user_id,),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _ensure_chat(cur, user_id):
    _lock_chats(cur, user_id)
    chat_id = _latest_chat(cur, user_id)
    if chat_id is None:
        cur.execute("INSERT INTO chats (user_id) VALUES (%s) RETURNING id", (user_id,))
        chat_id = cur.fetchone()[0]
    return chat_id


def current_chat_id(user_id):
    """Identifiant de la conversation active, ou None s'il n'y en a pas encore."""
    with cursor() as cur:
        return _latest_chat(cur, user_id)


def recent_replies(user_id, limit=25):
    """Dernières réponses de FOX (toutes conversations) avec les fichiers joints et les étiquettes de leur échange.

    Sert à retrouver d'où vient un texte lu à voix haute. Retourne [(réponse, fichiers joints, étiquettes, conversation)]."""
    with cursor() as cur:
        cur.execute(
            "SELECT bot_reply, attachments, data_classes, chat_id FROM conversations WHERE user_id = %s "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (user_id, limit),
        )
        return [(r, a or [], c, chat) for r, a, c, chat in cur.fetchall()]


def load_history_rows(user_id, limit, chat_id=None):
    """Derniers échanges d'une conversation, AVEC leurs étiquettes, sans rien inscrire dans la boîte d'étiquetage.

    Retourne (lignes, identifiant de la conversation) ; ligne = (message brut, réponse, fichiers joints, étiquettes).
    Étiquettes None : échange d'avant la confidentialité (sensible partout). C'est à l'appelant (history_gate) de décider
    quels échanges peuvent entrer dans le contexte envoyé, puis d'inscrire leurs catégories."""
    with cursor() as cur:
        if chat_id is None:
            chat_id = _latest_chat(cur, user_id)
            if chat_id is None:
                return [], None
        cur.execute(
            """
            SELECT user_message, bot_reply, attachments, data_classes FROM conversations
            WHERE user_id = %s AND chat_id = %s
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (user_id, chat_id, limit),
        )
        rows = cur.fetchall()
    rows.reverse()
    return [(u, b, a or [], c) for u, b, a, c in rows], chat_id


def load_history(user_id, limit, chat_id=None, with_files=False):
    """Derniers échanges d'une conversation (par défaut la conversation active).

    with_files : renvoie des triplets (message brut, réponse, fichiers joints) au lieu de paires.
    Tous les échanges lus sont réputés entrer dans le contexte : leurs catégories sont inscrites (sans masquage)."""
    rows, _ = load_history_rows(user_id, limit, chat_id)
    for _, _, _, classes in rows:
        privacy.mark_classes(classes)
    if with_files:
        return [(u, b, a) for u, b, a, _ in rows]
    return [(with_attachment_note(u, a), b) for u, b, a, _ in rows]


def with_attachment_note(user_message, attachments):
    return _with_attachment_note(user_message, attachments)


def _with_attachment_note(user_message, attachments):
    """Le modèle ne revoit pas le contenu des fichiers d'un ancien message : on lui rappelle seulement leurs noms."""
    names = [a.get("name", "fichier") for a in (attachments or []) if isinstance(a, dict)]
    if not names:
        return user_message
    return f"{user_message}\n[Fichiers joints à ce message : {', '.join(names)}. Leur contenu n'est plus visible : demande à l'utilisateur de le renvoyer si besoin.]"


def save_exchange(user_id, user_message, bot_reply, chat_id=None, attachments=None, reply_files=None, data_classes=None, engine=None):
    """Enregistre un échange dans la conversation active (ou celle indiquée, si elle est à lui)."""
    with cursor() as cur:
        if chat_id is None:
            chat_id = _ensure_chat(cur, user_id)
        cur.execute(
            """
            UPDATE chats SET updated_at = now(), title = COALESCE(title, %s)
            WHERE id = %s AND user_id = %s
            """,
            (make_title(user_message), chat_id, user_id),
        )
        if cur.rowcount != 1:
            raise LookupError("conversation introuvable")
        cur.execute(
            """
            INSERT INTO conversations (user_id, chat_id, user_message, bot_reply, attachments, reply_files, data_classes, engine)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (user_id, chat_id, user_message, bot_reply, Json(attachments or []), Json(reply_files or []),
             None if data_classes is None else list(data_classes), engine),
        )
        if reply_files:  # un fichier créé et montré dans la conversation en fait partie (suppression avec elle)
            cur.execute(
                "UPDATE files SET attached = true WHERE user_id = %s AND id::text = ANY(%s)",
                (user_id, [f["id"] for f in reply_files if isinstance(f, dict) and "id" in f]),
            )
    return chat_id


def start_chat(user_id):
    """Nouvelle conversation (sort du mode privé). Réutilise la conversation active si vide."""
    set_private(user_id, False)
    with cursor() as cur:
        _lock_chats(cur, user_id)
        latest = _latest_chat(cur, user_id)
        if latest is not None:
            cur.execute("SELECT 1 FROM conversations WHERE chat_id = %s LIMIT 1", (latest,))
            if cur.fetchone() is None:
                cur.execute("UPDATE chats SET updated_at = now() WHERE id = %s", (latest,))
                return latest
        cur.execute("INSERT INTO chats (user_id) VALUES (%s) RETURNING id", (user_id,))
        return cur.fetchone()[0]


def open_chat(user_id, chat_id):
    """Reprend une conversation existante (sort du mode privé). False si elle n'est pas à lui."""
    with cursor() as cur:
        cur.execute(
            "UPDATE chats SET updated_at = now() WHERE id = %s AND user_id = %s",
            (chat_id, user_id),
        )
        found = cur.rowcount == 1
    if found:
        set_private(user_id, False)
    return found


def chat_belongs_to(user_id, chat_id):
    with cursor() as cur:
        cur.execute("SELECT 1 FROM chats WHERE id = %s AND user_id = %s", (chat_id, user_id))
        return cur.fetchone() is not None


def list_chats(user_id, limit=20):
    """Conversations non vides, la plus récente d'abord."""
    with cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   (SELECT count(*) FROM conversations m WHERE m.chat_id = c.id)
            FROM chats c
            WHERE c.user_id = %s
              AND EXISTS (SELECT 1 FROM conversations m WHERE m.chat_id = c.id)
            ORDER BY c.updated_at DESC, c.id DESC
            LIMIT %s
            """,
            (user_id, limit),
        )
        return [
            {"id": r[0], "title": r[1], "created_at": r[2].isoformat(),
             "updated_at": r[3].isoformat(), "messages": r[4]}
            for r in cur.fetchall()
        ]


def chat_messages(user_id, chat_id, limit=200):
    """Messages d'une conversation de l'utilisateur, du plus ancien au plus récent ; None si elle n'est pas à lui."""
    with cursor() as cur:
        cur.execute("SELECT 1 FROM chats WHERE id = %s AND user_id = %s", (chat_id, user_id))
        if cur.fetchone() is None:
            return None
        cur.execute(
            """
            SELECT id, user_message, bot_reply, created_at, attachments, reply_files FROM (
                SELECT id, user_message, bot_reply, created_at, attachments, reply_files FROM conversations
                WHERE user_id = %s AND chat_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s
            ) recent ORDER BY created_at ASC, id ASC
            """,
            (user_id, chat_id, limit),
        )
        return [
            {"id": r[0], "user_message": r[1], "bot_reply": r[2], "created_at": r[3], "attachments": r[4] or [], "reply_files": r[5] or []}
            for r in cur.fetchall()
        ]


def delete_chat(user_id, chat_id):
    """Supprime définitivement une conversation et ses messages. False si elle n'est pas à lui."""
    with cursor() as cur:
        cur.execute(
            "SELECT attachments, reply_files FROM conversations WHERE chat_id = %s AND user_id = %s "
            "AND (attachments <> '[]'::jsonb OR reply_files <> '[]'::jsonb)",
            (chat_id, user_id),
        )
        file_ids = [
            a["id"] for rows in cur.fetchall() for attached in rows for a in (attached or []) if isinstance(a, dict) and "id" in a
        ]
        cur.execute("DELETE FROM chats WHERE id = %s AND user_id = %s", (chat_id, user_id))
        deleted = cur.rowcount == 1
        if deleted and file_ids:
            cur.execute("DELETE FROM files WHERE user_id = %s AND id::text = ANY(%s)", (user_id, file_ids))
        return deleted


def delete_all_chats(user_id):
    """Supprime tout l'historique de l'utilisateur. Retourne le nombre de conversations."""
    with cursor() as cur:
        cur.execute("DELETE FROM chats WHERE user_id = %s", (user_id,))
        count = cur.rowcount
        cur.execute("DELETE FROM conversations WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM private_context WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM files WHERE user_id = %s AND attached", (user_id,))
        return count


# --- Mode « ne pas enregistrer » ---------------------------------------------
def private_active(user_id):
    with cursor() as cur:
        cur.execute("SELECT 1 FROM private_mode WHERE user_id = %s", (user_id,))
        return cur.fetchone() is not None


def set_private(user_id, on):
    with cursor() as cur:
        if on:
            cur.execute(
                "INSERT INTO private_mode (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (user_id,)
            )
        else:
            cur.execute("DELETE FROM private_mode WHERE user_id = %s", (user_id,))
            cur.execute("DELETE FROM private_context WHERE user_id = %s", (user_id,))


def save_private_exchange(user_id, user_message, bot_reply, data_classes=None):
    """Mémoire courte du mode privé. data_classes : catégories réellement utilisées (None = inconnu, sensible partout)."""
    with cursor() as cur:
        cur.execute(
            "INSERT INTO private_context (user_id, user_message, bot_reply, data_classes) VALUES (%s, %s, %s, %s)",
            (user_id, user_message, bot_reply, None if data_classes is None else list(data_classes)),
        )


def load_private_rows(user_id, limit):
    """Contexte du mode privé avec ses étiquettes, sans rien inscrire : [(message, réponse, étiquettes ou None)]."""
    with cursor() as cur:
        cur.execute(
            """
            SELECT user_message, bot_reply, data_classes FROM private_context
            WHERE user_id = %s AND created_at > now() - make_interval(mins => %s)
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (user_id, PRIVATE_CONTEXT_MINUTES, limit),
        )
        rows = cur.fetchall()
    rows.reverse()
    return rows


def load_private_history(user_id, limit, mark=True):
    with cursor() as cur:
        cur.execute(
            """
            SELECT user_message, bot_reply FROM private_context
            WHERE user_id = %s AND created_at > now() - make_interval(mins => %s)
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (user_id, PRIVATE_CONTEXT_MINUTES, limit),
        )
        rows = cur.fetchall()
    rows.reverse()
    if rows and mark:
        privacy.mark_unknown()  # le contexte privé n'est pas étiqueté : sensible dans toutes les catégories
    return rows


# --- Purge de l'historique ancien --------------------------------------------
PURGE_TIMEOUT_MS = 2000  # plafond de chaque étape du nettoyage du contexte privé (connexion, verrou, requête)


def purge_private_context():
    """Supprime les échanges du mode privé de plus de PRIVATE_CONTEXT_MINUTES minutes (lignes entières, étiquettes comprises).

    Transaction à part : elle ne dépend ni ne perturbe la purge des conversations. Même seuil que la lecture
    (`load_private_rows`) : un échange encore lisible n'est jamais supprimé. Retourne le nombre de lignes supprimées.

    Connexion dédiée et bornée (elle est appelée depuis le healthcheck) : pas le pool, dont l'ouverture d'une connexion
    n'a aucun délai. connect_timeout et tcp_user_timeout bornent la connexion et un réseau muet ; statement_timeout et
    lock_timeout bornent la requête et l'attente d'un verrou. Chaque étape dure au plus 2 secondes.
    """
    conn = psycopg2.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=PURGE_TIMEOUT_MS // 1000,
        tcp_user_timeout=PURGE_TIMEOUT_MS,
        options=f"-c statement_timeout={PURGE_TIMEOUT_MS} -c lock_timeout={PURGE_TIMEOUT_MS}",
    )
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM private_context WHERE created_at < now() - make_interval(mins => %s)",
                (PRIVATE_CONTEXT_MINUTES,),
            )
            return cur.rowcount
    finally:
        conn.close()


def purge_history(owner_days=None, tester_days=None):
    """Supprime les conversations inactives depuis trop longtemps (0 = ne jamais purger).

    Retourne {"chats": n, "tasks": t, "events": e, "files": f}. Le contexte du mode privé n'est PLUS purgé ici :
    voir `purge_private_context` (transaction indépendante, module private_purge).
    """
    owner_days = RETENTION_DAYS_OWNER if owner_days is None else owner_days
    tester_days = RETENTION_DAYS_TESTER if tester_days is None else tester_days
    deleted = 0
    with cursor() as cur:
        for role_filter, days in (("= 'owner'", owner_days), ("<> 'owner'", tester_days)):
            if days and days > 0:
                cur.execute(
                    f"""
                    DELETE FROM chats c USING users u
                    WHERE u.id = c.user_id AND u.role {role_filter}
                      AND c.updated_at < now() - make_interval(days => %s)
                    """,  # noqa: S608 (fragment fixe, jamais issu d'une saisie)
                    (days,),
                )
                deleted += cur.rowcount
    return {"chats": deleted, "tasks": purge_closed_tasks(), "events": purge_old_events(), "files": purge_files(owner_days, tester_days)}


# --- Fichiers joints --------------------------------------------------------------
UNSENT_FILE_HOURS = 2  # un fichier envoyé mais jamais joint à un message est supprimé après ce délai


class StorageFull(Exception):
    """Le stockage de fichiers de cet utilisateur est plein."""


def files_used(user_id):
    with cursor() as cur:
        cur.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE user_id = %s", (user_id,))
        return int(cur.fetchone()[0])


def add_file(user_id, name, mime, kind, data, cap_bytes):
    """Enregistre un fichier envoyé ; StorageFull si le plafond de l'utilisateur serait dépassé. Retourne son identifiant."""
    file_id = str(uuid.uuid4())
    with cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (user_id,))  # deux envois en même temps ne dépassent pas le plafond
        cur.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE user_id = %s", (user_id,))
        if int(cur.fetchone()[0]) + len(data) > cap_bytes:
            raise StorageFull()
        cur.execute(
            "INSERT INTO files (id, user_id, name, mime, kind, size, data) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (file_id, user_id, name, mime, kind, len(data), psycopg2.Binary(data)),
        )
    return file_id


def _file_row(r):
    return {"id": str(r[0]), "name": r[1], "mime": r[2], "kind": r[3], "size": r[4], "data": bytes(r[5])}


def get_files(user_id, ids):
    """Fichiers de l'utilisateur, dans l'ordre demandé ; un identifiant inconnu ou à un autre est ignoré."""
    if not ids:
        return []
    with cursor() as cur:
        cur.execute(
            "SELECT id, name, mime, kind, size, data FROM files WHERE user_id = %s AND id::text = ANY(%s)",
            (user_id, [str(i) for i in ids]),
        )
        found = {str(r[0]): _file_row(r) for r in cur.fetchall()}
    return [found[str(i)] for i in ids if str(i) in found]


def list_user_files(user_id, limit=200):
    """Fichiers de l'utilisateur (sans contenu), le plus récent d'abord."""
    with cursor() as cur:
        cur.execute("SELECT id, name, kind, size FROM files WHERE user_id = %s ORDER BY created_at DESC LIMIT %s", (user_id, limit))
        return [{"id": str(r[0]), "name": r[1], "kind": r[2], "size": r[3]} for r in cur.fetchall()]


def get_file(user_id, file_id):
    rows = get_files(user_id, [file_id])
    return rows[0] if rows else None


def delete_unsent_file(user_id, file_id):
    """Retire un fichier pas encore joint à un message. False s'il n'existe pas, n'est pas à lui ou est déjà joint."""
    with cursor() as cur:
        cur.execute("DELETE FROM files WHERE user_id = %s AND id::text = %s AND NOT attached", (user_id, str(file_id)))
        return cur.rowcount == 1


def mark_files_attached(user_id, ids):
    with cursor() as cur:
        cur.execute("UPDATE files SET attached = true WHERE user_id = %s AND id::text = ANY(%s)", (user_id, [str(i) for i in ids]))


def delete_files(user_id, ids):
    with cursor() as cur:
        cur.execute("DELETE FROM files WHERE user_id = %s AND id::text = ANY(%s)", (user_id, [str(i) for i in ids]))
        return cur.rowcount


def purge_files(owner_days=None, tester_days=None):
    """Supprime les fichiers jamais joints (après quelques heures) et les fichiers joints trop anciens (comme l'historique)."""
    owner_days = RETENTION_DAYS_OWNER if owner_days is None else owner_days
    tester_days = RETENTION_DAYS_TESTER if tester_days is None else tester_days
    total = 0
    with cursor() as cur:
        cur.execute("DELETE FROM files WHERE NOT attached AND created_at < now() - make_interval(hours => %s)", (UNSENT_FILE_HOURS,))
        total += cur.rowcount
        for role_filter, days in (("= 'owner'", owner_days), ("<> 'owner'", tester_days)):
            if days and days > 0:
                cur.execute(
                    f"""
                    DELETE FROM files f USING users u
                    WHERE u.id = f.user_id AND u.role {role_filter} AND f.attached
                      AND f.created_at < now() - make_interval(days => %s)
                    """,  # noqa: S608 (fragment fixe, jamais issu d'une saisie)
                    (days,),
                )
                total += cur.rowcount
    return total


# --- Tâches ----------------------------------------------------------------
OPEN_STATUSES = ("a_faire", "en_cours")
CLOSED_STATUSES = ("terminee", "annulee")
_UNSET = object()


class TaskLimit(Exception):
    """Trop de tâches ouvertes pour cet utilisateur."""


_TASK_COLUMNS = (
    "id, title, priority, due_at, status, created_at, updated_at, done_at, "
    "(due_at IS NOT NULL AND due_at < now() AND status IN ('a_faire', 'en_cours')), event_id"
)


def _task(row):
    return {
        "id": row[0], "title": row[1], "priority": row[2], "due_at": row[3], "status": row[4],
        "created_at": row[5], "updated_at": row[6], "done_at": row[7], "overdue": bool(row[8]),
        "event_id": row[9],
    }


class LinkedEventNotFound(Exception):
    """Le rendez-vous auquel on veut lier une tâche n'existe pas (ou n'appartient pas à cet utilisateur)."""


def _check_event_owner(cur, user_id, event_id):
    cur.execute("SELECT 1 FROM events WHERE id = %s AND user_id = %s", (event_id, user_id))
    if cur.fetchone() is None:
        raise LinkedEventNotFound(event_id)


def event_titles(user_id, ids):
    """{id: titre} des rendez-vous de cet utilisateur parmi `ids`."""
    ids = list({i for i in ids if i is not None})
    if not ids:
        return {}
    with cursor() as cur:
        cur.execute("SELECT id, title FROM events WHERE user_id = %s AND id = ANY(%s)", (user_id, ids))
        return dict(cur.fetchall())


def open_tasks_for_events(user_id, ids, limit_per_event=5):
    """{id de rendez-vous: [{"id", "title"}]} : tâches ouvertes de cet utilisateur liées à ces rendez-vous."""
    ids = list({i for i in ids if i is not None})
    if not ids:
        return {}
    with cursor() as cur:
        cur.execute(
            "SELECT event_id, id, title FROM tasks WHERE user_id = %s AND event_id = ANY(%s) "
            "AND status IN ('a_faire', 'en_cours') ORDER BY (due_at IS NULL), due_at, id",
            (user_id, ids),
        )
        found = {}
        for event_id, task_id, title in cur.fetchall():
            if len(found.setdefault(event_id, [])) < limit_per_event:
                found[event_id].append({"id": task_id, "title": title})
        return found


def _lock_tasks(cur, user_id):
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"tasks:{user_id}",))


def _open_count(cur, user_id):
    cur.execute(
        "SELECT count(*) FROM tasks WHERE user_id = %s AND status IN ('a_faire', 'en_cours')",
        (user_id,),
    )
    return cur.fetchone()[0]


def has_time(due_at):
    """Vrai si l'échéance a une heure précise. Une échéance « jour seul » vaut 23:59:59 (fuseau de FOX)."""
    return due_at is not None and (due_at.hour, due_at.minute, due_at.second) != (23, 59, 59)


def create_task(user_id, title, priority="normale", due_at=None, max_open=None, event_id=None):
    max_open = MAX_OPEN_TASKS if max_open is None else max_open
    with cursor() as cur:
        _lock_tasks(cur, user_id)
        if max_open and _open_count(cur, user_id) >= max_open:
            raise TaskLimit(max_open)
        if event_id is not None:
            _check_event_owner(cur, user_id, event_id)
        cur.execute(
            f"INSERT INTO tasks (user_id, title, priority, due_at, due_time, event_id) VALUES (%s, %s, %s, %s, %s, %s) "
            f"RETURNING {_TASK_COLUMNS}",  # noqa: S608 (colonnes fixes)
            (user_id, title, priority, due_at, has_time(due_at), event_id),
        )
        return _task(cur.fetchone())


def list_tasks(user_id, statuses=OPEN_STATUSES, limit=50):
    """En retard d'abord, puis par échéance, puis les tâches sans échéance (priorité haute en premier)."""
    with cursor() as cur:
        cur.execute(
            f"""
            SELECT {_TASK_COLUMNS} FROM tasks
            WHERE user_id = %s AND status = ANY(%s)
            ORDER BY (due_at IS NOT NULL AND due_at < now() AND status IN ('a_faire', 'en_cours')) DESC,
                     (due_at IS NULL), due_at,
                     CASE priority WHEN 'haute' THEN 0 WHEN 'normale' THEN 1 ELSE 2 END,
                     id
            LIMIT %s
            """,  # noqa: S608 (colonnes fixes)
            (user_id, list(statuses), limit),
        )
        return [_task(r) for r in cur.fetchall()]


def get_task(user_id, task_id):
    with cursor() as cur:
        cur.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = %s AND user_id = %s",  # noqa: S608
            (task_id, user_id),
        )
        row = cur.fetchone()
    return _task(row) if row else None


def update_task(user_id, task_id, title=None, priority=None, due_at=_UNSET, status=None, max_open=None, event_id=_UNSET):
    """Modifie une tâche de cet utilisateur. due_at=None efface l'échéance, event_id=None détache la tâche de son rendez-vous.
    None si introuvable."""
    max_open = MAX_OPEN_TASKS if max_open is None else max_open
    with cursor() as cur:
        _lock_tasks(cur, user_id)
        cur.execute("SELECT status FROM tasks WHERE id = %s AND user_id = %s FOR UPDATE", (task_id, user_id))
        current = cur.fetchone()
        if current is None:
            return None
        if status in OPEN_STATUSES and current[0] in CLOSED_STATUSES:
            if max_open and _open_count(cur, user_id) >= max_open:
                raise TaskLimit(max_open)
        sets, values = ["updated_at = now()"], []
        if title is not None:
            sets.append("title = %s")
            values.append(title)
        if priority is not None:
            sets.append("priority = %s")
            values.append(priority)
        if due_at is not _UNSET:
            sets.append("due_at = %s")
            values.append(due_at)
            sets.append("due_time = %s")
            values.append(has_time(due_at))
            sets.append("reminded_at = NULL")  # nouvelle échéance : nouveau rappel
            sets.append("push_reminded_at = NULL")
        if event_id is not _UNSET:
            if event_id is not None:
                _check_event_owner(cur, user_id, event_id)
            sets.append("event_id = %s")
            values.append(event_id)
        if status is not None:
            sets.append("status = %s")
            values.append(status)
            sets.append("done_at = now()" if status == "terminee" else "done_at = NULL")
            if status in OPEN_STATUSES and current[0] in CLOSED_STATUSES:
                sets.append("reminded_at = NULL")  # tâche rouverte : rappel de nouveau possible
                sets.append("push_reminded_at = NULL")
        cur.execute(
            f"UPDATE tasks SET {', '.join(sets)} WHERE id = %s AND user_id = %s "  # noqa: S608 (fragments fixes)
            f"RETURNING {_TASK_COLUMNS}",
            (*values, task_id, user_id),
        )
        return _task(cur.fetchone())


REMINDER_MAX_AGE_HOURS = 24  # un rappel manqué depuis plus longtemps (bot arrêté) n'est plus envoyé


_CHANNELS = {
    # canal : (marqueur « rappelé », marqueur « occurrence rappelée », condition sur l'utilisateur)
    "telegram": ("reminded_at", "reminded_for", "u.telegram_id IS NOT NULL"),
    "push": ("push_reminded_at", "push_reminded_for", "EXISTS (SELECT 1 FROM push_subscriptions s WHERE s.user_id = u.id)"),
}


def claim_due_reminders(limit=20, channel="telegram"):
    """Rappels à envoyer maintenant : tâches ouvertes dont l'heure est passée, pas encore rappelées.

    Chaque tâche n'est retournée qu'une fois (marquée dans la même opération), même si
    plusieurs processus interrogent en même temps. Chaque canal (Telegram, notifications push) a son marqueur.
    """
    done_col, _, user_cond = _CHANNELS[channel]
    with cursor() as cur:
        cur.execute(
            f"""
            UPDATE tasks t SET {done_col} = now()
            FROM users u
            WHERE t.id IN (
                    SELECT id FROM tasks
                    WHERE due_time AND {done_col} IS NULL AND status IN ('a_faire', 'en_cours')
                      AND due_at <= now() AND due_at > now() - make_interval(hours => %s)
                    ORDER BY due_at LIMIT %s FOR UPDATE SKIP LOCKED)
              AND u.id = t.user_id AND {user_cond} AND u.disabled_at IS NULL
            RETURNING t.id, t.title, t.due_at, u.telegram_id, t.user_id
            """,  # noqa: S608 (noms de colonnes tirés d'un dictionnaire fixe)
            (REMINDER_MAX_AGE_HOURS, limit),
        )
        return [{"id": r[0], "title": r[1], "due_at": r[2], "telegram_id": r[3], "user_id": r[4]} for r in cur.fetchall()]


def delete_task(user_id, task_id):
    with cursor() as cur:
        cur.execute("DELETE FROM tasks WHERE id = %s AND user_id = %s", (task_id, user_id))
        return cur.rowcount > 0


def purge_closed_tasks(days=None):
    """Supprime les tâches terminées ou annulées depuis plus de `days` jours (0 = jamais)."""
    days = TASK_RETENTION_DAYS if days is None else days
    if not days or days <= 0:
        return 0
    with cursor() as cur:
        cur.execute(
            "DELETE FROM tasks WHERE status IN ('terminee', 'annulee') "
            "AND updated_at < now() - make_interval(days => %s)",
            (days,),
        )
        return cur.rowcount


# --- Mémoire -----------------------------------------------------------------
class MemoryLimit(Exception):
    """Trop d'éléments mémorisés pour cet utilisateur."""


def _memory(row):
    return {"id": row[0], "content": row[1], "source": row[2], "created_at": row[3]}


def create_memory(user_id, content, source="user", max_items=None):
    """Mémorise un élément. Un élément identique (sans tenir compte de la casse) n'est pas dupliqué."""
    max_items = MAX_MEMORIES if max_items is None else max_items
    with cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"memories:{user_id}",))
        cur.execute(
            "SELECT id, content, source, created_at FROM memories "
            "WHERE user_id = %s AND lower(content) = lower(%s)",
            (user_id, content),
        )
        existing = cur.fetchone()
        if existing:
            return _memory(existing)
        cur.execute("SELECT count(*) FROM memories WHERE user_id = %s", (user_id,))
        if max_items and cur.fetchone()[0] >= max_items:
            raise MemoryLimit(max_items)
        cur.execute(
            "INSERT INTO memories (user_id, content, source) VALUES (%s, %s, %s) "
            "RETURNING id, content, source, created_at",
            (user_id, content, source),
        )
        return _memory(cur.fetchone())


def list_memories(user_id):
    """Du plus récent au plus ancien."""
    with cursor() as cur:
        cur.execute(
            "SELECT id, content, source, created_at FROM memories WHERE user_id = %s "
            "ORDER BY created_at DESC, id DESC",
            (user_id,),
        )
        return [_memory(r) for r in cur.fetchall()]


def get_memory(user_id, memory_id):
    with cursor() as cur:
        cur.execute(
            "SELECT id, content, source, created_at FROM memories WHERE id = %s AND user_id = %s",
            (memory_id, user_id),
        )
        row = cur.fetchone()
    return _memory(row) if row else None


def delete_memory(user_id, memory_id):
    with cursor() as cur:
        cur.execute("DELETE FROM memories WHERE id = %s AND user_id = %s", (memory_id, user_id))
        return cur.rowcount > 0


def delete_all_memories(user_id):
    with cursor() as cur:
        cur.execute("DELETE FROM memories WHERE user_id = %s", (user_id,))
        return cur.rowcount


# --- Briefing du matin ------------------------------------------------------------
BRIEFING_WINDOW_HOURS = 6  # un briefing manqué (bot arrêté) est encore envoyé pendant 6 h, puis sauté
DEFAULT_BRIEFING_TIME = "08:00"


def get_briefing(user_id):
    with cursor() as cur:
        cur.execute("SELECT enabled, send_time FROM briefing_settings WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return {"enabled": row[0], "time": row[1].strftime("%H:%M")} if row else {"enabled": False, "time": DEFAULT_BRIEFING_TIME}


def set_briefing(user_id, enabled=None, send_time=None, today=None):
    """Active/désactive le briefing et/ou change l'heure (« HH:MM »).

    `today` : jour local. Activer ou changer l'heure après l'heure choisie ne déclenche pas
    un envoi immédiat le même jour : le prochain briefing est celui de demain.
    """
    current = get_briefing(user_id)
    enabled = current["enabled"] if enabled is None else enabled
    send_time = current["time"] if send_time is None else send_time
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO briefing_settings (user_id, enabled, send_time, last_sent_on) VALUES (%s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET enabled = EXCLUDED.enabled, send_time = EXCLUDED.send_time,
                last_sent_on = COALESCE(EXCLUDED.last_sent_on, briefing_settings.last_sent_on)
            """,
            (user_id, enabled, send_time, today),
        )
    return get_briefing(user_id)


def claim_due_briefings(at, default_tz, limit=20):
    """Utilisateurs dont le briefing est dû (heure atteinte, pas encore envoyé aujourd'hui), chacun selon SON fuseau.

    `at` : instant courant (datetime avec fuseau). Chaque briefing n'est retourné qu'une fois par jour local :
    le jour d'envoi est enregistré dans la même opération.
    """
    local = "(%s::timestamptz AT TIME ZONE COALESCE(u2.timezone, %s))"
    with cursor() as cur:
        cur.execute(
            f"""
            UPDATE briefing_settings b SET last_sent_on = due.day
            FROM (SELECT b2.user_id, {local}::date AS day
                  FROM briefing_settings b2 JOIN users u2 ON u2.id = b2.user_id
                  WHERE b2.enabled AND u2.telegram_id IS NOT NULL AND u2.disabled_at IS NULL
                    AND b2.last_sent_on IS DISTINCT FROM {local}::date
                    AND b2.send_time <= {local}::time
                    AND {local}::time - b2.send_time <= make_interval(hours => %s)
                  ORDER BY b2.send_time LIMIT %s FOR UPDATE OF b2 SKIP LOCKED) due,
                 users u
            WHERE b.user_id = due.user_id AND u.id = due.user_id
            RETURNING u.id, u.telegram_id, u.role, u.timezone
            """,  # noqa: S608 (fragment SQL fixe)
            (at, default_tz, at, default_tz, at, default_tz, at, default_tz, BRIEFING_WINDOW_HOURS, limit),
        )
        return [{"user_id": r[0], "telegram_id": r[1], "role": r[2], "timezone": r[3]} for r in cur.fetchall()]


def get_user_timezone(user_id):
    with cursor() as cur:
        cur.execute("SELECT timezone FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return row[0] if row else None


def set_user_timezone(user_id, name):
    """Enregistre le fuseau (nom IANA déjà validé) ; None revient au fuseau par défaut de FOX."""
    with cursor() as cur:
        cur.execute("UPDATE users SET timezone = %s WHERE id = %s", (name, user_id))


# --- Journal des actions -------------------------------------------------------
JOURNAL_AUDIT_EVENTS = (
    "task_created", "task_updated", "task_deleted", "memory_added", "memory_deleted",
    "memory_cleared", "chat_deleted", "history_deleted", "mail_draft", "mail_improve", "mail_summary",
    "client_created", "client_updated", "client_deleted", "quote_created", "quote_status", "quote_deleted",
    "quote_pdf", "business_updated", "event_created", "event_updated", "event_deleted", "timezone_set",
    "egress", "privacy_settings", "privacy_consent", "privacy_grant", "privacy_grant_revoked", "privacy_held",
)


def journal_entries(user_id, limit=15):
    """Actions proposées à confirmer + actions directes de l'utilisateur, la plus récente d'abord.

    Chaque entrée : {"at", "kind", "status", "tool", "summary"}. Le journal d'audit ne contient jamais
    le texte des conversations ni des éléments de mémoire ; les résumés viennent des actions proposées.
    """
    with cursor() as cur:
        cur.execute(
            "SELECT created_at, tool, summary, status, undone_at FROM pending_actions "
            "WHERE user_id = %s ORDER BY created_at DESC, id DESC LIMIT %s",
            (user_id, limit),
        )
        entries = [
            {"at": r[0], "kind": "action", "status": "undone" if r[4] else r[3], "tool": r[1], "summary": r[2]}
            for r in cur.fetchall()
        ]
        cur.execute(
            "SELECT created_at, event FROM audit_log WHERE user_id = %s AND event = ANY(%s) "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (user_id, list(JOURNAL_AUDIT_EVENTS), limit),
        )
        entries += [
            {"at": r[0], "kind": "event", "status": r[1], "tool": None, "summary": None}
            for r in cur.fetchall()
        ]
    entries.sort(key=lambda e: e["at"], reverse=True)
    return entries[:limit]


# --- Journal d'audit ---------------------------------------------------------
def audit(user_id, event, tool=None, details=None):
    with cursor() as cur:
        cur.execute(
            "INSERT INTO audit_log (user_id, event, tool, details) VALUES (%s, %s, %s, %s)",
            (user_id, event, tool, Json(details or {})),
        )


# --- Actions en attente ------------------------------------------------------
def create_pending(user_id, tool, args, summary, ttl_minutes):
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO pending_actions (user_id, tool, args, summary, expires_at)
            VALUES (%s, %s, %s, %s, now() + make_interval(mins => %s))
            RETURNING id
            """,
            (user_id, tool, Json(args), summary, ttl_minutes),
        )
        return str(cur.fetchone()[0])


def list_pending(user_id, limit=10):
    """Actions en attente de confirmation et non expirées, les plus récentes d'abord."""
    with cursor() as cur:
        cur.execute(
            "SELECT id, summary, expires_at FROM pending_actions "
            "WHERE user_id = %s AND status = 'pending' AND expires_at > now() "
            "ORDER BY created_at DESC LIMIT %s",
            (user_id, limit),
        )
        return [{"id": str(r[0]), "summary": r[1], "expires_at": r[2].isoformat(timespec="seconds")} for r in cur.fetchall()]


def confirm_pending(action_id, user_id):
    """Passe l'action de 'pending' à 'confirmed' si elle est valide. Retourne (outil, args) ou None."""
    with cursor() as cur:
        cur.execute(
            """
            UPDATE pending_actions SET status = 'confirmed', resolved_at = now()
            WHERE id = %s AND user_id = %s AND status = 'pending' AND expires_at > now()
            RETURNING tool, args
            """,
            (action_id, user_id),
        )
        return cur.fetchone()


def cancel_pending(action_id, user_id):
    with cursor() as cur:
        cur.execute(
            """
            UPDATE pending_actions SET status = 'cancelled', resolved_at = now()
            WHERE id = %s AND user_id = %s AND status = 'pending'
            RETURNING tool
            """,
            (action_id, user_id),
        )
        return cur.fetchone()


def expire_pending(action_id, user_id):
    with cursor() as cur:
        cur.execute(
            """
            UPDATE pending_actions SET status = 'expired', resolved_at = now()
            WHERE id = %s AND user_id = %s AND status = 'pending' AND expires_at <= now()
            RETURNING tool
            """,
            (action_id, user_id),
        )
        return cur.fetchone()


def _dumps(value):
    return json.dumps(value, default=str)


def finish_pending(action_id, status, result=None):
    with cursor() as cur:
        cur.execute(
            """
            UPDATE pending_actions
            SET status = %s,
                result = %s,
                executed_at = CASE WHEN %s = 'executed' THEN now() ELSE executed_at END
            WHERE id = %s
            """,
            (status, None if result is None else Json(result, dumps=_dumps), status, action_id),
        )


# --- Annulation des actions exécutées ----------------------------------------
def last_executed(user_id, window_minutes, exclude_tool):
    """Dernière action exécutée, non annulée, dans la fenêtre de temps donnée."""
    with cursor() as cur:
        cur.execute(
            """
            SELECT id, tool, summary FROM pending_actions
            WHERE user_id = %s AND status = 'executed' AND undone_at IS NULL
              AND tool <> %s
              AND executed_at > now() - make_interval(mins => %s)
            ORDER BY executed_at DESC
            LIMIT 1
            """,
            (user_id, exclude_tool, window_minutes),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {"id": str(row[0]), "tool": row[1], "summary": row[2]}


def claim_undo(target_id):
    """Marque l'action comme annulée (une seule fois). Retourne ses données ou None."""
    with cursor() as cur:
        cur.execute(
            """
            UPDATE pending_actions SET undone_at = now()
            WHERE id = %s AND status = 'executed' AND undone_at IS NULL
            RETURNING user_id, tool, args, result
            """,
            (target_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {"user_id": row[0], "tool": row[1], "args": row[2], "result": row[3]}


def release_undo(target_id):
    with cursor() as cur:
        cur.execute(
            "UPDATE pending_actions SET undone_at = NULL WHERE id = %s", (target_id,)
        )


# --- Clients et devis (phase C) ---------------------------------------------------
MAX_CLIENTS = int(os.environ.get("MAX_CLIENTS", "200"))
MAX_QUOTES = int(os.environ.get("MAX_QUOTES", "500"))


class ClientLimit(Exception):
    """Trop de clients pour cet utilisateur."""


class QuoteLimit(Exception):
    """Trop de devis pour cet utilisateur."""


class DuplicateClient(Exception):
    """Un client du même nom existe déjà (sans tenir compte de la casse)."""


class QuoteLocked(Exception):
    """Opération refusée à cause du statut du devis."""


_CLIENT_COLUMNS = "id, name, phone, email, address, notes, created_at, updated_at"
CLIENT_FIELDS = ("name", "phone", "email", "address", "notes")


def _client(row):
    return {
        "id": row[0], "name": row[1], "phone": row[2], "email": row[3], "address": row[4],
        "notes": row[5], "created_at": row[6], "updated_at": row[7],
    }


def _lock_clients(cur, user_id):
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"clients:{user_id}",))


def create_client(user_id, name, phone=None, email=None, address=None, notes=None, max_clients=None):
    max_clients = MAX_CLIENTS if max_clients is None else max_clients
    with cursor() as cur:
        _lock_clients(cur, user_id)
        cur.execute("SELECT 1 FROM clients WHERE user_id = %s AND lower(name) = lower(%s)", (user_id, name))
        if cur.fetchone():
            raise DuplicateClient(name)
        cur.execute("SELECT count(*) FROM clients WHERE user_id = %s", (user_id,))
        if max_clients and cur.fetchone()[0] >= max_clients:
            raise ClientLimit(max_clients)
        cur.execute(
            f"INSERT INTO clients (user_id, name, phone, email, address, notes) VALUES (%s, %s, %s, %s, %s, %s) "
            f"RETURNING {_CLIENT_COLUMNS}",  # noqa: S608 (colonnes fixes)
            (user_id, name, phone, email, address, notes),
        )
        return _client(cur.fetchone())


def _like(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def list_clients(user_id, query=None, limit=50):
    """Clients de cet utilisateur par ordre alphabétique ; `query` filtre sur le nom (sous-chaîne)."""
    with cursor() as cur:
        if query:
            cur.execute(
                f"SELECT {_CLIENT_COLUMNS} FROM clients WHERE user_id = %s AND name ILIKE %s "  # noqa: S608
                "ORDER BY lower(name), id LIMIT %s",
                (user_id, _like(query), limit),
            )
        else:
            cur.execute(
                f"SELECT {_CLIENT_COLUMNS} FROM clients WHERE user_id = %s ORDER BY lower(name), id LIMIT %s",  # noqa: S608
                (user_id, limit),
            )
        return [_client(r) for r in cur.fetchall()]


def get_client(user_id, client_id):
    with cursor() as cur:
        cur.execute(
            f"SELECT {_CLIENT_COLUMNS} FROM clients WHERE id = %s AND user_id = %s",  # noqa: S608
            (client_id, user_id),
        )
        row = cur.fetchone()
    return _client(row) if row else None


def find_clients(user_id, name):
    """Correspondance exacte (casse ignorée) si elle existe, sinon tous les noms contenant le texte."""
    with cursor() as cur:
        cur.execute(
            f"SELECT {_CLIENT_COLUMNS} FROM clients WHERE user_id = %s AND lower(name) = lower(%s)",  # noqa: S608
            (user_id, name),
        )
        row = cur.fetchone()
    if row:
        return [_client(row)]
    return list_clients(user_id, name, limit=10)


def update_client(user_id, client_id, **changes):
    """Modifie des champs d'un client (None efface un champ facultatif). None si introuvable."""
    fields = [f for f in CLIENT_FIELDS if f in changes]
    if not fields:
        return get_client(user_id, client_id)
    with cursor() as cur:
        _lock_clients(cur, user_id)
        if "name" in changes:
            cur.execute(
                "SELECT 1 FROM clients WHERE user_id = %s AND lower(name) = lower(%s) AND id <> %s",
                (user_id, changes["name"], client_id),
            )
            if cur.fetchone():
                raise DuplicateClient(changes["name"])
        sets = ", ".join(f"{f} = %s" for f in fields)  # noms de colonnes issus de CLIENT_FIELDS uniquement
        cur.execute(
            f"UPDATE clients SET {sets}, updated_at = now() WHERE id = %s AND user_id = %s "  # noqa: S608
            f"RETURNING {_CLIENT_COLUMNS}",
            [changes[f] for f in fields] + [client_id, user_id],
        )
        row = cur.fetchone()
    return _client(row) if row else None


def delete_client(user_id, client_id):
    """Supprime la fiche ; les devis existants gardent le nom du client."""
    with cursor() as cur:
        cur.execute("DELETE FROM clients WHERE id = %s AND user_id = %s", (client_id, user_id))
        return cur.rowcount > 0


_QUOTE_COLUMNS = "id, client_id, client_name, number, status, currency, vat_rate, notes, created_at, updated_at, archived_at"


def _quote(row, lines=()):
    return {
        "id": row[0], "client_id": row[1], "client_name": row[2], "number": row[3], "status": row[4],
        "currency": row[5], "vat_rate": row[6], "notes": row[7], "created_at": row[8], "updated_at": row[9],
        "archived_at": row[10], "lines": list(lines),
    }


def _quote_lines(cur, quote_ids):
    cur.execute(
        "SELECT quote_id, description, quantity, unit_price FROM quote_lines "
        "WHERE quote_id = ANY(%s) ORDER BY quote_id, position",
        (list(quote_ids),),
    )
    grouped = {}
    for quote_id, description, quantity, unit_price in cur.fetchall():
        grouped.setdefault(quote_id, []).append(
            {"description": description, "quantity": quantity, "unit_price": unit_price}
        )
    return grouped


def create_quote(user_id, client_id, client_name, lines, vat_rate, currency, notes=None, max_quotes=None, year=None):
    """Crée un devis et son numéro (DV-AAAA-NNN, continu par année). `year` : pour les tests."""
    max_quotes = MAX_QUOTES if max_quotes is None else max_quotes
    with cursor() as cur:
        _lock_clients(cur, user_id)
        cur.execute("SELECT count(*) FROM quotes WHERE user_id = %s", (user_id,))
        if max_quotes and cur.fetchone()[0] >= max_quotes:
            raise QuoteLimit(max_quotes)
        if year is None:
            cur.execute("SELECT extract(year FROM now() AT TIME ZONE %s)::int", (os.environ.get("TIMEZONE", "UTC"),))
            year = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO quote_counters (user_id, year, last_seq) VALUES (%s, %s, 1) "
            "ON CONFLICT (user_id, year) DO UPDATE SET last_seq = quote_counters.last_seq + 1 RETURNING last_seq",
            (user_id, year),
        )
        number = f"DV-{year}-{cur.fetchone()[0]:03d}"
        cur.execute(
            f"INSERT INTO quotes (user_id, client_id, client_name, number, currency, vat_rate, notes) "  # noqa: S608
            f"VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING {_QUOTE_COLUMNS}",
            (user_id, client_id, client_name, number, currency, vat_rate, notes),
        )
        row = cur.fetchone()
        for position, line in enumerate(lines, start=1):
            cur.execute(
                "INSERT INTO quote_lines (quote_id, position, description, quantity, unit_price) "
                "VALUES (%s, %s, %s, %s, %s)",
                (row[0], position, line["description"], line["quantity"], line["unit_price"]),
            )
        return _quote(row, _quote_lines(cur, [row[0]]).get(row[0], []))


def get_quote(user_id, ref):
    """Un devis par numéro complet (DV-2026-003, casse ignorée) ou par numéro d'ordre de l'année en cours (3)."""
    ref = str(ref).strip()
    with cursor() as cur:
        if ref.isdigit():
            cur.execute("SELECT extract(year FROM now() AT TIME ZONE %s)::int", (os.environ.get("TIMEZONE", "UTC"),))
            ref = f"DV-{cur.fetchone()[0]}-{int(ref):03d}"
        cur.execute(
            f"SELECT {_QUOTE_COLUMNS} FROM quotes WHERE user_id = %s AND upper(number) = upper(%s)",  # noqa: S608
            (user_id, ref),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return _quote(row, _quote_lines(cur, [row[0]]).get(row[0], []))


def list_quotes(user_id, status=None, limit=20, archived=False):
    """Devis récents d'abord, avec leurs lignes (pour calculer les totaux).

    Par défaut les devis archivés sont exclus ; `archived=True` ne retourne que les devis archivés.
    """
    with cursor() as cur:
        cur.execute(
            f"SELECT {_QUOTE_COLUMNS} FROM quotes WHERE user_id = %s AND (%s::text IS NULL OR status = %s) "  # noqa: S608
            "AND (archived_at IS NOT NULL) = %s ORDER BY created_at DESC, id DESC LIMIT %s",
            (user_id, status, status, archived, limit),
        )
        rows = cur.fetchall()
        grouped = _quote_lines(cur, [r[0] for r in rows]) if rows else {}
        return [_quote(r, grouped.get(r[0], [])) for r in rows]


def set_quote_status(user_id, ref, status):
    quote = get_quote(user_id, ref)
    if quote is None:
        return None
    with cursor() as cur:
        cur.execute(
            "UPDATE quotes SET status = %s, updated_at = now() WHERE id = %s AND user_id = %s",
            (status, quote["id"], user_id),
        )
    return get_quote(user_id, quote["number"])


def set_quote_archived(user_id, ref, archived):
    """Archive ou désarchive un devis (quel que soit son statut). None si introuvable."""
    quote = get_quote(user_id, ref)
    if quote is None:
        return None
    with cursor() as cur:
        cur.execute(
            "UPDATE quotes SET archived_at = CASE WHEN %s THEN COALESCE(archived_at, now()) ELSE NULL END, "
            "updated_at = now() WHERE id = %s AND user_id = %s",
            (bool(archived), quote["id"], user_id),
        )
    return get_quote(user_id, quote["number"])


def delete_quote(user_id, ref):
    """Supprime un brouillon ou un devis refusé ; un devis envoyé ou accepté est conservé."""
    quote = get_quote(user_id, ref)
    if quote is None:
        return None
    if quote["status"] in ("envoye", "accepte"):
        raise QuoteLocked(quote["status"])
    with cursor() as cur:
        cur.execute("DELETE FROM quotes WHERE id = %s AND user_id = %s", (quote["id"], user_id))
    return quote


# --- Profil d'entreprise (phase C3) ---------------------------------------------
def get_business(user_id):
    with cursor() as cur:
        cur.execute("SELECT name, phone, email, address, tax_id FROM business_profiles WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    if row is None:
        return None
    return {"name": row[0], "phone": row[1], "email": row[2], "address": row[3], "tax_id": row[4]}


def set_business(user_id, name, phone=None, email=None, address=None, tax_id=None):
    with cursor() as cur:
        cur.execute(
            "INSERT INTO business_profiles (user_id, name, phone, email, address, tax_id) VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET name = EXCLUDED.name, phone = EXCLUDED.phone, email = EXCLUDED.email, "
            "address = EXCLUDED.address, tax_id = EXCLUDED.tax_id, updated_at = now()",
            (user_id, name, phone, email, address, tax_id),
        )
    return get_business(user_id)


def delete_business(user_id):
    with cursor() as cur:
        cur.execute("DELETE FROM business_profiles WHERE user_id = %s", (user_id,))
        return cur.rowcount > 0


# --- Agenda interne (phase B5) ------------------------------------------------------
MAX_UPCOMING_EVENTS = int(os.environ.get("MAX_UPCOMING_EVENTS", "200"))
EVENT_RETENTION_DAYS = int(os.environ.get("EVENT_RETENTION_DAYS", "60"))  # rendez-vous passés ; 0 = jamais
EVENT_REMINDER_MAX_AGE_MINUTES = 10


class EventLimit(Exception):
    """Trop de rendez-vous à venir pour cet utilisateur."""


_EVENT_COLUMNS = (
    "id, title, start_at, end_at, location, created_at, updated_at, "
    "recurrence, recurrence_until, skipped_days, series_tz"
)


def _event(row):
    return {
        "id": row[0], "title": row[1], "start_at": row[2], "end_at": row[3], "location": row[4],
        "created_at": row[5], "updated_at": row[6],
        "recurrence": row[7], "recurrence_until": row[8], "skipped_days": row[9] or [], "series_tz": row[10],
    }


def _lock_events(cur, user_id):
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"events:{user_id}",))


def create_event(user_id, title, start_at, end_at, location=None, max_upcoming=None,
                 recurrence=None, until=None, tz_name=None):
    """Crée un rendez-vous (ou une série : `recurrence` daily|weekdays|weekly|monthly, `until` dernier jour inclus)."""
    max_upcoming = MAX_UPCOMING_EVENTS if max_upcoming is None else max_upcoming
    with cursor() as cur:
        _lock_events(cur, user_id)
        cur.execute(
            "SELECT count(*) FROM events WHERE user_id = %s AND (end_at > now() OR "
            "(recurrence IS NOT NULL AND (recurrence_until IS NULL OR recurrence_until >= current_date - 1)))",
            (user_id,),
        )
        if max_upcoming and cur.fetchone()[0] >= max_upcoming:
            raise EventLimit(max_upcoming)
        cur.execute(
            f"INSERT INTO events (user_id, title, start_at, end_at, location, recurrence, recurrence_until, series_tz) "  # noqa: S608
            f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_EVENT_COLUMNS}",
            (user_id, title, start_at, end_at, location, recurrence, until, tz_name if recurrence else None),
        )
        return _event(cur.fetchone())


def list_events(user_id, start, end, limit=100):
    """Rendez-vous qui touchent la période [start, end[, dans l'ordre chronologique.

    Une série apparaît une fois par occurrence (même `id`, `occurrence` = jour local de l'occurrence)."""
    with cursor() as cur:
        cur.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE user_id = %s AND recurrence IS NULL "  # noqa: S608
            "AND start_at < %s AND end_at > %s ORDER BY start_at, id LIMIT %s",
            (user_id, end, start, limit),
        )
        items = [_event(r) for r in cur.fetchall()]
        cur.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE user_id = %s AND recurrence IS NOT NULL "  # noqa: S608
            "AND start_at < %s AND (recurrence_until IS NULL OR recurrence_until >= (%s::timestamptz - interval '2 days')::date) "
            "ORDER BY start_at, id LIMIT %s",
            (user_id, end, start, MAX_UPCOMING_EVENTS or 200),
        )
        series = [_event(r) for r in cur.fetchall()]
    import agenda  # import local : agenda dépend de tools, pas de db

    for event in series:
        items.extend(agenda.occurrences(event, start, end))
    items.sort(key=lambda e: (e["start_at"], e["id"]))
    return items[:limit]


def find_conflicts(user_id, start, end, exclude_id=None):
    """Rendez-vous (et occurrences de séries) de cet utilisateur qui chevauchent [start, end[ (un rendez-vous qui finit
    quand l'autre commence ne chevauche pas). `exclude_id` écarte un rendez-vous ou toute une série."""
    return [e for e in list_events(user_id, start, end, limit=50) if exclude_id is None or e["id"] != exclude_id]


def get_event(user_id, event_id):
    with cursor() as cur:
        cur.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE id = %s AND user_id = %s",  # noqa: S608
            (event_id, user_id),
        )
        row = cur.fetchone()
    return _event(row) if row else None


def update_event(user_id, event_id, title=None, start_at=None, end_at=None, location=_UNSET,
                 recurrence=_UNSET, until=_UNSET, tz_name=None):
    """Modifie un rendez-vous de cet utilisateur (location=None efface le lieu ; recurrence=None arrête la répétition
    et efface ses réglages). None si introuvable.

    Un changement d'horaire ou de répétition remet le rappel à zéro. Pour une série, start_at/end_at sont ceux de la
    première occurrence, interprétés dans le fuseau `tz_name`.
    """
    with cursor() as cur:
        _lock_events(cur, user_id)
        cur.execute(
            "SELECT start_at, end_at, recurrence FROM events WHERE id = %s AND user_id = %s FOR UPDATE", (event_id, user_id)
        )
        current = cur.fetchone()
        if current is None:
            return None
        new_start = current[0] if start_at is None else start_at
        new_end = current[1] if end_at is None else end_at
        moved = (new_start, new_end) != (current[0], current[1])
        sets = ["title = COALESCE(%s, title)", "start_at = %s", "end_at = %s", "updated_at = now()"]
        values = [title, new_start, new_end]
        if location is not _UNSET:
            sets.append("location = %s")
            values.append(location)
        new_rule = current[2]
        if recurrence is not _UNSET:
            new_rule = recurrence
            sets.append("recurrence = %s")
            values.append(recurrence)
            if recurrence is None:
                sets += ["recurrence_until = NULL", "skipped_days = '{}'", "series_tz = NULL"]
            else:
                if current[2] != recurrence:
                    sets.append("skipped_days = '{}'")
                sets.append("series_tz = COALESCE(%s, series_tz)")
                values.append(tz_name)
        elif moved and current[2] and tz_name:
            sets.append("series_tz = %s")
            values.append(tz_name)
        if until is not _UNSET and new_rule:
            sets.append("recurrence_until = %s")
            values.append(until)
        if moved or recurrence is not _UNSET or until is not _UNSET:
            sets += ["reminded_at = NULL", "reminded_for = NULL", "push_reminded_at = NULL", "push_reminded_for = NULL"]
        cur.execute(
            f"UPDATE events SET {', '.join(sets)} WHERE id = %s AND user_id = %s RETURNING {_EVENT_COLUMNS}",  # noqa: S608
            (*values, event_id, user_id),
        )
        return _event(cur.fetchone())


def skip_occurrence(user_id, event_id, day):
    """Supprime UNE occurrence d'une série (jour local, objet date). False si ce jour n'est pas une occurrence."""
    import agenda
    from tools import TZ, valid_zone

    with cursor() as cur:
        _lock_events(cur, user_id)
        cur.execute(f"SELECT {_EVENT_COLUMNS} FROM events WHERE id = %s AND user_id = %s FOR UPDATE", (event_id, user_id))  # noqa: S608
        row = cur.fetchone()
        if row is None or row[7] is None:
            return False
        event = _event(row)
        zone = valid_zone(event["series_tz"]) or TZ
        begin = datetime(day.year, day.month, day.day, tzinfo=zone)
        if not agenda.occurrences(event, begin, begin + timedelta(days=1)):
            return False
        cur.execute("UPDATE events SET skipped_days = array_append(skipped_days, %s) WHERE id = %s", (day, event_id))
        return True


def delete_event(user_id, event_id):
    with cursor() as cur:
        cur.execute("DELETE FROM events WHERE id = %s AND user_id = %s", (event_id, user_id))
        return cur.rowcount > 0


def purge_old_events(days=None):
    """Supprime les rendez-vous terminés depuis plus de `days` jours (0 = jamais)."""
    days = EVENT_RETENTION_DAYS if days is None else days
    if not days or days <= 0:
        return 0
    with cursor() as cur:
        cur.execute(
            "DELETE FROM events WHERE (recurrence IS NULL AND end_at < now() - make_interval(days => %s)) "
            "OR (recurrence IS NOT NULL AND recurrence_until IS NOT NULL "
            "AND recurrence_until < (now() - make_interval(days => %s))::date)",
            (days, days),
        )
        return cur.rowcount


def claim_due_event_reminders(lead_minutes, limit=20, channel="telegram"):
    """Rendez-vous à rappeler maintenant : l'heure de rappel (début moins `lead_minutes`) est passée, le rendez-vous
    n'a pas commencé depuis plus de 10 minutes, et le rendez-vous existait déjà avant cette heure de rappel
    (créer un rendez-vous pour dans 10 minutes ne déclenche pas de rappel immédiat). Chacun n'est rendu qu'une fois.

    Pour une série, chaque occurrence est rappelée une fois (la plus proche d'abord)."""
    if not lead_minutes or lead_minutes <= 0:
        return []
    done_col, _, user_cond = _CHANNELS[channel]
    with cursor() as cur:
        cur.execute(
            f"""
            UPDATE events e SET {done_col} = now()
            FROM users u
            WHERE e.id IN (
                    SELECT id FROM events
                    WHERE recurrence IS NULL AND {done_col} IS NULL
                      AND start_at - make_interval(mins => %s) <= now()
                      AND start_at > now() - make_interval(mins => %s)
                      AND updated_at <= start_at - make_interval(mins => %s)
                    ORDER BY start_at LIMIT %s FOR UPDATE SKIP LOCKED)
              AND u.id = e.user_id AND {user_cond} AND u.disabled_at IS NULL
            RETURNING e.id, e.title, e.start_at, e.end_at, e.location, u.telegram_id, u.timezone, e.user_id
            """,  # noqa: S608 (noms de colonnes tirés d'un dictionnaire fixe)
            (lead_minutes, EVENT_REMINDER_MAX_AGE_MINUTES, lead_minutes, limit),
        )
        reminders = [
            {"id": r[0], "title": r[1], "start_at": r[2], "end_at": r[3], "location": r[4], "telegram_id": r[5],
             "timezone": r[6], "user_id": r[7]}
            for r in cur.fetchall()
        ]
    reminders += _claim_series_reminders(lead_minutes, limit, channel)
    return _with_linked_tasks(reminders)


def _claim_series_reminders(lead_minutes, limit, channel="telegram"):
    import agenda

    _, for_col, user_cond = _CHANNELS[channel]

    lead = timedelta(minutes=lead_minutes)
    max_age = timedelta(minutes=EVENT_REMINDER_MAX_AGE_MINUTES)
    claimed = []
    columns = ", ".join("e." + c.strip() for c in _EVENT_COLUMNS.split(","))
    with cursor() as cur:
        cur.execute("SELECT now()")
        now = cur.fetchone()[0]
        cur.execute(
            f"SELECT {columns}, e.{for_col}, u.telegram_id, u.timezone, e.user_id "  # noqa: S608
            "FROM events e JOIN users u ON u.id = e.user_id "
            f"WHERE e.recurrence IS NOT NULL AND {user_cond} AND u.disabled_at IS NULL "
            "AND e.start_at <= now() + make_interval(mins => %s) "
            "AND (e.recurrence_until IS NULL OR e.recurrence_until >= current_date - 1) "
            "ORDER BY e.id LIMIT 500 FOR UPDATE OF e SKIP LOCKED",
            (lead_minutes,),
        )
        for row in cur.fetchall():
            if len(claimed) >= limit:
                break
            event, reminded_for, telegram_id, zone, owner = _event(row[:11]), row[11], row[12], row[13], row[14]
            due = [
                o for o in agenda.occurrences(event, now - max_age, now + lead + timedelta(seconds=1))
                if o["start_at"] > now - max_age and o["start_at"] - lead <= now
                and (reminded_for is None or o["start_at"] > reminded_for)
                and event["updated_at"] <= o["start_at"] - lead
            ]
            if not due:
                continue
            occurrence = min(due, key=lambda o: o["start_at"])
            cur.execute(f"UPDATE events SET {for_col} = %s WHERE id = %s", (occurrence["start_at"], event["id"]))  # noqa: S608
            claimed.append({
                "id": event["id"], "title": event["title"], "start_at": occurrence["start_at"], "end_at": occurrence["end_at"],
                "location": event["location"], "telegram_id": telegram_id, "timezone": zone, "user_id": owner,
                "recurrence": event["recurrence"], "recurrence_until": event["recurrence_until"],
                "occurrence": occurrence["occurrence"],
            })
    return claimed


def _with_linked_tasks(reminders):
    """Ajoute à chaque rappel les tâches ouvertes liées à son rendez-vous (clé « tasks » : liste de titres)."""
    for reminder in reminders:
        with cursor() as cur:
            cur.execute(
                "SELECT t.title FROM tasks t JOIN events e ON e.id = t.event_id AND e.user_id = t.user_id "
                "WHERE t.event_id = %s AND t.status IN ('a_faire', 'en_cours') ORDER BY (t.due_at IS NULL), t.due_at, t.id LIMIT 5",
                (reminder["id"],),
            )
            reminder["tasks"] = [r[0] for r in cur.fetchall()]
    return reminders


# --- Voix (synthèse vocale) ---------------------------------------------------------------
def voice_used(user_id):
    """Caractères déjà envoyés à la synthèse vocale aujourd'hui (UTC)."""
    with cursor() as cur:
        cur.execute(
            "SELECT chars FROM voice_usage WHERE user_id = %s AND day = (now() AT TIME ZONE 'utc')::date",
            (user_id,),
        )
        row = cur.fetchone()
    return row[0] if row else 0


def reserve_voice_chars(user_id, chars, limit):
    """Réserve `chars` caractères pour aujourd'hui. Retourne False (sans rien compter) si le plafond serait dépassé."""
    if chars > limit:
        return False
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO voice_usage (user_id, day, chars)
            VALUES (%s, (now() AT TIME ZONE 'utc')::date, %s)
            ON CONFLICT (user_id, day) DO UPDATE SET chars = voice_usage.chars + EXCLUDED.chars
            WHERE voice_usage.chars + EXCLUDED.chars <= %s
            RETURNING chars
            """,
            (user_id, chars, limit),
        )
        return cur.fetchone() is not None


def release_voice_chars(user_id, chars):
    """Rend les caractères réservés quand la synthèse a échoué."""
    with cursor() as cur:
        cur.execute(
            "UPDATE voice_usage SET chars = GREATEST(chars - %s, 0) WHERE user_id = %s AND day = (now() AT TIME ZONE 'utc')::date",
            (chars, user_id),
        )


def get_voice_settings(user_id):
    with cursor() as cur:
        cur.execute("SELECT voice, speed FROM voice_settings WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return {"voice": row[0], "speed": float(row[1])} if row else {"voice": None, "speed": 1.0}


def set_voice_settings(user_id, voice, speed):
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO voice_settings (user_id, voice, speed) VALUES (%s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET voice = EXCLUDED.voice, speed = EXCLUDED.speed, updated_at = now()
            """,
            (user_id, voice, speed),
        )
