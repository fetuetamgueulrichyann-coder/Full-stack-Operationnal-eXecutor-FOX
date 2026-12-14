"""Accès à la base pour la confidentialité : réglages, autorisations, messages retenus.

Phase 1a : ces fonctions existent et sont testées, mais le flux de FOX ne les appelle pas encore (sauf le
nettoyage périodique). Règles garanties ici, côté serveur :
- l'expiration est calculée par le serveur (jamais par le client) et plafonnée par le code ;
- une autorisation « message » est liée à UNE opération : tous les tours d'outils de cette opération la
  partagent, une autre opération ne peut pas l'utiliser ; la première utilisation la marque « consommée » ;
- une autorisation ne couvre jamais qu'un seul fournisseur et qu'une seule catégorie ;
- la validité est relue en base à chaque utilisation (aucun cache) : une révocation prend effet au prochain appel.
"""
import hashlib
import hmac
import logging
import os
import uuid
from datetime import timedelta

from psycopg2.extras import Json

import db
import privacy
import providers

log = logging.getLogger("privacy_store")

SETTING_FIELDS = ("level", "preferred_provider", "notification_detail")


class GrantError(ValueError):
    """Demande d'autorisation invalide (fournisseur, catégorie, portée ou cible incohérents)."""


# --- Réglages ----------------------------------------------------------------
def default_settings():
    return {
        "level": privacy.DEFAULT_LEVEL,
        "preferred_provider": None,
        "notification_detail": "discret",
        "consent_version": None,
        "consent_at": None,
        "consented": False,
    }


def get_settings(user_id):
    """Réglages de l'utilisateur ; sans ligne : niveau Protégé, sans consentement."""
    with db.cursor() as cur:
        cur.execute(
            "SELECT level, preferred_provider, notification_detail, consent_version, consent_at "
            "FROM privacy_settings WHERE user_id = %s",
            (user_id,),
        )
        row = cur.fetchone()
    if row is None:
        return default_settings()
    return {
        "level": row[0], "preferred_provider": row[1], "notification_detail": row[2],
        "consent_version": row[3], "consent_at": row[4], "consented": row[3] is not None,
    }


def save_settings(user_id, **fields):
    """Met à jour un ou plusieurs réglages (validés). Retourne les réglages complets."""
    unknown = set(fields) - set(SETTING_FIELDS)
    if unknown:
        raise GrantError("réglage inconnu : " + ", ".join(sorted(unknown)))
    if "level" in fields and fields["level"] not in privacy.LEVELS:
        raise GrantError("niveau invalide")
    if "preferred_provider" in fields and fields["preferred_provider"] not in (None, "gemini", "groq"):
        raise GrantError("fournisseur invalide")
    if "notification_detail" in fields and fields["notification_detail"] not in privacy.NOTIFICATION_DETAILS:
        raise GrantError("détail de notification invalide")
    with db.cursor() as cur:
        cur.execute("INSERT INTO privacy_settings (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING", (user_id,))
        for key, value in fields.items():
            cur.execute(f"UPDATE privacy_settings SET {key} = %s, updated_at = now() WHERE user_id = %s", (value, user_id))  # noqa: S608 (clé validée ci-dessus)
    return get_settings(user_id)


def record_consent(user_id, version):
    with db.cursor() as cur:
        cur.execute("INSERT INTO privacy_settings (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING", (user_id,))
        cur.execute(
            "UPDATE privacy_settings SET consent_version = %s, consent_at = now(), updated_at = now() WHERE user_id = %s",
            (version, user_id),
        )
    return get_settings(user_id)


# --- Autorisations -------------------------------------------------------------
def _check_target(cur, user_id, chat_id, file_id):
    if chat_id is not None:
        cur.execute("SELECT 1 FROM chats WHERE id = %s AND user_id = %s", (chat_id, user_id))
        if cur.fetchone() is None:
            raise GrantError("conversation introuvable pour cet utilisateur")
    if file_id is not None:
        cur.execute("SELECT 1 FROM files WHERE id = %s::uuid AND user_id = %s", (str(file_id), user_id))
        if cur.fetchone() is None:
            raise GrantError("fichier introuvable pour cet utilisateur")


