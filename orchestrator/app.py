import hmac
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from flask import Flask, Response, jsonify, make_response, request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

import accounts
import agent
import creations
import db
import egress
import operation
import files
import briefing
import formatting
import history_gate
import journal
import mail
import memory
import privacy
import privacy_store
import private_purge
import providers
import agenda
import commercial
import finance
import finance_store
import quote_pdf
import tasks
import timezones
import tools
import transport
import prodcheck
import push_delivery
import push_store
import speech
import webpush
import websecurity

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("orchestrator")
for _problem in prodcheck.problems(os.environ):
    log.warning("configuration : %s", _problem)

# Plafond GLOBAL (tous utilisateurs confondus) par jour, UTC.
MAX_CALLS_PER_DAY = int(os.environ.get("MAX_CALLS_PER_DAY", "200"))
MAX_TOKENS_PER_DAY = int(os.environ.get("MAX_TOKENS_PER_DAY", "500000"))
# Plafonds PAR UTILISATEUR et par jour, selon le rôle.
OWNER_MAX_CALLS_PER_DAY = int(os.environ.get("OWNER_MAX_CALLS_PER_DAY", "200"))
OWNER_MAX_TOKENS_PER_DAY = int(os.environ.get("OWNER_MAX_TOKENS_PER_DAY", "500000"))
TESTER_MAX_CALLS_PER_DAY = int(os.environ.get("TESTER_MAX_CALLS_PER_DAY", "30"))
TESTER_MAX_TOKENS_PER_DAY = int(os.environ.get("TESTER_MAX_TOKENS_PER_DAY", "15000"))
# Voix de FOX : caractères lus à voix haute par jour et par utilisateur.
OWNER_VOICE_CHARS_PER_DAY = int(os.environ.get("OWNER_VOICE_CHARS_PER_DAY", "40000"))
TESTER_VOICE_CHARS_PER_DAY = int(os.environ.get("TESTER_VOICE_CHARS_PER_DAY", "4000"))

# Jeton partagé entre l'orchestrateur et le bot Telegram (service interne de confiance).
SERVICE_TOKEN = os.environ.get("FOX_SERVICE_TOKEN", "").strip()
COOKIE_NAME = "fox_session"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"  # à activer derrière HTTPS (VPS)
# À activer derrière un reverse proxy de confiance (Caddy, nginx) : adresse IP, schéma et hôte réels.
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
MAX_INPUT_CHARS = 4000

PURGE_INTERVAL_SECONDS = 3600
PURGE_RETRY_SECONDS = 60  # après un échec, nouvel essai au plus tôt dans 1 minute (pas à chaque message)
_last_purge = 0.0
_purge_retry_at = 0.0

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = files.MAX_FILE_BYTES + 1024 * 1024  # un envoi de fichier ; les requêtes JSON sont bien plus petites
if TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

AUTH_STATUS = {
    "invalid_credentials": 401,
    "too_many_attempts": 429,
    "invitation_invalid": 400,
    "username_taken": 409,
    "username_invalid": 400,
    "password_weak": 400,
    "account_exists": 409,
    "registration_closed": 403,
}


def body():
    return request.get_json(silent=True) or {}


def maybe_purge():
    """Nettoyage opportuniste, à l'arrivée d'un message. Le contexte privé a son propre minuteur (toutes les 5 minutes) ;
    le reste (conversations, tâches…) au plus une fois par heure et par processus. Le minuteur n'avance qu'après un succès."""
    global _last_purge, _purge_retry_at
    private_purge.run_if_due()  # ne lève jamais
    now = time.monotonic()
    if (_last_purge and now - _last_purge < PURGE_INTERVAL_SECONDS) or now < _purge_retry_at:
        return
    try:
        result = db.purge_history()
        privacy_store.purge_expired()
    except Exception:
        _purge_retry_at = now + PURGE_RETRY_SECONDS
        log.exception("echec de la purge de l'historique")
        return
    _last_purge = now
    if result["chats"] or result["tasks"] or result.get("events") or result.get("files"):
        log.info(
            "Purge : %s conversation(s), %s tâche(s) close(s), %s rendez-vous passé(s)",
            result["chats"], result["tasks"], result.get("events", 0),
        )


def user_limits(role):
    if role == accounts.ROLE_OWNER:
        return OWNER_MAX_CALLS_PER_DAY, OWNER_MAX_TOKENS_PER_DAY
    return TESTER_MAX_CALLS_PER_DAY, TESTER_MAX_TOKENS_PER_DAY


@app.before_request
def require_json_for_post():
    # Un corps JSON déclenche une vérification préalable (preflight) des navigateurs entre
    # origines différentes : un formulaire d'un autre site ne peut pas imiter ces requêtes.
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not request.is_json:
        if request.method == "POST" and request.path == "/files" and request.mimetype == "multipart/form-data":
            return None  # envoi de fichier : l'origine et le jeton CSRF (en-tête personnalisé) sont vérifiés juste après
        return jsonify(error="Content-Type application/json requis"), 415


@app.before_request
def protect_web_requests():
    """Origine + jeton CSRF pour les requêtes de navigateur (cookie). Le bot (jeton de service) est exempté."""
    problem = websecurity.check(
        request.method,
        request.path,
        request.headers,
        request.cookies.get(COOKIE_NAME),
        request.host_url,
    )
    if problem:
        code, message = problem
        log.warning("requête web refusée (%s) : %s %s", code, request.method, request.path)
        return jsonify(error=message, code=code), 403


ERROR_CODES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "unprocessable",
    429: "rate_limited",
    500: "internal_error",
    502: "upstream_error",
    503: "unavailable",
}


@app.after_request
def uniform_responses(response):
    """Toutes les erreurs JSON ont la forme {"error": message, "code": identifiant stable}."""
    if response.status_code >= 400 and response.is_json:
        payload = response.get_json(silent=True)
        if isinstance(payload, dict) and "error" in payload and "code" not in payload:
            payload["code"] = ERROR_CODES.get(response.status_code, "error")
            response.set_data(jsonify(payload).get_data())
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


@app.errorhandler(HTTPException)
def handle_http_error(exc):
    return jsonify(error=exc.description or exc.name), exc.code


@app.teardown_request
def forget_user_zone(exc=None):
    tools.reset_user_zone()  # le fuseau d'un utilisateur ne doit jamais servir à la requête suivante du même processus


@app.errorhandler(accounts.AuthError)
def handle_auth_error(exc):
    return jsonify(error=exc.message, code=exc.code), AUTH_STATUS.get(exc.code, 400)


def service_token_valid(token):
    return bool(SERVICE_TOKEN) and token is not None and hmac.compare_digest(token, SERVICE_TOKEN)


def authenticate(data):
    """Retourne (utilisateur, erreur). L'identité ne vient JAMAIS d'un user_id du client.

    - interface web : cookie de session ;
    - bot Telegram : jeton de service + identifiant Telegram, résolu en compte actif.
    """
    service_token = request.headers.get("X-Fox-Service-Token")
    if service_token is not None:
        if not service_token_valid(service_token):
            db.audit(None, "denied", None, {"reason": "jeton de service invalide"})
            return None, (jsonify(error="non authentifie"), 401)
        user = accounts.user_from_telegram(data.get("telegram_id"))
        if user is None:
            db.audit(None, "denied", None, {"reason": "compte Telegram inconnu ou desactive"})
            return None, (jsonify(error="non autorise"), 403)
        tools.set_user_zone(user.get("timezone"))
        return user, None

    user = accounts.user_from_session(request.cookies.get(COOKIE_NAME))
    if user is None:
        return None, (jsonify(error="non authentifie"), 401)
    tools.set_user_zone(user.get("timezone"))
    return user, None


def open_session(response, token):
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=accounts.SESSION_DAYS * 86400,
        httponly=True,
        samesite="Lax",
        secure=COOKIE_SECURE,
        path="/",
    )
    return response


@app.get("/health")
def health():
    # Battement de cœur du healthcheck Docker (toutes les 10 s) : sert aussi de filet au nettoyage du contexte privé quand
    # personne n'écrit et que push_worker est arrêté. La santé n'en dépend JAMAIS : la purge est lancée en arrière-plan
    # (au plus un fil à la fois, bornée à quelques secondes), n'est pas attendue, et ses erreurs sont déjà journalisées.
    try:
        private_purge.run_in_background_if_due()
    except Exception:  # noqa: BLE001
        pass
    return jsonify(status="ok")


# --- Comptes -----------------------------------------------------------------
@app.post("/auth/register")
def register():
    data = request.get_json(silent=True) or {}
    user = accounts.register_from_ip(
        data.get("code"), data.get("username"), data.get("password"), request.remote_addr
    )
    db.audit(user["id"], "registered", None, {"role": user["role"]})
    token, user = accounts.login(data.get("username"), data.get("password"), request.remote_addr)
    return open_session(jsonify(user=user, csrf_token=websecurity.csrf_token(token)), token), 201


@app.post("/auth/login")
def login():
    data = request.get_json(silent=True) or {}
    try:
        token, user = accounts.login(data.get("username"), data.get("password"), request.remote_addr)
    except accounts.AuthError as exc:
        db.audit(None, "login_failed", None, {"code": exc.code})
        raise
    db.audit(user["id"], "login", None, {})
    return open_session(jsonify(user=user, csrf_token=websecurity.csrf_token(token)), token)


@app.post("/auth/logout")
def logout():
    token = request.cookies.get(COOKIE_NAME)
    user = accounts.user_from_session(token)
    accounts.logout(token)
    if user:
        db.audit(user["id"], "logout", None, {})
    response = jsonify(status="ok")
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.get("/auth/me")
def me():
    user, error = authenticate({})
    if error:
        return error
    return jsonify(user=user, csrf_token=websecurity.csrf_token(request.cookies.get(COOKIE_NAME)))


@app.post("/auth/telegram")
def register_telegram():
    """Inscription d'un testeur depuis Telegram (/start CODE). Réservé au bot (jeton de service)."""
    if not service_token_valid(request.headers.get("X-Fox-Service-Token")):
        db.audit(None, "denied", None, {"reason": "jeton de service invalide"})
        return jsonify(error="non authentifie"), 401
    data = body()
    user = accounts.register_telegram(data.get("code"), data.get("telegram_id"))
    db.audit(user["id"], "registered", None, {"role": user["role"], "via": "telegram"})
    return jsonify(user=user), 201


# --- Messages ----------------------------------------------------------------
def conversation_context(user_id, data):
    """Retourne (privé, identifiant de conversation, erreur).

    Le mode privé l'emporte toujours : on n'enregistre jamais, même si un chat_id est fourni.
    """
    if db.private_active(user_id):
        return True, None, None
    chat_id = data.get("chat_id")
    if chat_id is None:
        return False, db.current_chat_id(user_id), None
    if isinstance(chat_id, bool) or not isinstance(chat_id, int):
        return False, None, (jsonify(error="chat_id invalide"), 400)
    if not db.chat_belongs_to(user_id, chat_id):
        return False, None, (jsonify(error="conversation introuvable"), 404)
    return False, chat_id, None


def from_web():
    """La requête vient-elle de l'interface web (cookie) et non du bot Telegram (jeton de service) ?"""
    return request.headers.get("X-Fox-Service-Token") is None


