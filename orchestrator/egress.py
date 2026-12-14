"""Passerelle d'envoi de données vers l'extérieur.

Phase 1c (C1) : les appels aux modèles (Gemini, Groq) passent par transport.py, qui appelle `gate()` avant
CHAQUE envoi. Tant que privacy.ENFORCEMENT_ACTIVE est fausse, `gate()` observe : il journalise ce qui
aurait été refusé sans interrompre l'opération. Une seule exception, prioritaire sur tout : PRIVACY_BLOCK_ALL=1
bloque réellement tous les envois, observation ou non. speech.py et mail.py seront raccordés plus tard (C4).

Principes (déjà garantis ici) :
- refus par défaut : sans contexte de requête, rien ne part (fail closed) ;
- la décision vient de la politique pure (privacy.py) et des autorisations relues en base à CHAQUE appel ;
- tous les tours d'outils d'une même opération partagent son autorisation « message » ;
- le journal garde seulement des métadonnées (fournisseur, catégories, tailles), jamais de contenu.
Ce module n'importe aucune bibliothèque réseau : il autorise, il n'envoie pas.
"""
import contextvars
import logging
import uuid
from dataclasses import dataclass, field
from typing import Optional

import db
import operation
import privacy
import privacy_store
import providers

log = logging.getLogger("egress")


@dataclass(frozen=True)
class Context:
    user_id: int
    role: str
    level: str
    consented: bool
    operation_id: str
    chat_id: Optional[int] = None


@dataclass(frozen=True)
class Segment:
    """Un morceau de contenu destiné à partir, avec sa catégorie (jamais déclarée par le modèle)."""
    category: str
    file_id: Optional[str] = None
    size: int = 0


class EgressRefused(Exception):
    """Envoi refusé. `code` : no_context, provider, blocked ou grant_required ; `missing` : ce qui manque."""

    def __init__(self, code, missing=(), provider=None):
        super().__init__(code)
        self.code = code
        self.missing = tuple(missing)
        self.provider = provider


@dataclass
class Authorization:
    provider: str
    grants: list = field(default_factory=list)
    segments: int = 0
    size: int = 0


_CONTEXT = contextvars.ContextVar("fox_egress_context", default=None)


def new_operation_id():
    return uuid.uuid4().hex


def begin(user_id, role, chat_id=None, operation_id=None):
    """Ouvre le contexte d'une requête (niveau et consentement lus en base). Retourne le jeton pour end()."""
    settings = privacy_store.get_settings(user_id)
    context = Context(
        user_id=user_id, role=role, level=settings["level"], consented=settings["consented"],
        operation_id=operation_id or new_operation_id(), chat_id=chat_id,
    )
    return _CONTEXT.set(context)


def end(token):
    _CONTEXT.reset(token)


def current():
    return _CONTEXT.get()


def authorize(provider, segments):
    """Autorise (ou refuse) l'envoi de ces segments à ce fournisseur. À appeler avant CHAQUE appel sortant.

    Lève EgressRefused. Retourne une Authorization (les autorisations utilisées sont notées au journal).
    """
    context = _CONTEXT.get()
    if context is None:
        raise EgressRefused("no_context", provider=provider)
    if not providers.allowed_for_role(provider, context.role):
        raise EgressRefused("provider", provider=provider)
    if privacy.block_all():
        raise EgressRefused("blocked", provider=provider)

    granted, missing = [], []
    seen = set()
    for segment in segments:
        key = (segment.category, segment.file_id)
        if key in seen:
            continue
        seen.add(key)
        verdict = privacy.decide(context.level, segment.category, context.consented)
        if verdict == privacy.BLOCKED:
            raise EgressRefused("blocked", [segment.category], provider)
        if verdict == privacy.ALLOWED:
            continue
        grant_id = privacy_store.use_grant(
            context.user_id, provider, segment.category,
            operation_id=context.operation_id, chat_id=context.chat_id, file_id=segment.file_id,
        )
        if grant_id is None:
            missing.append(segment.category)
        else:
            granted.append(grant_id)
    if missing:
        raise EgressRefused("grant_required", missing, provider)

    result = Authorization(provider, granted, len(list(segments)), sum(s.size for s in segments))
    record(context, provider, segments, "authorized", granted)
    return result