def create_grant(user_id, provider, category, scope, *, chat_id=None, file_id=None, operation_id=None):
    """Crée une autorisation (action explicite de l'utilisateur, jamais décidée par le modèle). Retourne son id."""
    if providers.get(provider) is None:
        raise GrantError("fournisseur inconnu")
    if category not in privacy.GRANT_CATEGORIES:
        raise GrantError("catégorie inconnue")
    if scope == "conversation":
        if chat_id is None:
            raise GrantError("une autorisation de conversation exige la conversation")
        ttl = privacy.MAX_CONVERSATION_GRANT
    elif scope == "message":
        if not operation_id:
            raise GrantError("une autorisation de message exige l'opération")
        ttl = privacy.MESSAGE_GRANT_TTL
    else:
        raise GrantError("portée inconnue")
    if (category == privacy.FICHIER) != (file_id is not None):
        raise GrantError("une autorisation de fichier exige le fichier, et seulement elle")
    with db.cursor() as cur:
        _check_target(cur, user_id, chat_id, file_id)
        cur.execute(
            """
            INSERT INTO data_grants (user_id, provider, category, scope, chat_id, file_id, operation_id, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s::uuid, %s, now() + %s)
            RETURNING id
            """,
            (user_id, provider, category, scope, chat_id, None if file_id is None else str(file_id), operation_id, ttl),
        )
        return cur.fetchone()[0]


def use_grant(user_id, provider, category, *, operation_id, chat_id=None, file_id=None):
    """Cherche une autorisation valide pour CET appel sortant et l'utilise. Retourne son id, ou None.

    Valide = non révoquée, non expirée, même utilisateur, fournisseur, catégorie (et fichier), et :
    - « message » : liée à cette opération (les tours d'outils suivants de la même opération passent) ;
    - « conversation » : liée à cette conversation.
    La première utilisation d'une autorisation « message » la marque consommée (date conservée) ; une
    autre opération ne la retrouve jamais. Le tout en une seule instruction atomique.
    """
    with db.cursor() as cur:
        cur.execute(
            """
            WITH g AS (
                SELECT id FROM data_grants
                WHERE user_id = %(user)s AND provider = %(provider)s AND category = %(category)s
                  AND revoked_at IS NULL AND expires_at > now()
                  AND file_id IS NOT DISTINCT FROM %(file)s::uuid
                  AND ((scope = 'message' AND operation_id = %(operation)s)
                    OR (scope = 'conversation' AND chat_id IS NOT NULL AND chat_id = %(chat)s))
                ORDER BY (scope = 'message') DESC, id
                LIMIT 1
                FOR UPDATE
            )
            UPDATE data_grants d
            SET consumed_at = CASE WHEN d.scope = 'message' THEN COALESCE(d.consumed_at, now()) ELSE NULL END
            FROM g WHERE d.id = g.id
            RETURNING d.id
            """,
            {
                "user": user_id, "provider": provider, "category": category, "operation": operation_id,
                "chat": chat_id, "file": None if file_id is None else str(file_id),
            },
        )
        row = cur.fetchone()
    return row[0] if row else None