def store_exchange(user_id, private, chat_id, user_message, bot_reply, attachments=None, reply_files=None, data_classes=None, engine=None):
    """Enregistre l'échange dans la conversation, ou en mémoire temporaire en mode privé.

    data_classes / engine : catégories de données réellement utilisées et moteur qui a répondu, calculés par
    le serveur (privacy.collect) ; None = inconnu, traité comme sensible."""
    if private:
        db.save_private_exchange(user_id, user_message, bot_reply, data_classes)
        return None
    return db.save_exchange(user_id, user_message, bot_reply, chat_id, attachments, reply_files, data_classes, engine)


@app.post("/message")
def message():
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    return run_message(user, data)


def run_message(user, data, operation_id=None, quota_reserved=False, effect_sink=None, lease_guard=None):
    """Traite un message. `operation_id` et `quota_reserved` ne servent qu'à la reprise d'un message retenu :
    mêmes autorisations « message », et quota déjà compté la première fois."""
    user_id, role = user["id"], user["role"]

    text = (data.get("text") or "").strip() if isinstance(data.get("text"), (str, type(None))) else ""
    file_ids = data.get("files") or []
    if not isinstance(file_ids, list) or len(file_ids) > files.MAX_FILES_PER_MESSAGE or not all(isinstance(i, str) for i in file_ids):
        return jsonify(error=f"files : {files.MAX_FILES_PER_MESSAGE} fichiers au plus"), 400
    for file_id in file_ids:
        try:
            uuid.UUID(file_id)
        except ValueError:
            return jsonify(error="identifiant de fichier invalide"), 400
    if not text and not file_ids:
        return jsonify(error="text est requis"), 400
    if len(text) > MAX_INPUT_CHARS:
        return jsonify(error="message trop long"), 413
    attached_rows = db.get_files(user_id, file_ids) if file_ids else []
    if len(attached_rows) != len(set(file_ids)):
        return jsonify(error="fichier introuvable (il a peut-être expiré)", code="file_not_found"), 404
    if sum(r["size"] for r in attached_rows) > files.MAX_MESSAGE_BYTES:
        return jsonify(error="fichiers trop volumineux pour un seul message", code="file_too_big"), 413
    if not text:
        text = "Regarde le fichier joint et dis-moi l'essentiel." if len(attached_rows) == 1 else "Regarde les fichiers joints et dis-moi l'essentiel."

    maybe_purge()
    private, chat_id, context_error = conversation_context(user_id, data)
    if context_error:
        return context_error
    is_owner = role == accounts.ROLE_OWNER
    prepared = files.prepare(attached_rows, can_see=is_owner, budget=files.MAX_MESSAGE_TEXT if is_owner else files.TESTER_MESSAGE_TEXT) if attached_rows else None

    made = []
    history_masked = 0
    classes, engine = None, None  # étiquette inconnue tant qu'elle n'a pas été calculée (sensible par prudence)
    if agent.is_undo_request(text):
        reply, pending = agent.propose_undo(user_id)
    else:
        user_calls, user_tokens = user_limits(role)
        try:
            if not quota_reserved:
                db.reserve_quota(user_id, user_calls, user_tokens, MAX_CALLS_PER_DAY, MAX_TOKENS_PER_DAY)
        except db.QuotaExceeded as exc:
            return jsonify(error="plafond journalier atteint", code="quota_exceeded", scope=exc.scope), 429

        spoken_token = agent.SPOKEN.set(data.get("voice") is True)
        box_token = creations.begin(file_storage_cap(role), web=from_web())
        privacy_tokens = privacy.begin()
        egress_token = egress.begin(user_id, role, chat_id=chat_id, operation_id=operation_id)
        operation_token = operation.begin(effect_sink, lease_guard)  # outils à effet de bord lancés pendant cette opération
        if attached_rows:
            privacy.mark(privacy.FICHIER)  # le contenu des fichiers joints entre dans le contexte du modèle
        chat_started = time.monotonic()
        try:
            extra = {"attachments": prepared} if prepared else {}  # sans fichier, l'appel reste celui d'avant
            reply, tokens, pending = agent.chat(
                user_id, text, role, chat_id=chat_id, private=private, **extra
            )
        except operation.LeaseLost:
            return lease_lost_response()
        except agent.ProviderQuotaExceeded:
            return jsonify(error="capacite du service atteinte", code="capacity_reached"), 503
        except agent.SendBlocked as exc:
            return send_refused_response(user_id, exc, text, file_ids, data.get("voice") is True, chat_id, private)
        except agent.LLMUnavailable:
            return jsonify(error="modele indisponible", code="model_unavailable"), 503
        except transport.errors.APIError as exc:
            log.error(
                "Erreur Gemini non temporaire (code=%s, statut=%s) : %s",
                exc.code, exc.status, exc.message,
            )
            return jsonify(error="erreur modele", code="upstream_error", upstream_status=exc.code), 502
        except Exception:
            log.exception("echec de l'appel au modele")
            return jsonify(error="service indisponible"), 502
        finally:
            operation.end(operation_token)
            agent.SPOKEN.reset(spoken_token)
            made = creations.collect()
            creations.end(box_token)
            classes, engine = privacy.collect()
            history_masked = privacy.history_masked()
            egress.end(egress_token)
            privacy.end(privacy_tokens)
        if data.get("voice") is True:
            log.info("réponse orale : %d ms de réflexion", int((time.monotonic() - chat_started) * 1000))

        if tokens:
            db.add_tokens(user_id, tokens)

    if pending:
        reply = "Action(s) en attente de confirmation :\n" + "\n".join(
            "- " + p["summary"].replace("\n", "\n  ") for p in pending
        )
    elif reply != agent.EMPTY_REPLY:
        reply = formatting.clean_reply(reply) or agent.EMPTY_REPLY
    sent = [files.public(r) for r in attached_rows]
    if lease_guard is not None:  # reprise : un ancien traitement dont le bail est perdu n'enregistre rien (pas de doublon)
        try:
            lease_guard()
        except operation.LeaseLost:
            return lease_lost_response()
    if reply != agent.EMPTY_REPLY:
        chat_id = store_exchange(user_id, private, chat_id, text, reply, sent, made, classes, engine)
        if private:
            db.delete_files(user_id, [r["id"] for r in attached_rows])  # mode privé : rien ne reste, fichiers compris
        elif attached_rows:
            db.mark_files_attached(user_id, [r["id"] for r in attached_rows])

    return jsonify(
        reply=reply, pending=pending, chat_id=chat_id, private=private, files=made, history_masked=history_masked
    )


def lease_lost_response():
    return jsonify(
        error="Cette reprise a été remplacée par une autre : ce traitement s'est arrêté, rien de plus n'a été envoyé ni enregistré.",
        code="resume_lost",
    ), 409


class LeaseKeeper:
    """Renouvelle le bail d'une reprise tant que son traitement est vivant (fil d'arrière-plan, arrêté à la fin).

    Un arrêt brutal du processus arrête aussi ce fil : le bail expire alors et la reprise sûre prend le relais."""

    def __init__(self, user_id, operation_id, claim):
        self.args = (user_id, operation_id, claim)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, name="lease-keeper", daemon=True)

    def run(self):
        while not self.stopped.wait(privacy.HELD_LEASE_RENEW.total_seconds()):
            try:
                if not privacy_store.touch_lease(*self.args):
                    return  # propriété perdue : les points de contrôle arrêteront le traitement
            except Exception:  # noqa: BLE001
                log.warning("renouvellement du bail impossible")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stopped.set()
        return False


def standalone_refusal(user, kind, provider, segments, operation_id, chat_id=None, fp=None):
    """Contrôle d'envoi AVANT un quota, pour une demande sans conversation (courrier, voix). Rien n'est consommé.

    Retourne une réponse de refus, ou None si l'envoi peut être tenté (application inactive, interrupteur d'urgence :
    c'est alors gate() qui refuse, avec les réponses habituelles). Autorisation manquante : l'opération est retenue
    SANS CONTENU (10 minutes) pour que l'autorisation « message » puisse être donnée ; le site renvoie ensuite la
    même demande avec `operation_id`. Ce n'est pas une reprise automatique."""
    token = egress.begin(user["id"], user["role"], chat_id=chat_id, operation_id=operation_id)
    try:
        refusal = egress.preflight(provider, segments)
    finally:
        egress.end(token)
    if refusal is None:
        return None
    label = providers.get(provider).label if providers.get(provider) else provider
    missing = list(refusal.missing)
    if refusal.code == "provider":
        return jsonify(error="Ce service n'est pas disponible pour ce compte : rien n'a été envoyé.",
                       code="provider_unavailable", provider=provider), 403
    if refusal.code == "blocked":
        return jsonify(error="Ton niveau de confidentialité n'autorise pas cet envoi : rien n'a été envoyé.",
                       code="privacy_blocked", provider=provider, missing=missing), 403
    if refusal.code != "grant_required":
        return jsonify(error="envoi impossible", code="privacy_blocked", provider=provider), 403
    try:
        privacy_store.hold_message(user["id"], chat_id, operation_id, dict(
            kind=kind, provider=provider, missing=missing, private=True, quota_reserved=False, content_kept=False, fp=fp,
        ))
    except Exception:
        log.exception("opération impossible à retenir")
        return jsonify(error="service indisponible"), 502
    db.audit(user["id"], "privacy_held", None, dict(kind=kind, provider=provider, missing=missing, operation_id=operation_id, outcome="held"))
    return jsonify(
        error="Autorisation requise avant d'envoyer ce texte à %s." % label, code="grant_required", resumable=False,
        retry_with_operation_id=True, content_kept=False, provider=provider, missing=missing, operation_id=operation_id,
        chat_id=chat_id,
        expires_in_seconds=int(privacy.HELD_MESSAGE_TTL.total_seconds()),
    ), 409


def standalone_bind(user, kind, operation_id, supplied, text):
    """Lie l'identifiant d'opération au texte : (identifiant, fourni ?, empreinte, réponse d'erreur ou None).

    Un identifiant inconnu, expiré ou déjà soldé repart pour une NOUVELLE demande (ses anciennes autorisations ne
    comptent plus). Une opération retenue pour un autre texte est refusée : l'autorisation vaut pour ce texte-là."""
    fp = privacy_store.fingerprint(kind, text)
    if not supplied:
        return operation_id, False, fp, None
    info = privacy_store.held_info(user["id"], operation_id)
    if info is None or info["kind"] != kind or info["fp"] is None:
        return egress.new_operation_id(), False, fp, None
    if not hmac.compare_digest(info["fp"], fp):
        return operation_id, True, fp, (jsonify(
            error="Cette autorisation a été donnée pour un autre texte : rien n'a été envoyé.", code="operation_text_changed"), 409)
    return operation_id, True, fp, None


def standalone_claim(user_id, operation_id, supplied, fp):
    """Un seul envoi à la fois pour une opération retenue (prise atomique). Faux : déjà en cours ou disparue."""
    return True if not supplied else privacy_store.claim_operation(user_id, operation_id, fp)


def standalone_finish(user_id, operation_id, supplied, succeeded):
    """Fin d'une demande sans conversation : succès = opération soldée (autorisations « message » révoquées) ;
    échec = l'opération redevient disponible pour un nouvel essai sur le même texte."""
    if succeeded:
        standalone_done(user_id, operation_id, supplied)
    elif supplied:
        try:
            privacy_store.release_operation(user_id, operation_id)
        except Exception:
            log.exception("opération non libérée")


def standalone_done(user_id, operation_id, supplied):
    """Une demande sans conversation a abouti : l'opération retenue est soldée et ses autorisations « message » cessent
    de valoir (un identifiant ne permet pas de renvoyer un autre texte sans nouvelle autorisation)."""
    try:
        if supplied:
            privacy_store.take_held(user_id, operation_id)
        privacy_store.revoke_operation(user_id, operation_id)
    except Exception:
        log.exception("opération non soldée")