def preflight(provider, segments):
    """Contrôle SANS rien consommer ni journaliser : cet envoi serait-il refusé maintenant ?

    Sert aux demandes qui n'ont pas de conversation (courrier, voix) pour répondre avant de compter un quota.
    Retourne None (rien à signaler, ou application inactive) ou l'EgressRefused qui serait levée. Le vrai
    contrôle reste celui de gate(), au moment de l'envoi."""
    context = _CONTEXT.get()
    if not privacy.ENFORCEMENT_ACTIVE or privacy.block_all():
        return None
    if context is None:
        return EgressRefused("no_context", provider=provider)
    if not providers.allowed_for_role(provider, context.role):
        return EgressRefused("provider", provider=provider)
    covered_now = covered_files = None
    missing = []
    for segment in segments:
        verdict = privacy.decide(context.level, segment.category, context.consented)
        if verdict == privacy.BLOCKED:
            return EgressRefused("blocked", [segment.category], provider)
        if verdict != privacy.NEEDS_GRANT:
            continue
        kwargs = dict(operation_id=context.operation_id, chat_id=context.chat_id)
        if segment.category == privacy.FICHIER:
            if covered_files is None:
                covered_files = privacy_store.covered_files(context.user_id, provider, **kwargs)
            if segment.file_id is None or str(segment.file_id) not in covered_files:
                missing.append(segment.category)
        else:
            if covered_now is None:
                covered_now = privacy_store.covered_categories(context.user_id, provider, **kwargs)
            if segment.category not in covered_now:
                missing.append(segment.category)
    if missing:
        return EgressRefused("grant_required", list(dict.fromkeys(missing)), provider)
    return None


def record(context, provider, segments, outcome, grants=()):
    """Journal d'audit (événement « egress ») : métadonnées seulement, jamais de contenu ni de nom de fichier."""
    segments = list(segments)
    details = {
        "provider": provider,
        "categories": sorted({s.category for s in segments}),
        "operation_id": context.operation_id,
        "grants": list(grants),
        "segments": len(segments),
        "size": sum(s.size for s in segments),
        "outcome": outcome,
        "chat_id": context.chat_id,
        "file_ids": [s.file_id for s in segments if s.file_id],
    }
    try:
        db.audit(context.user_id, "egress", None, details)
    except Exception:  # un journal en panne ne doit pas autoriser ni empêcher silencieusement : on le signale
        log.exception("écriture du journal d'envoi impossible")
        raise


# --- Mode observation (phase 1c) ---------------------------------------------------------------------
OBSERVED_ALLOWED = "observed_allowed"
OBSERVED_WOULD_NEED_GRANT = "observed_would_need_grant"
OBSERVED_WOULD_BLOCK = "observed_would_block"
OBSERVED_NO_CONTEXT = "observed_no_context"
KILL_SWITCH = "blocked_kill_switch"


def _segments_from_box():
    categories = privacy.peek()
    if categories is None:  # aucune boîte d'étiquetage : origine inconnue, donc toutes les catégories
        categories = privacy.DATA_CATEGORIES
    return [Segment(category) for category in categories]


def _observe(context, provider, segments):
    """Évalue sans rien consommer ni refuser. Retourne le résultat observé (jamais d'exception)."""
    if not providers.allowed_for_role(provider, context.role):
        return OBSERVED_WOULD_BLOCK
    covered_now = None
    outcome = OBSERVED_ALLOWED
    for segment in segments:
        verdict = privacy.decide(context.level, segment.category, context.consented)
        if verdict == privacy.BLOCKED:
            return OBSERVED_WOULD_BLOCK
        if verdict == privacy.NEEDS_GRANT:
            if covered_now is None:
                covered_now = privacy_store.covered_categories(
                    context.user_id, provider, operation_id=context.operation_id, chat_id=context.chat_id
                )
            if segment.category not in covered_now:  # « fichier » n'est jamais couvert ici : par fichier
                outcome = OBSERVED_WOULD_NEED_GRANT
    return outcome


def gate(provider, segments=None):
    """Point de passage obligatoire avant tout envoi vers un fournisseur externe.

    - PRIVACY_BLOCK_ALL=1 : refus réel (EgressRefused « blocked »), toujours, avant toute autre règle.
    - ENFORCEMENT_ACTIVE vraie : `authorize()` complet (sans contexte : refus).
    - sinon : observation. Ne refuse rien, ne consomme aucune autorisation, ne laisse au journal que des
      métadonnées. Une panne du journal n'interrompt pas l'opération observée.
    Retourne le résultat (chaîne) ou une Authorization.
    """
    context = _CONTEXT.get()
    if privacy.block_all():
        if context is not None:
            _record_safely(context, provider, segments or [], KILL_SWITCH)
        raise EgressRefused("blocked")
    operation.ensure_active()  # une reprise qui a perdu son bail n'envoie plus rien
    if privacy.ENFORCEMENT_ACTIVE:
        return authorize(provider, segments if segments is not None else _segments_from_box())
    if context is None:
        log.warning("envoi vers %s hors contexte de requête (observé, non bloqué)", provider)
        return OBSERVED_NO_CONTEXT
    if segments is None:
        segments = _segments_from_box()
    outcome = _observe(context, provider, segments)
    _record_safely(context, provider, segments, outcome)
    return outcome


def refuse_if_killed():
    """Pré-contrôle sans journal : évite de consommer un quota quand l'interrupteur d'urgence est actif."""
    if privacy.block_all():
        raise EgressRefused("blocked")


def _record_safely(context, provider, segments, outcome):
    try:
        record(context, provider, segments, outcome)
    except Exception:  # observation : on signale, on n'interrompt pas
        log.warning("journal d'envoi indisponible (observation poursuivie)")