def covered_categories(user_id, provider, *, operation_id, chat_id=None):
    """Catégories (hors fichier) couvertes par une autorisation valide, sans rien consommer."""
    with db.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT category FROM data_grants
            WHERE user_id = %s AND provider = %s AND category <> 'fichier'
              AND revoked_at IS NULL AND expires_at > now()
              AND ((scope = 'message' AND operation_id = %s) OR (scope = 'conversation' AND chat_id IS NOT NULL AND chat_id = %s))
            """,
            (user_id, provider, operation_id, chat_id),
        )
        return {r[0] for r in cur.fetchall()}


def covered_files(user_id, provider, *, operation_id, chat_id=None):
    """Identifiants (texte) des fichiers couverts par une autorisation valide pour ce fournisseur, sans rien consommer."""
    with db.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT file_id::text FROM data_grants
            WHERE user_id = %s AND provider = %s AND category = 'fichier' AND file_id IS NOT NULL
              AND revoked_at IS NULL AND expires_at > now()
              AND ((scope = 'message' AND operation_id = %s) OR (scope = 'conversation' AND chat_id IS NOT NULL AND chat_id = %s))
            """,
            (user_id, provider, operation_id, chat_id),
        )
        return {r[0] for r in cur.fetchall()}


def fingerprint(kind, text):
    """Empreinte du texte d'une demande sans conversation (courrier, voix), pour lier une autorisation à CE texte.

    HMAC-SHA256 avec un secret du serveur : ce n'est pas le contenu, et on ne peut pas le retrouver sans le secret."""
    key = (os.environ.get("FOX_SERVICE_TOKEN") or os.environ.get("DATABASE_URL") or "fox").encode()
    return hmac.new(key, f"{kind}\x00{text}".encode(), hashlib.sha256).hexdigest()


STANDALONE_LEASE = timedelta(minutes=2)


def claim_operation(user_id, operation_id, fp):
    """Prend l'opération pour UN envoi (atomique) : faux si l'opération n'existe plus, si l'empreinte du texte ne
    correspond pas, ou si un autre envoi la tient déjà (bail de 2 minutes, au cas où il aurait été interrompu)."""
    with db.cursor() as cur:
        cur.execute(
            """
            UPDATE held_messages
               SET payload = payload || jsonb_build_object('state', 'processing', 'lease_until', (now() + %s)::text)
             WHERE user_id = %s AND operation_id = %s AND expires_at > now() AND payload->>'fp' = %s
               AND (COALESCE(payload->>'state', 'held') = 'held'
                    OR (payload->>'state' = 'processing' AND (payload->>'lease_until')::timestamptz < now()))
            """,
            (STANDALONE_LEASE, user_id, operation_id, fp),
        )
        return cur.rowcount == 1


def release_operation(user_id, operation_id):
    """L'envoi a échoué : l'opération redevient disponible (son autorisation n'a pas servi à un envoi réussi)."""
    with db.cursor() as cur:
        cur.execute(
            "UPDATE held_messages SET payload = (payload - 'lease_until') || '{\"state\": \"held\"}'::jsonb "
            "WHERE user_id = %s AND operation_id = %s AND payload->>'state' = 'processing'",
            (user_id, operation_id),
        )


def revoke_operation(user_id, operation_id):
    """Solde une opération : ses autorisations « message » ne servent plus (une demande terminée n'en autorise pas une autre)."""
    with db.cursor() as cur:
        cur.execute(
            "UPDATE data_grants SET revoked_at = now() WHERE user_id = %s AND scope = 'message' AND operation_id = %s "
            "AND revoked_at IS NULL",
            (user_id, operation_id),
        )
        return cur.rowcount


def revoke(user_id, grant_id):
    with db.cursor() as cur:
        cur.execute(
            "UPDATE data_grants SET revoked_at = now() WHERE id = %s AND user_id = %s AND revoked_at IS NULL",
            (grant_id, user_id),
        )
        return cur.rowcount == 1


def revoke_all(user_id):
    """« Tout révoquer » : prend effet au prochain appel sortant. Retourne le nombre d'autorisations révoquées."""
    with db.cursor() as cur:
        cur.execute("UPDATE data_grants SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL", (user_id,))
        return cur.rowcount


def list_active(user_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, provider, category, scope, chat_id, file_id, created_at, expires_at FROM data_grants "
            "WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now() ORDER BY id",
            (user_id,),
        )
        keys = ("id", "provider", "category", "scope", "chat_id", "file_id", "created_at", "expires_at")
        return [dict(zip(keys, r)) for r in cur.fetchall()]