def standalone_operation_id(data):
    """(identifiant, fourni ?) ; None si l'identifiant fourni est invalide."""
    supplied = data.get("operation_id")
    if supplied is None:
        return egress.new_operation_id(), False
    if isinstance(supplied, str) and OPERATION_ID.match(supplied):
        return supplied, True
    return None, True


def send_refused_response(user_id, exc, text, file_ids, voice, chat_id, private):
    """Réponse quand la passerelle a refusé un envoi (appelée dans le contexte de l'opération interrompue).

    - interrupteur d'urgence ou refus inattendu : « modèle indisponible » comme avant ;
    - niveau qui interdit l'envoi : 403 ;
    - autorisation manquante : si aucun outil non rejouable n'a tourné, le message est retenu (10 min au plus) et
      pourra être repris ; sinon JAMAIS de reprise automatique, et si un résultat est incertain on le dit.
    """
    unavailable = (jsonify(error="modele indisponible", code="model_unavailable"), 503)
    refusal = exc.refusal
    if refusal is None or privacy.block_all():
        return unavailable
    provider = refusal.provider
    label = providers.get(provider).label if providers.get(provider) else provider
    missing = list(refusal.missing)
    if refusal.code == "blocked" and missing:
        return jsonify(
            error="Ton niveau de confidentialité n'autorise pas cet envoi : rien n'a été envoyé.",
            code="privacy_blocked", provider=provider, missing=missing,
        ), 403
    if refusal.code != "grant_required":
        return unavailable
    effects = operation.summary()
    operation_id = egress.current().operation_id
    base = dict(provider=provider, missing=missing, operation_id=operation_id)
    if effects["started"]:
        uncertain = bool(effects["uncertain"])
        db.audit(user_id, "privacy_held", None, dict(
            base, outcome="uncertain" if uncertain else "not_resumable", tools=effects["started"],
        ))
        if uncertain:
            error = ("FOX a été interrompu pendant l'exécution de « %s » : le résultat est incertain. Vérifie-le "
                     "avant de réessayer. Rien d'autre n'a été envoyé à %s." % (", ".join(effects["uncertain"]), label))
        else:
            error = ("FOX avait déjà exécuté « %s » avant d'avoir besoin de ton autorisation pour %s. Il ne reprend "
                     "pas automatiquement : vérifie le résultat, puis renvoie ton message si besoin." % (", ".join(effects["started"]), label))
        return jsonify(
            error=error, code="operation_uncertain" if uncertain else "grant_required_not_resumable",
            resumable=False, tools=effects["started"], **base,
        ), 409
    # Mode privé : le serveur ne garde AUCUN contenu (seulement de quoi valider l'autorisation) ; le navigateur renvoie
    # le message à la reprise. Sinon le message est gardé 10 minutes au plus, pour la reprise.
    settings = privacy_store.get_settings(user_id)
    if privacy.decide(settings["level"], privacy.TEXTE_LIBRE, settings["consented"]) == privacy.BLOCKED:
        return jsonify(  # Strict : jamais de contenu retenu, même si une autre règle a conduit ici
            error="Ton niveau de confidentialité n'autorise pas cet envoi : rien n'a été envoyé.",
            code="privacy_blocked", provider=provider, missing=missing,
        ), 403
    payload = dict(provider=provider, missing=missing, private=private, quota_reserved=True, content_kept=not private)
    if not private:
        payload.update(text=text, files=file_ids, voice=voice)
    try:
        privacy_store.hold_message(user_id, chat_id, operation_id, payload)
    except Exception:
        log.exception("message impossible à retenir")
        return unavailable
    db.audit(user_id, "privacy_held", None, dict(base, outcome="held"))
    return jsonify(
        error="Autorisation requise avant d'envoyer ce message à %s." % label, code="grant_required",
        resumable=True, content_kept=not private,
        expires_in_seconds=int(privacy.HELD_MESSAGE_TTL.total_seconds()), **base,
    ), 409


def decide(action_id, confirm):
    data = body()
    user, error = authenticate(data)
    if error:
        return error

    try:
        uuid.UUID(action_id)
    except ValueError:
        return jsonify(error="identifiant d'action invalide"), 400

    privacy_tokens = privacy.begin()
    try:
        result = agent.resolve_action(user["id"], action_id, confirm, user["role"])
    finally:
        classes, engine = privacy.collect()
        privacy.end(privacy_tokens)
    label = "Confirmation de l'action proposée" if confirm else "Annulation de l'action proposée"
    private = db.private_active(user["id"])
    store_exchange(user["id"], private, None, label, result, data_classes=classes, engine=engine)
    return jsonify(reply=result)


@app.get("/actions/pending")
def actions_pending():
    """Actions proposées par FOX et pas encore confirmées ni annulées (non expirées), pour les retrouver après un rechargement."""
    user, error = chat_auth()
    if error:
        return error
    return jsonify(actions=db.list_pending(user["id"]))


@app.post("/actions/<action_id>/confirm")
def confirm_action(action_id):
    return decide(action_id, True)


@app.post("/actions/<action_id>/cancel")
def cancel_action(action_id):
    return decide(action_id, False)


# --- Fichiers joints ------------------------------------------------------------
def file_storage_cap(role):
    return files.OWNER_STORAGE_BYTES if role == accounts.ROLE_OWNER else files.TESTER_STORAGE_BYTES


FILE_ERROR_STATUS = {"file_empty": 400, "file_type": 415, "file_corrupt": 400, "file_archive": 400, "file_too_big": 413}


@app.post("/files")
def files_upload():
    """Reçoit UN fichier (formulaire, champ « file »), le vérifie et le garde pour le prochain message."""
    user, error = authenticate({"telegram_id": request.form.get("telegram_id")})
    if error:
        return error
    upload = request.files.get("file")
    if upload is None:
        return jsonify(error="file est requis"), 400
    data = upload.read(files.MAX_FILE_BYTES + 1)
    try:
        name, kind, mime = files.inspect(upload.filename, data)
    except files.FileError as exc:
        return jsonify(error=exc.message, code=exc.code), FILE_ERROR_STATUS.get(exc.code, 400)
    try:
        file_id = db.add_file(user["id"], name, mime, kind, data, file_storage_cap(user["role"]))
    except db.StorageFull:
        return jsonify(error="Espace de fichiers plein : supprimez d'anciennes conversations avec fichiers.", code="file_storage_full"), 429
    db.audit(user["id"], "file_uploaded", None, {"name": name, "kind": kind, "size": len(data)})
    return jsonify(file={"id": file_id, "name": name, "kind": kind, "size": len(data)}), 201


@app.get("/files/<file_id>")
def files_download(file_id):
    """Un fichier de l'utilisateur : images affichées dans la page, le reste en téléchargement."""
    user, error = chat_auth()
    if error:
        return error
    try:
        uuid.UUID(file_id)
    except ValueError:
        return jsonify(error="fichier introuvable"), 404
    row = db.get_file(user["id"], file_id)
    if row is None:
        return jsonify(error="fichier introuvable"), 404
    inline = row["kind"] == "image"
    response = Response(row["data"], mimetype=row["mime"])
    safe = row["name"].encode("ascii", "replace").decode().replace('"', "")
    response.headers["Content-Disposition"] = f'{"inline" if inline else "attachment"}; filename="{safe}"'
    response.headers["Cache-Control"] = "private, max-age=3600"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@app.delete("/files/<file_id>")
def files_remove(file_id):
    """Retire un fichier envoyé mais pas encore joint à un message (la croix de l'aperçu)."""
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    try:
        uuid.UUID(file_id)
    except ValueError:
        return jsonify(error="fichier introuvable"), 404
    if not db.delete_unsent_file(user["id"], file_id):
        return jsonify(error="fichier introuvable ou déjà joint à un message"), 404
    return jsonify(ok=True)


# --- Conversations et mode privé -----------------------------------------------
def chat_auth():
    """Authentifie une requête sur les conversations (pour GET : telegram_id en paramètre)."""
    data = {"telegram_id": request.args.get("telegram_id")} if request.method == "GET" else body()
    return authenticate(data)


@app.get("/chats")
def chats_list():
    user, error = chat_auth()
    if error:
        return error
    private = db.private_active(user["id"])
    chats = db.list_chats(user["id"])
    # « current » : la conversation active, seulement si elle contient déjà des messages
    # (après /nouveau, la conversation active est vide : il n'y a rien à reprendre ni à supprimer).
    current = None
    if not private and chats and db.current_chat_id(user["id"]) == chats[0]["id"]:
        current = chats[0]["id"]
    return jsonify(chats=chats, current=current, private=private)


@app.post("/chats")
def chats_new():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(chat_id=db.start_chat(user["id"]), private=False), 201


@app.post("/chats/<int:chat_id>/open")
def chats_open(chat_id):
    user, error = chat_auth()
    if error:
        return error
    if not db.open_chat(user["id"], chat_id):
        return jsonify(error="conversation introuvable"), 404
    return jsonify(chat_id=chat_id, private=False)


@app.get("/chats/<int:chat_id>/messages")
def chats_messages(chat_id):
    """Messages d'une conversation, pour afficher l'historique dans l'interface web."""
    user, error = chat_auth()
    if error:
        return error
    items = db.chat_messages(user["id"], chat_id)
    if items is None:
        return jsonify(error="conversation introuvable"), 404
    zone = tools.tz()
    messages = []
    for item in items:
        at = item["created_at"].astimezone(zone).isoformat(timespec="minutes")
        messages.append({"id": f"{item['id']}u", "role": "user", "text": item["user_message"], "at": at, "files": item.get("attachments") or []})
        messages.append({"id": f"{item['id']}a", "role": "assistant", "text": item["bot_reply"], "at": at, "files": item.get("reply_files") or []})
    return jsonify(chat_id=chat_id, messages=messages)


@app.delete("/chats/<int:chat_id>")
def chats_delete(chat_id):
    user, error = chat_auth()
    if error:
        return error
    if not db.delete_chat(user["id"], chat_id):
        return jsonify(error="conversation introuvable"), 404
    db.audit(user["id"], "chat_deleted", None, {"chat_id": chat_id})
    return jsonify(status="deleted")


@app.delete("/chats")
def chats_delete_all():
    user, error = chat_auth()
    if error:
        return error
    if body().get("confirm") != "all":
        return jsonify(error='confirmation requise : {"confirm": "all"}'), 400
    count = db.delete_all_chats(user["id"])
    db.audit(user["id"], "history_deleted", None, {"chats": count})
    return jsonify(status="deleted", chats=count)


@app.post("/private")
def private_mode():
    user, error = chat_auth()
    if error:
        return error
    on = body().get("on")
    if not isinstance(on, bool):
        return jsonify(error="on doit être true ou false"), 400
    db.set_private(user["id"], on)
    if on:  # mode privé : plus aucun texte de message retenu côté serveur
        privacy_store.strip_held_content(user["id"])
    db.audit(user["id"], "private_on" if on else "private_off", None, {})
    return jsonify(private=on)


# --- Tâches ----------------------------------------------------------------------
def task_error(exc):
    return jsonify(error=str(exc)), 400


@app.get("/tasks")
def tasks_list():
    user, error = chat_auth()
    if error:
        return error
    scope = request.args.get("status", "open")
    if scope == "open":
        statuses = db.OPEN_STATUSES
    elif scope == "all":
        statuses = tasks.STATUSES
    else:
        try:
            statuses = (tasks.clean_status(scope),)
        except tasks.TaskInputError as exc:
            return task_error(exc)
    items = db.list_tasks(user["id"], statuses)
    titles = db.event_titles(user["id"], [t["event_id"] for t in items])
    return jsonify(tasks=[{**tasks.public(t), **({"event_title": titles[t["event_id"]]} if t["event_id"] in titles else {})} for t in items])


@app.post("/tasks")
def tasks_create():
    user, error = chat_auth()
    if error:
        return error
    data = body()
    try:
        if "text" in data:  # saisie rapide : « titre | échéance | priorité »
            title, priority, due, event_id = tasks.parse_quick_linked(data["text"])
        else:
            title = tasks.clean_title(data.get("title"))
            priority = tasks.clean_priority(data.get("priority", "normale"))
            due = tasks.parse_due(data["due"]) if data.get("due") else None
            event_id = tasks.link_target(data.get("event_id"))
        task = db.create_task(user["id"], title, priority, due, event_id=event_id)
    except tasks.TaskInputError as exc:
        return task_error(exc)
    except db.LinkedEventNotFound:
        return jsonify(error="rendez-vous introuvable"), 404
    except db.TaskLimit as exc:
        return jsonify(error=f"limite de {exc.args[0]} tâches ouvertes atteinte"), 409
    db.audit(user["id"], "task_created", None, {"task_id": task["id"], "mode": "direct"})
    return jsonify(task=tasks.public(task)), 201


@app.patch("/tasks/<int:task_id>")
def tasks_update(task_id):
    user, error = chat_auth()
    if error:
        return error
    data = body()
    changes = {}
    try:
        if "title" in data:
            changes["title"] = tasks.clean_title(data["title"])
        if "priority" in data:
            changes["priority"] = tasks.clean_priority(data["priority"])
        if "status" in data:
            changes["status"] = tasks.clean_status(data["status"])
        if "due" in data:
            changes["due_at"] = tasks.parse_due(data["due"]) if data["due"] else None
        if "event_id" in data:
            changes["event_id"] = tasks.link_target(data["event_id"])
        if not changes:
            return jsonify(error="aucune modification demandée"), 400
        task = db.update_task(user["id"], task_id, **changes)
    except tasks.TaskInputError as exc:
        return task_error(exc)
    except db.LinkedEventNotFound:
        return jsonify(error="rendez-vous introuvable"), 404
    except db.TaskLimit as exc:
        return jsonify(error=f"limite de {exc.args[0]} tâches ouvertes atteinte"), 409
    if task is None:
        return jsonify(error="tâche introuvable"), 404
    db.audit(user["id"], "task_updated", None, {"task_id": task_id, "fields": sorted(changes)})
    return jsonify(task=tasks.public(task))


@app.delete("/tasks/<int:task_id>")
def tasks_delete(task_id):
    user, error = chat_auth()
    if error:
        return error
    if not db.delete_task(user["id"], task_id):
        return jsonify(error="tâche introuvable"), 404
    db.audit(user["id"], "task_deleted", None, {"task_id": task_id})
    return jsonify(status="deleted")


# --- Agenda interne (phase B5) ---------------------------------------------------------
def event_payload(event, conflicts):
    return {"event": agenda.public(event), "conflicts": [agenda.public(c) for c in conflicts]}


@app.get("/events")
def events_list():
    user, error = chat_auth()
    if error:
        return error
    now = datetime.now(tools.tz())
    try:
        start, days = agenda.parse_range(request.args.get("range"), now)
    except agenda.AgendaInputError as exc:
        return jsonify(error=str(exc)), 400
    items = db.list_events(user["id"], start, start + timedelta(days=days))
    linked = db.open_tasks_for_events(user["id"], [e["id"] for e in items])
    return jsonify(today=now.date().isoformat(), reminder_minutes=agenda.REMIND_MINUTES, events=[{**agenda.public(e), "tasks": linked.get(e["id"], [])} for e in items])


@app.get("/events/<int:event_id>")
def events_get(event_id):
    user, error = chat_auth()
    if error:
        return error
    event = db.get_event(user["id"], event_id)
    if event is None:
        return jsonify(error="rendez-vous introuvable"), 404
    linked = db.open_tasks_for_events(user["id"], [event_id])
    return jsonify(event={**agenda.public(event), "tasks": linked.get(event_id, [])})


@app.post("/events")
def events_create():
    user, error = chat_auth()
    if error:
        return error
    data = body()
    try:
        if "text" in data:  # « titre | quand | durée | lieu | répétition »
            fields = agenda.parse_event(data["text"])
        else:
            start = agenda.parse_start(data.get("start"))
            rule = until = None
            if str(data.get("repeat") or "").strip():
                rule, until = agenda.parse_repeat(data["repeat"], start)
            if str(data.get("until") or "").strip():
                if rule is None:
                    raise agenda.AgendaInputError("Indique la répétition (repeat) avant sa date de fin (until).")
                until = agenda.parse_day(str(data["until"]).strip().lower(), datetime.now(tools.tz()).date())
                agenda.check_series(start, rule, until)
            fields = {
                "title": agenda.clean_title(data.get("title")), "start": start,
                "end": start + agenda.parse_duration(data.get("duration")),
                "location": agenda.clean_location(data.get("location")), "repeat": rule, "until": until,
            }
        event = db.create_event(user["id"], fields["title"], fields["start"], fields["end"], fields["location"],
                                recurrence=fields["repeat"], until=fields["until"], tz_name=tools.tz_name())
    except agenda.AgendaInputError as exc:
        return jsonify(error=str(exc)), 400
    except db.EventLimit as exc:
        return jsonify(error=f"Limite de {exc.args[0]} rendez-vous à venir atteinte."), 409
    db.audit(user["id"], "event_created", None, {"event_id": event["id"], "repeat": event["recurrence"]})
    conflicts = db.find_conflicts(user["id"], event["start_at"], event["end_at"], exclude_id=event["id"])
    return jsonify(event_payload(event, conflicts)), 201


@app.patch("/events/<int:event_id>")
def events_update(event_id):
    user, error = chat_auth()
    if error:
        return error
    data = body()
    current = db.get_event(user["id"], event_id)
    if current is None:
        return jsonify(error="rendez-vous introuvable"), 404
    try:
        changes = agenda.build_changes(current, data)
    except agenda.AgendaInputError as exc:
        return jsonify(error=str(exc)), 400
    event = db.update_event(user["id"], event_id, tz_name=tools.tz_name(), **changes)
    db.audit(user["id"], "event_updated", None, {"event_id": event_id, "fields": sorted(changes)})
    conflicts = db.find_conflicts(user["id"], event["start_at"], event["end_at"], exclude_id=event_id)
    return jsonify(event_payload(event, conflicts))


@app.delete("/events/<int:event_id>")
def events_delete(event_id):
    """Supprime un rendez-vous ; pour une série, `occurrence` (AAAA-MM-JJ) ne supprime que cette occurrence."""
    user, error = chat_auth()
    if error:
        return error
    occurrence = body().get("occurrence")
    if occurrence:
        try:
            day = datetime.strptime(str(occurrence), "%Y-%m-%d").date()
        except ValueError:
            return jsonify(error="occurrence doit être une date AAAA-MM-JJ"), 400
        if not db.skip_occurrence(user["id"], event_id, day):
            return jsonify(error="occurrence introuvable"), 404
        db.audit(user["id"], "event_updated", None, {"event_id": event_id, "skipped": day.isoformat()})
        return jsonify(status="occurrence_deleted")
    if not db.delete_event(user["id"], event_id):
        return jsonify(error="rendez-vous introuvable"), 404
    db.audit(user["id"], "event_deleted", None, {"event_id": event_id})
    return jsonify(status="deleted")


@app.post("/events/reminders/claim")
def event_reminders_claim():
    """Rappels de rendez-vous dus, pour le bot Telegram uniquement. Chaque rappel n'est rendu qu'une fois."""
    if not service_token_valid(request.headers.get("X-Fox-Service-Token")):
        return jsonify(error="non authentifie"), 401
    reminders = []
    for r in db.claim_due_event_reminders(agenda.REMIND_MINUTES):
        with tools.user_zone(r["timezone"]):
            reminders.append({"telegram_id": r["telegram_id"], **agenda.public(r), "tasks": r.get("tasks", [])})
    return jsonify(reminders=reminders)


# --- Clients et devis (phase C) ----------------------------------------------------
def input_error(exc):
    return jsonify(error=str(exc)), 400


def client_conflict(exc):
    if isinstance(exc, db.DuplicateClient):
        return jsonify(error="Un client porte déjà ce nom."), 409
    return jsonify(error=f"Limite de {exc.args[0]} clients atteinte."), 409


@app.get("/clients")
def clients_list():
    user, error = chat_auth()
    if error:
        return error
    items = db.list_clients(user["id"], (request.args.get("q") or "").strip() or None)
    return jsonify(clients=[commercial.public_client(c) for c in items])


@app.get("/clients/find")
def clients_find():
    user, error = chat_auth()
    if error:
        return error
    name = (request.args.get("q") or "").strip()
    if not name:
        return jsonify(error="Nom du client manquant."), 400
    return jsonify(clients=[commercial.public_client(c) for c in db.find_clients(user["id"], name)])


@app.post("/clients")
def clients_create():
    user, error = chat_auth()
    if error:
        return error
    data = body()
    try:
        if "text" in data:  # « Nom ; téléphone ; e-mail ; adresse »
            fields = commercial.parse_client(data["text"])
        else:
            fields = {"name": commercial.clean_name(data.get("name"))}
            for key, label in commercial.FIELDS:
                fields[key] = commercial.clean_optional(data.get(key), label)
        client = db.create_client(user["id"], **fields)
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    except (db.DuplicateClient, db.ClientLimit) as exc:
        return client_conflict(exc)
    db.audit(user["id"], "client_created", None, {"client_id": client["id"]})
    return jsonify(client=commercial.public_client(client)), 201


@app.get("/clients/<int:client_id>")
def clients_get(client_id):
    user, error = chat_auth()
    if error:
        return error
    client = db.get_client(user["id"], client_id)
    if client is None:
        return jsonify(error="client introuvable"), 404
    return jsonify(client=commercial.public_client(client))


@app.patch("/clients/<int:client_id>")
def clients_update(client_id):
    user, error = chat_auth()
    if error:
        return error
    data = body()
    try:
        if "text" in data:  # « téléphone ; e-mail ; adresse » (vide = inchangé, - = effacer)
            changes = commercial.parse_client_changes(data["text"])
        else:
            changes = {}
            if "name" in data:
                changes["name"] = commercial.clean_name(data["name"])
            for key, label in commercial.FIELDS:
                if key in data:
                    changes[key] = commercial.clean_optional(data[key], label)
            if not changes:
                return jsonify(error="aucune modification demandée"), 400
        client = db.update_client(user["id"], client_id, **changes)
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    except db.DuplicateClient as exc:
        return client_conflict(exc)
    if client is None:
        return jsonify(error="client introuvable"), 404
    db.audit(user["id"], "client_updated", None, {"client_id": client_id, "fields": sorted(changes)})
    return jsonify(client=commercial.public_client(client))


@app.delete("/clients/<int:client_id>")
def clients_delete(client_id):
    user, error = chat_auth()
    if error:
        return error
    if not db.delete_client(user["id"], client_id):
        return jsonify(error="client introuvable"), 404
    db.audit(user["id"], "client_deleted", None, {"client_id": client_id})
    return jsonify(status="deleted")