# --- Messages retenus ------------------------------------------------------------
# États (payload->>'state') : « held » (en attente), « processing » (reprise en cours, bail `lease_until`, jeton `claim`,
# liste `effects` des outils non rejouables lancés), « uncertain » (un effet de bord a peut-être eu lieu : jamais rejoué).
# `content_kept` : faux = le serveur n'a PAS gardé le message (mode privé), le navigateur le renvoie à la reprise.
def purge_expired_held():
    """Supprime physiquement les messages retenus expirés (le contenu ne survit pas à l'expiration)."""
    with db.cursor() as cur:
        cur.execute("DELETE FROM held_messages WHERE expires_at <= now()")
        return cur.rowcount


def hold_message(user_id, chat_id, operation_id, payload):
    """Garde un message (au plus 10 minutes) le temps de demander une autorisation. Même opération : remplace."""
    purge_expired_held()
    payload = {**payload, "state": "held"}
    with db.cursor() as cur:
        _check_target(cur, user_id, chat_id, None)
        cur.execute(
            """
            INSERT INTO held_messages (user_id, chat_id, operation_id, payload, created_at, expires_at)
            VALUES (%s, %s, %s, %s, now(), now() + %s)
            ON CONFLICT (operation_id) DO UPDATE
               SET payload = EXCLUDED.payload, created_at = now(), expires_at = EXCLUDED.expires_at
             WHERE held_messages.user_id = EXCLUDED.user_id
            RETURNING id
            """,
            (user_id, chat_id, operation_id, Json(payload), privacy.HELD_MESSAGE_TTL),
        )
        row = cur.fetchone()
        if row is None:
            raise GrantError("opération déjà utilisée")
        return row[0]


def list_held(user_id):
    """Opérations en attente d'autorisation, métadonnées seulement : jamais le message lui-même."""
    purge_expired_held()
    with db.cursor() as cur:
        cur.execute(
            "SELECT operation_id, chat_id, created_at, expires_at, payload->>'provider', payload->'missing', "
            "COALESCE(payload->>'state', 'held'), payload->>'content_kept' <> 'false', COALESCE(payload->>'kind', 'message') "
            "FROM held_messages WHERE user_id = %s AND expires_at > now() ORDER BY id",
            (user_id,),
        )
        keys = ("operation_id", "chat_id", "created_at", "expires_at", "provider", "missing", "state", "content_kept", "kind")
        return [dict(zip(keys, r)) for r in cur.fetchall()]