@app.get("/quotes")
def quotes_list():
    user, error = chat_auth()
    if error:
        return error
    status = request.args.get("status")
    try:
        status = commercial.clean_status(status) if status else None
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    archived = request.args.get("archived") in ("1", "true")
    items = db.list_quotes(user["id"], status, archived=archived)
    return jsonify(quotes=[commercial.public_quote_summary(q) for q in items])


@app.post("/quotes")
def quotes_create():
    user, error = chat_auth()
    if error:
        return error
    try:
        parsed = commercial.parse_quote(body().get("text"))
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    matches = db.find_clients(user["id"], parsed["client"])
    if len(matches) > 1:
        names = ", ".join(c["name"] for c in matches)
        return jsonify(error=f"Plusieurs clients correspondent : {names}. Précise le nom complet."), 409
    client = matches[0] if matches else None
    vat_rate = commercial.DEFAULT_VAT_RATE if parsed["vat_rate"] is None else parsed["vat_rate"]
    try:
        quote = db.create_quote(
            user["id"], client["id"] if client else None, client["name"] if client else parsed["client"],
            parsed["lines"], vat_rate, commercial.DEFAULT_CURRENCY, parsed["notes"],
        )
    except db.QuoteLimit as exc:
        return jsonify(error=f"Limite de {exc.args[0]} devis atteinte."), 409
    db.audit(user["id"], "quote_created", None, {"quote_id": quote["id"]})
    return jsonify(quote=commercial.public_quote(quote), registered=client is not None), 201


@app.get("/quotes/<ref>")
def quotes_get(ref):
    user, error = chat_auth()
    if error:
        return error
    quote = db.get_quote(user["id"], ref)
    if quote is None:
        return jsonify(error="devis introuvable"), 404
    return jsonify(quote=commercial.public_quote(quote))


@app.patch("/quotes/<ref>")
def quotes_update(ref):
    user, error = chat_auth()
    if error:
        return error
    data = body()
    if "archived" in data:  # archivage : le statut du devis n'est pas modifié
        if not isinstance(data["archived"], bool):
            return jsonify(error="archived doit être true ou false"), 400
        quote = db.set_quote_archived(user["id"], ref, data["archived"])
        if quote is None:
            return jsonify(error="devis introuvable"), 404
        db.audit(user["id"], "quote_archived" if data["archived"] else "quote_unarchived", None, {"quote_id": quote["id"]})
        return jsonify(quote=commercial.public_quote(quote))
    try:
        status = commercial.clean_status(data.get("status"))
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    quote = db.set_quote_status(user["id"], ref, status)
    if quote is None:
        return jsonify(error="devis introuvable"), 404
    db.audit(user["id"], "quote_status", None, {"quote_id": quote["id"], "status": status})
    return jsonify(quote=commercial.public_quote(quote))


@app.delete("/quotes/<ref>")
def quotes_delete(ref):
    user, error = chat_auth()
    if error:
        return error
    try:
        quote = db.delete_quote(user["id"], ref)
    except db.QuoteLocked:
        return jsonify(error="Un devis envoyé ou accepté ne peut pas être supprimé. Passe-le d'abord en refusé."), 409
    if quote is None:
        return jsonify(error="devis introuvable"), 404
    db.audit(user["id"], "quote_deleted", None, {"quote_id": quote["id"]})
    return jsonify(status="deleted")


@app.get("/quotes/<ref>/pdf")
def quotes_pdf(ref):
    user, error = chat_auth()
    if error:
        return error
    quote = db.get_quote(user["id"], ref)
    if quote is None:
        return jsonify(error="devis introuvable"), 404
    client = db.get_client(user["id"], quote["client_id"]) if quote["client_id"] else None
    pdf = quote_pdf.render(commercial.public_quote(quote), db.get_business(user["id"]), client)
    db.audit(user["id"], "quote_pdf", None, {"quote_id": quote["id"]})
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{quote["number"]}.pdf"', "X-Quote-Number": quote["number"]})


@app.get("/quotes/<ref>/mail")
def quotes_mail(ref):
    user, error = chat_auth()
    if error:
        return error
    quote = db.get_quote(user["id"], ref)
    if quote is None:
        return jsonify(error="devis introuvable"), 404
    client = db.get_client(user["id"], quote["client_id"]) if quote["client_id"] else None
    return jsonify(commercial.quote_mail(commercial.public_quote(quote), client, db.get_business(user["id"])))


@app.get("/business")
def business_get():
    user, error = chat_auth()
    if error:
        return error
    business = db.get_business(user["id"])
    return jsonify(business=commercial.public_business(business) if business else None)


@app.put("/business")
def business_set():
    user, error = chat_auth()
    if error:
        return error
    try:
        business = db.set_business(user["id"], **commercial.parse_business(body().get("text")))
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    db.audit(user["id"], "business_updated", None, {})
    return jsonify(business=commercial.public_business(business))


@app.delete("/business")
def business_delete():
    user, error = chat_auth()
    if error:
        return error
    if not db.delete_business(user["id"]):
        return jsonify(error="Aucun profil d'entreprise."), 404
    db.audit(user["id"], "business_updated", None, {})
    return jsonify(status="deleted")


@app.post("/reminders/claim")
def reminders_claim():
    """Rappels dus, pour le bot Telegram uniquement (jeton de service). Chaque rappel n'est rendu qu'une fois."""
    if not service_token_valid(request.headers.get("X-Fox-Service-Token")):
        return jsonify(error="non authentifie"), 401
    due = db.claim_due_reminders()
    return jsonify(reminders=[
        {"telegram_id": r["telegram_id"], "id": r["id"], "title": r["title"],
         "due_at": tasks.public({**r, "priority": "normale", "status": "a_faire", "overdue": True,
                                 "created_at": None, "done_at": None})["due_at"]}
        for r in due
    ])


# --- Mémoire ---------------------------------------------------------------------
@app.get("/memory")
def memory_list():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(items=[memory.public(i) for i in db.list_memories(user["id"])], private=db.private_active(user["id"]))


@app.post("/memory")
def memory_add():
    user, error = chat_auth()
    if error:
        return error
    try:
        item = memory.remember(user["id"], body().get("text"))
    except memory.MemoryInputError as exc:
        return jsonify(error=str(exc)), 400
    except db.MemoryLimit as exc:
        return jsonify(error=f"limite de {exc.args[0]} éléments atteinte : oublie-en un avec /memoire"), 409
    db.audit(user["id"], "memory_added", None, {"memory_id": item["id"], "mode": "direct"})
    return jsonify(item=memory.public(item)), 201


@app.delete("/memory/<int:memory_id>")
def memory_delete(memory_id):
    user, error = chat_auth()
    if error:
        return error
    if not db.delete_memory(user["id"], memory_id):
        return jsonify(error="élément introuvable"), 404
    db.audit(user["id"], "memory_deleted", None, {"memory_id": memory_id, "mode": "direct"})
    return jsonify(status="deleted")


@app.delete("/memory")
def memory_clear():
    user, error = chat_auth()
    if error:
        return error
    if body().get("confirm") != "all":
        return jsonify(error='confirmation requise : {"confirm": "all"}'), 400
    count = db.delete_all_memories(user["id"])
    db.audit(user["id"], "memory_cleared", None, {"count": count})
    return jsonify(status="deleted", count=count)


# --- Journal des actions ---------------------------------------------------------
@app.get("/journal")
def journal_list():
    user, error = chat_auth()
    if error:
        return error
    try:
        limit = min(max(int(request.args.get("limit", 15)), 1), 50)
    except ValueError:
        return jsonify(error="limit invalide"), 400
    return jsonify(entries=journal.entries(user["id"], limit))


# --- Briefing du matin -----------------------------------------------------------
@app.get("/briefing")
def briefing_get():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(**db.get_briefing(user["id"]))


@app.post("/briefing")
def briefing_set():
    user, error = chat_auth()
    if error:
        return error
    data = body()
    enabled = data.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return jsonify(error="enabled doit être true ou false"), 400
    if enabled is None and data.get("time") is None:
        return jsonify(error="rien à modifier : enabled et/ou time"), 400
    try:
        settings = briefing.configure(user["id"], enabled, data.get("time"))
    except briefing.BriefingInputError as exc:
        return jsonify(error=str(exc)), 400
    db.audit(user["id"], "briefing_set", None, {"enabled": settings["enabled"], "time": settings["time"]})
    return jsonify(**settings)


@app.get("/briefing/preview")
def briefing_preview():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(text=briefing.build(user["id"], user["role"]))


@app.post("/briefings/claim")
def briefings_claim():
    """Briefings dus, pour le bot Telegram uniquement. Chaque briefing n'est rendu qu'une fois par jour."""
    if not service_token_valid(request.headers.get("X-Fox-Service-Token")):
        return jsonify(error="non authentifie"), 401
    due = db.claim_due_briefings(datetime.now(tools.TZ), tools.TZ_NAME)
    items = []
    for entry in due:
        try:
            with tools.user_zone(entry["timezone"]):
                items.append({"telegram_id": entry["telegram_id"],
                              "text": briefing.build(entry["user_id"], entry["role"], datetime.now(tools.tz()))})
        except Exception:
            log.exception("echec de la construction du briefing")
    return jsonify(briefings=items)


# --- Fuseau horaire ---------------------------------------------------------------
def zone_payload(user):
    name = user.get("timezone")
    return {"timezone": tools.tz_name(), "default": tools.TZ_NAME, "custom": bool(name),
            "now": datetime.now(tools.tz()).isoformat(timespec="minutes")}


@app.get("/timezone")
def timezone_get():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(zone_payload(user))


@app.post("/timezone")
def timezone_set():
    user, error = chat_auth()
    if error:
        return error
    value = body().get("timezone")
    if not isinstance(value, str) or not value.strip():
        return jsonify(error="timezone est requis (nom de fuseau ou « defaut »)"), 400
    if timezones.fold(value) in ("defaut", "default", "auto"):
        name = None
    else:
        try:
            name = timezones.resolve(value)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    db.set_user_timezone(user["id"], name)
    db.audit(user["id"], "timezone_set", None, {"timezone": name})
    user = {**user, "timezone": name}
    tools.set_user_zone(name)
    return jsonify(zone_payload(user))


# --- Chantiers et comptabilité (phase F) ------------------------------------------------------
def _today():
    return datetime.now(tools.tz()).date()


def _project_json(project):
    return finance.public_project(project)


@app.get("/projects")
def projects_list():
    user, error = chat_auth()
    if error:
        return error
    try:
        status = finance.clean_status(request.args["status"]) if request.args.get("status") else None
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    archived = request.args.get("archived") in ("1", "true")
    items = finance_store.list_projects(user["id"], status, archived)
    return jsonify(projects=[_project_json(p) for p in items])


@app.post("/projects")
def projects_create():
    user, error = chat_auth()
    if error:
        return error
    data = body()
    try:
        fields = finance_store.new_project_fields(
            user["id"], data.get("name"), data.get("client"), data.get("quote"), data.get("budget"),
            data.get("start_date"), data.get("end_date"), data.get("notes"), _today(),
        )
        project = finance_store.create_project(user["id"], **fields)
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    except finance_store.DuplicateProject:
        return jsonify(error="Un chantier porte déjà ce nom."), 409
    except finance_store.ProjectLimit as exc:
        return jsonify(error=f"Limite de {exc.args[0]} chantiers atteinte."), 409
    db.audit(user["id"], "project_created", None, {"project_id": project["id"]})
    return jsonify(project=_project_json(project)), 201


@app.get("/projects/<int:project_id>")
def projects_get(project_id):
    user, error = chat_auth()
    if error:
        return error
    project = finance_store.get_project(user["id"], project_id)
    if project is None:
        return jsonify(error="chantier introuvable"), 404
    return jsonify(project=_project_json(project))


@app.patch("/projects/<int:project_id>")
def projects_update(project_id):
    user, error = chat_auth()
    if error:
        return error
    data = body()
    today = _today()
    changes = {}
    try:
        if "archived" in data:
            if not isinstance(data["archived"], bool):
                return jsonify(error="archived doit être true ou false"), 400
            changes["archived"] = data["archived"]
        if "status" in data:
            changes["status"] = finance.clean_status(data["status"])
        if "budget" in data:
            changes["budget"] = finance.parse_budget(data["budget"])
        for key in ("start_date", "end_date"):
            if key in data:
                changes[key] = finance.parse_optional_date(data[key], today)
        if "notes" in data:
            changes["notes"] = finance.clean_text(data["notes"], "La note", finance.NOTES_MAX)
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    if not changes:
        return jsonify(error="Rien à modifier."), 400
    project = finance_store.update_project(user["id"], project_id, changes)
    if project is None:
        return jsonify(error="chantier introuvable"), 404
    event = "project_archived" if changes.get("archived") is True else "project_unarchived" if changes.get("archived") is False else "project_updated"
    db.audit(user["id"], event, None, {"project_id": project_id})
    return jsonify(project=_project_json(project))


def _int_arg(name):
    value = request.args.get(name)
    return int(value) if value and value.isdigit() else None


@app.get("/ledger")
def ledger_list():
    user, error = chat_auth()
    if error:
        return error
    try:
        if request.args.get("month") == "all":  # toutes les écritures (fiche d'un chantier)
            start, end, month = None, None, "all"
        else:
            start, end, month = finance.parse_month(request.args.get("month"), _today())
        kind = finance.clean_kind(request.args["kind"]) if request.args.get("kind") else None
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    entries = finance_store.list_entries(user["id"], start, end, kind, _int_arg("project"))
    return jsonify(month=month, entries=[finance.public_entry(e) for e in entries])


@app.get("/ledger/summary")
def ledger_summary():
    user, error = chat_auth()
    if error:
        return error
    try:
        start, end, month = finance.parse_month(request.args.get("month"), _today())
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    summary = finance_store.summary(user["id"], start, end, _int_arg("project"))
    return jsonify(summary=finance.public_summary(summary, month))


@app.post("/ledger")
def ledger_create():
    user, error = chat_auth()
    if error:
        return error
    data = body()
    project_id = data.get("project")
    if project_id is not None and (not isinstance(project_id, int) or isinstance(project_id, bool)):
        return jsonify(error="project doit être le numéro du chantier"), 400
    try:
        entry = finance_store.add_entry(
            user["id"], finance.clean_kind(data.get("kind")), finance.parse_entry_amount(data.get("amount")),
            commercial.DEFAULT_CURRENCY, finance.parse_date(data.get("date"), _today()),
            finance.clean_text(data.get("description"), "La description", finance.DESC_MAX, required=True),
            finance.clean_text(data.get("category"), "La catégorie", finance.CATEGORY_MAX), project_id,
        )
    except commercial.CommercialInputError as exc:
        return input_error(exc)
    except LookupError:
        return jsonify(error="chantier introuvable"), 404
    except finance_store.LedgerLimit as exc:
        return jsonify(error=f"Limite de {exc.args[0]} écritures atteinte."), 409
    db.audit(user["id"], "ledger_entry_added", None, {"entry_id": entry["id"], "kind": entry["kind"]})
    return jsonify(entry=finance.public_entry(entry)), 201


@app.delete("/ledger/<int:entry_id>")
def ledger_delete(entry_id):
    user, error = chat_auth()
    if error:
        return error
    if not finance_store.delete_entry(user["id"], entry_id):
        return jsonify(error="écriture introuvable"), 404
    db.audit(user["id"], "ledger_entry_deleted", None, {"entry_id": entry_id})
    return jsonify(status="deleted")


# --- Confidentialité (phase 1b : réglages et information ; les niveaux ne contrôlent pas encore les envois) ----
def privacy_providers_for(role):
    return [
        dict(id=p.name, label=p.label, kind=p.kind, retention=providers.retention_note(p.name), available=role in p.roles)
        for p in providers.PROVIDERS.values()
    ]


def privacy_payload(user):
    saved = privacy_store.get_settings(user["id"])
    llm = [p for p in privacy_providers_for(user["role"]) if p["kind"] == providers.LLM and p["available"]]
    return dict(
        enforcement_active=privacy.ENFORCEMENT_ACTIVE,
        enforcement_notice=None if privacy.ENFORCEMENT_ACTIVE else (
            "Les niveaux sont enregistrés mais pas encore appliqués. Pour l'instant, FOX envoie tes messages à "
            "Gemini (propriétaire) ou à Groq (testeurs) comme avant, quel que soit le niveau. L'application arrive "
            "avec la phase 1d."
        ),
        level=saved["level"],
        levels=[
            dict(id=level, label=privacy.level_label(level), summary=privacy.LEVEL_INFO[level]["summary"], applied=privacy.ENFORCEMENT_ACTIVE)
            for level in (privacy.PROTEGE, privacy.STANDARD, privacy.STRICT)
        ],
        default_level=privacy.DEFAULT_LEVEL,
        preferred_provider=saved["preferred_provider"],
        provider_choices=[dict(id=p["id"], label=p["label"]) for p in llm],
        notification_detail=saved["notification_detail"],
        consent=dict(
            current_version=privacy.CONSENT_VERSION, version=saved["consent_version"],
            at=saved["consent_at"].isoformat() if saved["consent_at"] else None,
            read=saved["consent_version"] == privacy.CONSENT_VERSION,
            notice="Lire cette information ne t'engage à rien et ne constitue pas une autorisation d'envoi de données.",
        ),
        block_all=privacy.block_all(),
    )


def privacy_web_only(user):
    """Les réglages de confidentialité ne se changent que depuis le site (session + origine), jamais par le bot."""
    if request.headers.get("X-Fox-Service-Token") is not None:
        return jsonify(error="Ce réglage se change depuis le site de FOX, pas depuis Telegram."), 403
    return None


@app.get("/privacy/settings")
def privacy_settings_get():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(privacy_payload(user))


@app.post("/privacy/settings")
def privacy_settings_set():
    """Niveau, fournisseur préféré, détail des notifications. Enregistre seulement : rien n'est encore appliqué."""
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    changes = {}
    if "level" in data:
        if data["level"] not in privacy.LEVELS:
            return jsonify(error="niveau inconnu"), 400
        changes["level"] = data["level"]
    if "preferred_provider" in data:
        choice = data["preferred_provider"]
        if choice in (None, ""):
            changes["preferred_provider"] = None
        elif isinstance(choice, str) and providers.allowed_for_role(choice, user["role"]) and providers.get(choice).kind == providers.LLM:
            changes["preferred_provider"] = choice
        else:
            return jsonify(error="fournisseur indisponible pour ce compte"), 400
    if "notification_detail" in data:
        if data["notification_detail"] not in privacy.NOTIFICATION_DETAILS:
            return jsonify(error="détail de notification inconnu"), 400
        changes["notification_detail"] = data["notification_detail"]
    if not changes:
        return jsonify(error="aucun réglage à modifier"), 400
    privacy_store.save_settings(user["id"], **changes)
    if changes.get("level") == "strict":  # Strict : le serveur ne garde aucun message en attente d'une reprise
        privacy_store.cancel_held(user["id"])
    db.audit(user["id"], "privacy_settings", None, changes)
    return jsonify(privacy_payload(user))


@app.post("/privacy/consent")
def privacy_consent():
    """Enregistre que l'information (version et date) a été lue. Ne bloque rien et n'autorise aucun envoi."""
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    if data.get("version") != privacy.CONSENT_VERSION or isinstance(data.get("version"), bool):
        return jsonify(error="version de l'information inconnue", current_version=privacy.CONSENT_VERSION), 400
    privacy_store.record_consent(user["id"], privacy.CONSENT_VERSION)
    db.audit(user["id"], "privacy_consent", None, {"version": privacy.CONSENT_VERSION})
    return jsonify(privacy_payload(user))


@app.get("/privacy/info")
def privacy_info():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(
        enforcement_active=privacy.ENFORCEMENT_ACTIVE,
        providers=privacy_providers_for(user["role"]),
        declared=dict(
            gemini_tier=providers.gemini_tier(), groq_zdr=providers.groq_zdr_verified(),
            note="Ces garanties sont celles déclarées dans la configuration de ce serveur par son administrateur.",
        ),
        tracking=dict(
            active=True,
            notice="Chaque envoi à un fournisseur est noté ici : qui, quelles catégories de données, quand. Jamais le "
                   "contenu. Tant que les niveaux ne sont pas appliqués, la liste dit seulement ce qui a été envoyé et ce "
                   "que les règles auraient décidé.",
        ),
        categories=[
            dict(id="texte_libre", label="Ce que tu écris ou dis"),
            dict(id="personnel", label="Agenda, tâches, rappels, mémoire"),
            dict(id="metier", label="Clients, devis, chantiers, comptabilité"),
            dict(id="fichier", label="Contenu des fichiers joints"),
            dict(id="voix", label="Texte lu à voix haute par un service de synthèse"),
        ],
    )


# --- Autorisations d'envoi et messages retenus -------------------------------------------------
MAX_ACTIVE_GRANTS = 100
OPERATION_ID = re.compile(r"^[0-9a-f]{32}$")


def grant_json(grant):
    return dict(
        id=grant["id"], provider=grant["provider"], category=grant["category"], scope=grant["scope"],
        chat_id=grant["chat_id"], file_id=None if grant["file_id"] is None else str(grant["file_id"]),
        created_at=grant["created_at"].isoformat(), expires_at=grant["expires_at"].isoformat(),
    )


def held_json(held):
    return dict(
        operation_id=held["operation_id"], chat_id=held["chat_id"], provider=held["provider"],
        missing=held["missing"] or [], created_at=held["created_at"].isoformat(), expires_at=held["expires_at"].isoformat(),
        kind=held.get("kind", "message"),
    )


SEND_OUTCOMES = {
    "allowed": "autorisé", "observed_allowed": "envoyé (aucune règle appliquée)",
    "observed_would_need_grant": "envoyé (une autorisation aurait été demandée)",
    "observed_would_block": "envoyé (ton niveau l'aurait interdit)",
    "observed_no_context": "envoyé (origine non identifiée)", "blocked_kill_switch": "bloqué (interrupteur d'urgence)",
}


@app.get("/privacy/sends")
def privacy_sends():
    """Derniers envois à des fournisseurs externes : métadonnées seulement (fournisseur, catégories, résultat)."""
    user, error = chat_auth()
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    try:
        limit = max(1, min(int(request.args.get("limit", 30)), 100))
    except ValueError:
        limit = 30
    with db.cursor() as cur:
        cur.execute(
            "SELECT created_at, details FROM audit_log WHERE user_id = %s AND event = 'egress' ORDER BY id DESC LIMIT %s",
            (user["id"], limit),
        )
        rows = cur.fetchall()
    sends = []
    for created_at, details in rows:
        provider = providers.get(details.get("provider"))
        outcome = str(details.get("outcome", ""))
        sends.append(dict(
            at=created_at.isoformat(), provider=details.get("provider"), label=provider.label if provider else details.get("provider"),
            categories=list(details.get("categories") or []), outcome=outcome,
            outcome_label=SEND_OUTCOMES.get(outcome, outcome), segments=details.get("segments", 0),
            applied=not outcome.startswith("observed"),
        ))
    return jsonify(sends=sends, enforcement_active=privacy.ENFORCEMENT_ACTIVE)