def held_info(user_id, operation_id):
    """Métadonnées d'une opération retenue et valide (sans la consommer), ou None."""
    purge_expired_held()
    with db.cursor() as cur:
        cur.execute(
            "SELECT chat_id, payload->>'provider', payload->'missing', COALESCE(payload->>'state', 'held'), "
            "payload->>'content_kept' <> 'false', COALESCE(payload->>'kind', 'message'), payload->>'fp' FROM held_messages "
            "WHERE user_id = %s AND operation_id = %s AND expires_at > now()",
            (user_id, operation_id),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {"chat_id": row[0], "provider": row[1], "missing": row[2] or [], "state": row[3], "content_kept": bool(row[4]), "kind": row[5], "fp": row[6]}


def claim_held(user_id, operation_id):
    """Prend la reprise de façon atomique (verrou de ligne). Retourne (statut, données) :
    - « claimed » : reprise accordée, données = {payload, chat_id, claim} ; le message reste en base, état « processing » ;
    - « in_progress » : une autre reprise est en cours (bail non expiré) ;
    - « uncertain » : un effet de bord a peut-être eu lieu (reprise précédente interrompue) : jamais relancé ;
    - « missing » : expiré, annulé ou inconnu.
    Une reprise interrompue (bail expiré) sans aucun effet de bord est reprise ; avec un effet, elle devient « uncertain »."""
    purge_expired_held()
    with db.cursor() as cur:
        cur.execute(
            "SELECT payload, chat_id, COALESCE((payload->>'lease_until')::timestamptz > now(), false) FROM held_messages "
            "WHERE user_id = %s AND operation_id = %s AND expires_at > now() FOR UPDATE",
            (user_id, operation_id),
        )
        row = cur.fetchone()
        if row is None:
            return "missing", None
        payload, chat_id, leased = row
        state = payload.get("state", "held")
        if state == "uncertain":
            return "uncertain", {"payload": payload, "chat_id": chat_id}
        if state == "processing":
            if leased:
                return "in_progress", {"payload": payload, "chat_id": chat_id}
            if payload.get("effects"):
                payload = {**payload, "state": "uncertain"}
                cur.execute("UPDATE held_messages SET payload = %s WHERE operation_id = %s", (Json(payload), operation_id))
                return "uncertain", {"payload": payload, "chat_id": chat_id}
        token = uuid.uuid4().hex
        cur.execute(
            "UPDATE held_messages SET created_at = now(), expires_at = now() + %s, "
            "payload = payload || jsonb_build_object('state', 'processing', 'claim', %s::text, "
            "'lease_until', (now() + %s)::text, 'effects', COALESCE(payload->'effects', '[]'::jsonb)) "
            "WHERE operation_id = %s RETURNING payload",
            (privacy.HELD_MESSAGE_TTL, token, privacy.HELD_PROCESSING_LEASE, operation_id),
        )
        return "claimed", {"payload": cur.fetchone()[0], "chat_id": chat_id, "claim": token}


class HeldGone(Exception):
    """La reprise n'est plus la nôtre (expirée, remplacée) : on ne note rien de plus, on ne lance rien de plus."""


def record_effect(user_id, operation_id, claim, kind, tool, index):
    """Note en base, AVANT son lancement (« start ») puis à sa fin (« done »), un outil non rejouable."""
    with db.cursor() as cur:
        cur.execute(
            "SELECT payload FROM held_messages WHERE user_id = %s AND operation_id = %s AND payload->>'claim' = %s "
            "AND payload->>'state' = 'processing' AND expires_at > now() FOR UPDATE",
            (user_id, operation_id, claim),
        )
        row = cur.fetchone()
        if row is None:
            raise HeldGone()
        payload = row[0]
        effects = list(payload.get("effects") or [])
        if kind == "start":
            effects.append({"tool": tool, "done": False})
        elif index < len(effects):
            effects[index]["done"] = True
        cur.execute(
            "UPDATE held_messages SET payload = %s WHERE operation_id = %s",
            (Json({**payload, "effects": effects}), operation_id),
        )


def touch_lease(user_id, operation_id, claim):
    """Renouvelle le bail (et la durée de vie de la ligne) SI cette reprise en est encore la propriétaire.

    Une seule instruction atomique : elle ne réussit que si la ligne porte toujours NOTRE jeton et l'état « processing »
    (un autre jeton, « uncertain » ou une ligne supprimée donnent False). Sert de battement de cœur et de point de contrôle."""
    with db.cursor() as cur:
        cur.execute(
            "UPDATE held_messages SET created_at = now(), expires_at = now() + %s, "
            "payload = jsonb_set(payload, '{lease_until}', to_jsonb((now() + %s)::text)) "
            "WHERE user_id = %s AND operation_id = %s AND payload->>'claim' = %s AND payload->>'state' = 'processing' "
            "AND expires_at > now()",
            (privacy.HELD_MESSAGE_TTL, privacy.HELD_PROCESSING_LEASE, user_id, operation_id, claim),
        )
        return cur.rowcount == 1


def held_ours(user_id, operation_id, claim):
    """Données de la reprise si elle nous appartient encore, sinon None (remplacée par une nouvelle retenue, etc.)."""
    with db.cursor() as cur:
        cur.execute(
            "SELECT payload, chat_id FROM held_messages WHERE user_id = %s AND operation_id = %s AND payload->>'claim' = %s",
            (user_id, operation_id, claim),
        )
        row = cur.fetchone()
    return None if row is None else {"payload": row[0], "chat_id": row[1]}


def finish_held(user_id, operation_id, claim, action):
    """Termine NOTRE reprise : « delete » (réussie), « release » (échec sans effet : réessayable) ou « uncertain »."""
    with db.cursor() as cur:
        if action == "delete":
            cur.execute("DELETE FROM held_messages WHERE user_id = %s AND operation_id = %s AND payload->>'claim' = %s",
                        (user_id, operation_id, claim))
        elif action == "release":
            cur.execute(
                "UPDATE held_messages SET payload = (payload - 'claim' - 'lease_until') || '{\"state\": \"held\"}'::jsonb "
                "WHERE user_id = %s AND operation_id = %s AND payload->>'claim' = %s", (user_id, operation_id, claim))
        elif action == "uncertain":
            cur.execute(
                "UPDATE held_messages SET payload = (payload - 'claim' - 'lease_until') || '{\"state\": \"uncertain\"}'::jsonb "
                "WHERE user_id = %s AND operation_id = %s AND payload->>'claim' = %s", (user_id, operation_id, claim))
        return cur.rowcount == 1


def take_held(user_id, operation_id):
    """Reprend (et supprime) le message retenu : None s'il a expiré, été annulé ou appartient à un autre.
    Primitive de la phase 1a, conservée ; la reprise de l'application passe par claim_held (état intermédiaire)."""
    with db.cursor() as cur:
        cur.execute(
            "DELETE FROM held_messages WHERE user_id = %s AND operation_id = %s AND expires_at > now() RETURNING payload, chat_id",
            (user_id, operation_id),
        )
        row = cur.fetchone()
    return None if row is None else {"payload": row[0], "chat_id": row[1]}


def strip_held_content(user_id):
    """Mode privé activé : le serveur ne garde plus le texte des messages retenus (le navigateur le renverra)."""
    with db.cursor() as cur:
        cur.execute(
            "UPDATE held_messages SET payload = (payload - 'text' - 'files') || '{\"content_kept\": false}'::jsonb WHERE user_id = %s",
            (user_id,),
        )
        return cur.rowcount


def cancel_held(user_id, operation_id=None):
    """Annule un message retenu (ou tous ceux de l'utilisateur). Retourne le nombre supprimé."""
    with db.cursor() as cur:
        if operation_id is None:
            cur.execute("DELETE FROM held_messages WHERE user_id = %s", (user_id,))
        else:
            cur.execute("DELETE FROM held_messages WHERE user_id = %s AND operation_id = %s", (user_id, operation_id))
        return cur.rowcount


# --- Nettoyage et cohérence ---------------------------------------------------------
def purge_expired(keep_days=1):
    """Supprime les messages retenus expirés, les autorisations expirées depuis plus de `keep_days` jours,
    et celles dont le fichier n'existe plus. Les autorisations de conversation disparaissent déjà avec
    leur conversation (clé étrangère en cascade). Retourne le nombre de lignes supprimées par catégorie."""
    with db.cursor() as cur:
        cur.execute("DELETE FROM held_messages WHERE expires_at <= now()")
        held = cur.rowcount
        cur.execute("DELETE FROM data_grants WHERE expires_at < now() - make_interval(days => %s)", (keep_days,))
        old = cur.rowcount
        cur.execute(
            "DELETE FROM data_grants g WHERE g.file_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM files f WHERE f.id = g.file_id)"
        )
        orphan_files = cur.rowcount
    return {"held": held, "grants": old, "orphan_file_grants": orphan_files}


def forget_user(user_id):
    """Efface réglages, autorisations et messages retenus d'un utilisateur (suppression de compte)."""
    with db.cursor() as cur:
        cur.execute("DELETE FROM held_messages WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM data_grants WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM privacy_settings WHERE user_id = %s", (user_id,))