@app.get("/privacy/grants")
def privacy_grants_list():
    """Autorisations actives et messages en attente d'autorisation : métadonnées seulement, jamais de contenu."""
    user, error = chat_auth()
    if error:
        return error
    if refused := privacy_web_only(user):  # comme toute la section : jamais via le jeton de service du bot
        return refused
    return jsonify(
        grants=[grant_json(g) for g in privacy_store.list_active(user["id"])],
        held=[held_json(h) for h in privacy_store.list_held(user["id"])],
    )


@app.post("/privacy/grants")
def privacy_grants_create():
    """Crée une autorisation. Action explicite de l'utilisateur depuis le site : jamais décidée par le modèle ni le bot.

    « message » : seulement pour un message retenu de cet utilisateur, pour ce fournisseur et une catégorie manquante.
    « conversation » : pour une conversation de cet utilisateur (12 heures au plus, durée fixée par le serveur).
    """
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    provider, category, scope = data.get("provider"), data.get("category"), data.get("scope")
    chat_id, file_id, operation_id = data.get("chat_id"), data.get("file_id"), data.get("operation_id")
    if not all(isinstance(v, str) for v in (provider, category, scope)):
        return jsonify(error="provider, category et scope sont requis"), 400
    if not providers.allowed_for_role(provider, user["role"]):
        return jsonify(error="fournisseur indisponible pour ce compte"), 400
    if chat_id is not None and (isinstance(chat_id, bool) or not isinstance(chat_id, int)):
        return jsonify(error="chat_id invalide"), 400
    if file_id is not None:
        try:
            file_id = str(uuid.UUID(str(file_id)))
        except ValueError:
            return jsonify(error="identifiant de fichier invalide"), 400
    if operation_id is not None and not (isinstance(operation_id, str) and OPERATION_ID.match(operation_id)):
        return jsonify(error="identifiant d'opération invalide"), 400
    if len(privacy_store.list_active(user["id"])) >= MAX_ACTIVE_GRANTS:
        return jsonify(error="trop d'autorisations actives : révoque-en avant d'en créer", code="too_many_grants"), 429
    if scope == "message":
        held = privacy_store.held_info(user["id"], operation_id) if operation_id else None
        if held is None:
            return jsonify(error="aucun message en attente pour cette opération", code="held_not_found"), 404
        if provider != held["provider"] or category not in held["missing"]:
            return jsonify(error="cette autorisation ne correspond pas à ce qui est demandé pour ce message"), 400
        chat_id = held["chat_id"]
    try:
        grant_id = privacy_store.create_grant(
            user["id"], provider, category, scope, chat_id=chat_id, file_id=file_id, operation_id=operation_id,
        )
    except privacy_store.GrantError as exc:
        return jsonify(error=str(exc)), 400
    db.audit(user["id"], "privacy_grant", None, dict(
        grant_id=grant_id, provider=provider, category=category, scope=scope, chat_id=chat_id, file_id=file_id,
    ))
    grant = next(g for g in privacy_store.list_active(user["id"]) if g["id"] == grant_id)
    return jsonify(grant=grant_json(grant)), 201


@app.delete("/privacy/grants/<int:grant_id>")
def privacy_grants_revoke(grant_id):
    user, error = authenticate(body())
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    if not privacy_store.revoke(user["id"], grant_id):
        return jsonify(error="autorisation introuvable"), 404
    db.audit(user["id"], "privacy_grant_revoked", None, dict(grant_id=grant_id))
    return jsonify(revoked=1)


@app.post("/privacy/grants/revoke-all")
def privacy_grants_revoke_all():
    user, error = authenticate(body())
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    count = privacy_store.revoke_all(user["id"])
    db.audit(user["id"], "privacy_grant_revoked", None, dict(all=True, count=count))
    return jsonify(revoked=count)


def held_operation_id(operation_id):
    if not OPERATION_ID.match(operation_id):
        return jsonify(error="identifiant d'opération invalide"), 400
    return None


def resume_response(response, text=None, code=None):
    """Réponse de reprise enrichie du texte du message quand le serveur l'a gardé : jamais de perte silencieuse."""
    response = make_response(response)
    payload = response.get_json(silent=True)
    if isinstance(payload, dict) and text is not None:
        payload["message_text"] = text
        response = make_response(jsonify(payload), response.status_code)
    return response


def uncertain_response(info, text):
    """Reprise impossible sans risque de doublon : un effet de bord a eu lieu (ou a peut-être eu lieu)."""
    effects = info["payload"].get("effects") or []
    names = ", ".join(e["tool"] for e in effects) or "?"
    undone = [e["tool"] for e in effects if not e.get("done")]
    if undone:
        error = ("Interruption pendant l'exécution de « %s » : le résultat est incertain. FOX ne relance rien "
                 "automatiquement. Vérifie le résultat avant de réessayer." % ", ".join(undone))
        code = "operation_uncertain"
    else:
        error = ("FOX avait déjà exécuté « %s » avant d'être interrompu. Il ne reprend pas automatiquement : vérifie "
                 "le résultat, puis renvoie ton message si besoin." % names)
        code = "grant_required_not_resumable"
    return resume_response((jsonify(error=error, code=code, resumable=False, tools=[e["tool"] for e in effects]), 409), text)


@app.post("/privacy/held/<operation_id>/resume")
def privacy_held_resume(operation_id):
    """Reprend un message retenu une fois les autorisations données. Réservé au site.

    Atomique et sans perte silencieuse : la reprise est « prise » par un verrou de ligne (état `processing` avec bail),
    le message reste en base jusqu'à l'issue. Deux reprises simultanées : une seule aboutit, l'autre reçoit
    `resume_in_progress`. Chaque outil à effet de bord est noté en base AVANT son lancement : après un arrêt du serveur,
    une reprise sans effet noté repart de zéro ; avec un effet noté, elle devient `operation_uncertain` et n'est JAMAIS
    relancée. Une panne sans effet laisse le message en attente (réessayable) ; une nouvelle autorisation manquante le
    retient de nouveau (même identifiant). Mode privé : le client renvoie le texte dans la requête.
    """
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    if bad := held_operation_id(operation_id):
        return bad
    user_id = user["id"]
    not_found = (jsonify(error="ce message n'est plus en attente (expiré, annulé ou déjà repris)", code="held_not_found"), 404)
    info = privacy_store.held_info(user_id, operation_id)
    if info is None:
        return not_found
    if info["kind"] != "message":  # courrier, voix : pas de reprise automatique, le site renvoie la demande
        return jsonify(error="Cette opération ne se reprend pas toute seule : renvoie ta demande avec cet identifiant.",
                       code="not_resumable_kind"), 400
    settings = privacy_store.get_settings(user_id)
    if privacy.decide(settings["level"], privacy.TEXTE_LIBRE, settings["consented"]) == privacy.BLOCKED:
        privacy_store.cancel_held(user_id)  # Strict : rien n'est gardé, rien n'est envoyé
        return jsonify(error="Ton niveau de confidentialité n'autorise pas cet envoi : rien n'a été envoyé.",
                       code="privacy_blocked"), 403
    if not info["content_kept"] and not isinstance(data.get("text"), str):
        return jsonify(error="Mode privé : renvoie le texte du message pour le reprendre.", code="message_required"), 400
    if info["state"] == "held":
        covered = privacy_store.covered_categories(user_id, info["provider"], operation_id=operation_id, chat_id=info["chat_id"])
        still = [c for c in info["missing"] if c != "fichier" and c not in covered]
        if still:  # rien n'est pris : le message reste en attente
            return jsonify(
                error="Il manque encore une autorisation.", code="grant_required", resumable=True,
                provider=info["provider"], missing=still, operation_id=operation_id,
            ), 409
    status, claimed = privacy_store.claim_held(user_id, operation_id)
    if status == "missing":
        return not_found
    if status == "in_progress":
        return jsonify(error="Cette reprise est déjà en cours.", code="resume_in_progress"), 409
    kept_text = (claimed["payload"].get("text") if claimed and info["content_kept"] else None)
    if status == "uncertain":
        return uncertain_response(claimed, kept_text)
    claim, payload = claimed["claim"], claimed["payload"]
    if info["content_kept"]:
        resumed = {"text": payload.get("text"), "files": payload.get("files") or [], "voice": payload.get("voice") is True}
    else:
        resumed = {"text": data.get("text"), "files": data.get("files") or [], "voice": data.get("voice") is True}
    resumed["chat_id"] = claimed["chat_id"]

    def sink(kind, tool, index):
        privacy_store.record_effect(user_id, operation_id, claim, kind, tool, index)

    db.audit(user_id, "privacy_held", None, dict(operation_id=operation_id, outcome="resumed", provider=payload.get("provider")))
    def guard():
        if not privacy_store.touch_lease(user_id, operation_id, claim):  # contrôle ET renouvellement atomiques
            raise operation.LeaseLost()

    try:
        with LeaseKeeper(user_id, operation_id, claim):  # renouvelle le bail tant que ce traitement est vivant
            response = make_response(run_message(
                user, resumed, operation_id=operation_id, quota_reserved=payload.get("quota_reserved") is True,
                effect_sink=sink, lease_guard=guard,
            ))
    except Exception:  # noqa: BLE001 - un arrêt brutal (non-Exception) laisse « processing » pour la reprise sûre
        log.exception("reprise en échec")
        response = make_response(jsonify(error="service indisponible"), 502)
    ours = privacy_store.held_ours(user_id, operation_id, claim)
    if ours is None:  # nouvelle retenue (autorisation manquante), ou ligne disparue : la réponse dit déjà tout
        return response
    effects = ours["payload"].get("effects") or []
    if response.status_code == 200:
        privacy_store.finish_held(user_id, operation_id, claim, "delete")
        return response
    if response.status_code == 403:  # niveau devenu Strict pendant la reprise : on ne garde rien
        privacy_store.finish_held(user_id, operation_id, claim, "delete")
        return response
    if effects:  # un effet de bord a eu lieu ou peut avoir eu lieu : jamais relancé ; le texte est rendu à l'utilisateur
        privacy_store.finish_held(user_id, operation_id, claim, "uncertain")
        return uncertain_response(ours, kept_text if info["content_kept"] else None)
    privacy_store.finish_held(user_id, operation_id, claim, "release")  # panne sans effet : le message reste réessayable
    return resume_response(response, kept_text)


@app.post("/privacy/held/<operation_id>/cancel")
def privacy_held_cancel(operation_id):
    user, error = authenticate(body())
    if error:
        return error
    if refused := privacy_web_only(user):
        return refused
    if bad := held_operation_id(operation_id):
        return bad
    if privacy_store.cancel_held(user["id"], operation_id) == 0:
        return jsonify(error="ce message n'est plus en attente", code="held_not_found"), 404
    db.audit(user["id"], "privacy_held", None, dict(operation_id=operation_id, outcome="cancelled"))
    return jsonify(cancelled=1)


# --- Notifications push (rappels hors onglet) -------------------------------------------------
@app.get("/push/config")
def push_config():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(
        enabled=webpush.configured(), public_key=os.environ.get("VAPID_PUBLIC_KEY") if webpush.configured() else None,
        devices=push_store.count(user["id"]), missing=webpush.missing(),
    )


@app.post("/push/subscribe")
def push_subscribe():
    user, error = chat_auth()
    if error:
        return error
    if not webpush.configured():
        return jsonify(error="Les notifications ne sont pas configurées sur ce serveur."), 409
    data = body()
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    endpoint, p256dh, auth = data.get("endpoint"), keys.get("p256dh"), keys.get("auth")
    if not all(isinstance(v, str) and 0 < len(v) <= 2000 for v in (endpoint, p256dh, auth)):
        return jsonify(error="Abonnement incomplet."), 400
    if not webpush.endpoint_allowed(endpoint):
        return jsonify(error="Ce service de notification n'est pas accepté."), 400
    try:
        if len(webpush.b64d(p256dh)) != 65 or len(webpush.b64d(auth)) != 16:
            raise ValueError
    except Exception:  # noqa: BLE001 - toute clé illisible ou de mauvaise taille
        return jsonify(error="Clés d'abonnement invalides."), 400
    try:
        push_store.add(user["id"], endpoint, p256dh, auth)
    except push_store.TooManyDevices as exc:
        return jsonify(error=f"Limite de {exc.args[0]} appareils atteinte : désactivez-en un d'abord."), 409
    db.audit(user["id"], "push_enabled", None, None)
    return jsonify(status="subscribed", devices=push_store.count(user["id"])), 201


@app.post("/push/unsubscribe")
def push_unsubscribe():
    user, error = chat_auth()
    if error:
        return error
    endpoint = body().get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return jsonify(error="Appareil inconnu."), 400
    if push_store.remove(user["id"], endpoint):
        db.audit(user["id"], "push_disabled", None, None)
    return jsonify(status="unsubscribed", devices=push_store.count(user["id"]))


@app.post("/push/test")
def push_test():
    user, error = chat_auth()
    if error:
        return error
    if not webpush.configured():
        return jsonify(error="Les notifications ne sont pas configurées sur ce serveur."), 409
    if push_store.count(user["id"]) == 0:
        return jsonify(error="Aucun appareil enregistré : activez d'abord les notifications."), 404
    sent = push_delivery.deliver(user["id"], {"title": "FOX", "body": "Les notifications fonctionnent.", "url": "/reglages", "tag": "test"})
    return jsonify(sent=sent)


# --- E-mails ---------------------------------------------------------------------
def mail_endpoint(field, operation, audit_event):
    """Opération sur un texte collé (rédiger, améliorer, résumer). Quotas et erreurs comme /message."""
    data = body()
    user, error = authenticate(data)
    if error:
        return None, error
    text = (data.get(field) or "").strip()
    if not text:
        return None, (jsonify(error=f"{field} est requis"), 400)
    if len(text) > MAX_INPUT_CHARS:
        return None, (jsonify(error="texte trop long"), 413)
    operation_id, supplied = standalone_operation_id(data)
    if operation_id is None:
        return None, (jsonify(error="identifiant d'opération invalide"), 400)
    provider = "gemini" if user["role"] == "owner" else "groq"  # même routage que agent.complete
    operation_id, supplied, fp, mismatch = standalone_bind(user, "mail", operation_id, supplied, text)
    if mismatch:
        return None, mismatch
    if refused := standalone_refusal(user, "mail", provider, [egress.Segment(privacy.TEXTE_LIBRE)], operation_id, fp=fp):
        return None, refused
    if not standalone_claim(user["id"], operation_id, supplied, fp):
        return None, (jsonify(error="Cette opération est déjà en cours.", code="resume_in_progress"), 409)
    settled = False
    try:
        user_calls, user_tokens = user_limits(user["role"])
        try:
            db.reserve_quota(user["id"], user_calls, user_tokens, MAX_CALLS_PER_DAY, MAX_TOKENS_PER_DAY)
        except db.QuotaExceeded as exc:
            return None, (jsonify(error="plafond journalier atteint", code="quota_exceeded", scope=exc.scope), 429)
        privacy_tokens = privacy.begin()
        egress_token = egress.begin(user["id"], user["role"], operation_id=operation_id)
        privacy.mark(privacy.TEXTE_LIBRE)  # le texte collé est du texte libre de l'utilisateur
        try:
            result, tokens = operation(user, text)
        except agent.SendBlocked as exc:
            refusal = exc.refusal
            if refusal is not None and refusal.code == "blocked" and refusal.missing and not privacy.block_all():
                return None, (jsonify(error="Ton niveau de confidentialité n'autorise pas cet envoi : rien n'a été envoyé.",
                                      code="privacy_blocked", provider=refusal.provider, missing=list(refusal.missing)), 403)
            if refusal is not None and refusal.code == "grant_required" and not privacy.block_all():
                return None, (jsonify(error="Une autorisation a changé pendant la demande : renvoie-la.", code="grant_required",
                                      resumable=False, provider=refusal.provider, missing=list(refusal.missing)), 409)
            return None, (jsonify(error="modele indisponible", code="model_unavailable"), 503)
        except mail.MailInputError as exc:
            return None, (jsonify(error=str(exc)), 400)
        except agent.ProviderQuotaExceeded:
            return None, (jsonify(error="capacite du service atteinte", code="capacity_reached"), 503)
        except agent.LLMUnavailable:
            return None, (jsonify(error="modele indisponible", code="model_unavailable"), 503)
        except transport.errors.APIError as exc:
            log.error("Erreur Gemini non temporaire (code=%s, statut=%s) : %s", exc.code, exc.status, exc.message)
            return None, (jsonify(error="erreur modele", code="upstream_error", upstream_status=exc.code), 502)
        except Exception:
            log.exception("echec de l'operation e-mail")
            return None, (jsonify(error="service indisponible"), 502)
        finally:
            egress.end(egress_token)
            privacy.end(privacy_tokens)
        settled = True
        if tokens:
            db.add_tokens(user["id"], tokens)
        db.audit(user["id"], audit_event, None, {})
        return (user, result), None
    finally:
        standalone_finish(user["id"], operation_id, supplied, settled)


@app.post("/mail/draft")
def mail_draft():
    done, error = mail_endpoint("instruction", lambda user, text: mail.draft(user["role"], text), "mail_draft")
    if error:
        return error
    return jsonify(**done[1])


@app.post("/mail/improve")
def mail_improve():
    done, error = mail_endpoint("text", lambda user, text: mail.improve(user["role"], text), "mail_improve")
    if error:
        return error
    return jsonify(text=done[1])


@app.post("/mail/summary")
def mail_summary():
    done, error = mail_endpoint("text", lambda user, text: mail.summarize(user["role"], text), "mail_summary")
    if error:
        return error
    user, result = done
    return jsonify(summary=result["summary"], pending=mail.propose_tasks(user["id"], result["tasks"]))


# --- Voix de FOX (conversation orale) ---------------------------------------------------------
def voice_limit(role):
    return OWNER_VOICE_CHARS_PER_DAY if role == accounts.ROLE_OWNER else TESTER_VOICE_CHARS_PER_DAY


def voice_config_payload(user):
    saved = db.get_voice_settings(user["id"])
    chain = speech.providers()
    return dict(
        enabled=speech.enabled(), providers=chain,
        voice_choice=bool(chain) and chain[0] == "gemini",  # le choix de la voix ne vaut que pour Gemini
        voice=saved["voice"] or speech.voice_name(), voices=[{"name": n, "label": l} for n, l in speech.GEMINI_VOICES],
        speed=saved["speed"], daily_limit=voice_limit(user["role"]), used=db.voice_used(user["id"]),
    )


@app.get("/voice/config")
def voice_config():
    user, error = chat_auth()
    if error:
        return error
    return jsonify(voice_config_payload(user))


@app.post("/voice/settings")
def voice_settings_set():
    """Voix et vitesse de lecture de l'utilisateur. `voice` : nom d'une voix Gemini (null = voix par défaut)."""
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    current = db.get_voice_settings(user["id"])
    voice = current["voice"]
    speed = current["speed"]
    if "voice" in data:
        if data["voice"] in (None, ""):
            voice = None
        elif speech.valid_voice(data["voice"]):
            voice = data["voice"]
        else:
            return jsonify(error="voix inconnue"), 400
    if "speed" in data:
        speed = speech.valid_speed(data["speed"])
        if speed is None:
            return jsonify(error=f"speed doit être un nombre entre {speech.MIN_SPEED} et {speech.MAX_SPEED}"), 400
    db.set_voice_settings(user["id"], voice, speed)
    db.audit(user["id"], "voice_settings", None, {"voice": voice, "speed": speed})
    return jsonify(voice_config_payload(user))


@app.post("/voice/speak")
def voice_speak():
    """Lit un texte à voix haute : renvoie un fichier son (WAV). Rien n'est enregistré, même en mode privé."""
    data = body()
    user, error = authenticate(data)
    if error:
        return error
    if not speech.enabled():
        return jsonify(error="la voix est désactivée", code="voice_disabled"), 409
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return jsonify(error="text est requis"), 400
    spoken = speech.clean_for_speech(text)
    if not spoken:
        return jsonify(error="rien à lire"), 400
    operation_id, supplied = standalone_operation_id(data)
    if operation_id is None:
        return jsonify(error="identifiant d'opération invalide"), 400
    chain = speech.providers()
    operation_id, supplied, fp, mismatch = standalone_bind(user, "voice", operation_id, supplied, spoken)
    if mismatch:
        return mismatch
    segments, chat_id = history_gate.spoken_segments(user["id"], spoken, raw=text)
    if chain and (refused := standalone_refusal(
            user, "voice", "elevenlabs" if chain[0] == "elevenlabs" else "gemini_tts", segments, operation_id, chat_id, fp)):
        return refused
    if not standalone_claim(user["id"], operation_id, supplied, fp):
        return jsonify(error="Cette opération est déjà en cours.", code="resume_in_progress"), 409
    settled = False
    try:
        if not db.reserve_voice_chars(user["id"], len(spoken), voice_limit(user["role"])):
            return jsonify(error="plafond de voix atteint pour aujourd'hui", code="voice_quota"), 429
        started = time.monotonic()
        egress_token = egress.begin(user["id"], user["role"], chat_id=chat_id, operation_id=operation_id)
        try:
            audio, mimetype, provider = speech.synthesize_audio(
                spoken, voice=speech.valid_voice(data.get("voice")) or db.get_voice_settings(user["id"])["voice"],
                segments=segments,
            )
        except speech.SpeechError as exc:
            db.release_voice_chars(user["id"], len(spoken))
            log.warning("synthèse vocale échouée (%s) : %s", exc.code, exc.message)
            if exc.code == "blocked" and exc.refusal is not None and not privacy.block_all():
                code = "privacy_blocked" if exc.refusal.code == "blocked" else "grant_required"
                return jsonify(error="Envoi à la voix refusé : rien n'a été envoyé.", code=code,
                               provider=exc.refusal.provider, missing=list(exc.refusal.missing)), 403 if code == "privacy_blocked" else 409
            if exc.code == "busy":
                return jsonify(error="la voix est saturée, réessayez dans un instant", code="voice_busy"), 429
            return jsonify(error="la voix est indisponible pour le moment", code="voice_unavailable"), 502
        finally:
            egress.end(egress_token)
        settled = True
        elapsed = int((time.monotonic() - started) * 1000)
        log.info("voix : %d caractères, %d ms, moteur %s", len(spoken), elapsed, provider)
        return Response(audio, mimetype=mimetype, headers={"Cache-Control": "no-store", "X-Voice-Provider": provider, "X-Voice-Ms": str(elapsed)})
    finally:
        standalone_finish(user["id"], operation_id, supplied, settled)
