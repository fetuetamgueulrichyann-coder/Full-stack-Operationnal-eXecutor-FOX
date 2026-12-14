"""Nettoyage du contexte temporaire du mode privé (`private_context`), indépendant de tout le reste.

Règle : un échange privé n'est lu que pendant PRIVATE_CONTEXT_MINUTES minutes (30 par défaut) ; ce module garantit qu'il
ne reste pas non plus en base bien plus longtemps. Il n'y a AUCUNE boucle de fond : la fonction
`run_if_due()` est simplement appelée par quatre points, chacun cadencé par un minuteur en mémoire :
  - le service `push_worker` (un seul processus, à chaque tour de boucle, donc dès son démarrage) ;
  - `bootstrap.py` au démarrage du conteneur (avant gunicorn) ;
  - `app.maybe_purge()` à l'arrivée d'un message (filet de sécurité si le service est arrêté) ;
  - `GET /health` (appelé toutes les 10 s par le healthcheck Docker) via `run_in_background_if_due()` : filet quand
    personne n'écrit et que le service est arrêté. Il ne dépend jamais du résultat et n'attend jamais la purge.
Chaque appelant a son propre minuteur : plusieurs appels simultanés sont sans danger, la suppression est idempotente.

Le minuteur n'avance qu'après un succès. Après un échec, un nouvel essai a lieu au prochain appel possible (RETRY_SECONDS),
et l'erreur est journalisée SANS aucun contenu : seulement le type d'erreur et le code PostgreSQL.
"""
import logging
import os
import threading
import time

import db

log = logging.getLogger("private_purge")

INTERVAL_SECONDS = max(int(os.environ.get("PRIVATE_PURGE_SECONDS", "300")), 30)
RETRY_SECONDS = 30

_last_ok = None  # instant (horloge monotone) du dernier succès
_retry_at = 0.0  # pas de nouvel essai avant cet instant après un échec
_running = threading.Lock()  # une seule purge à la fois par processus (appels simultanés, healthcheck compris)


def reset():
    """État initial (démarrage d'un processus ; utilisé aussi par les tests)."""
    global _last_ok, _retry_at
    _last_ok, _retry_at = None, 0.0


def run_if_due(force=False, now=None):
    """Purge si l'échéance est passée. Retourne le nombre de lignes supprimées, ou None (rien fait ou échec). Ne lève jamais."""
    global _last_ok, _retry_at
    now = time.monotonic() if now is None else now
    if not force:
        if _last_ok is not None and now - _last_ok < INTERVAL_SECONDS:
            return None
        if now < _retry_at:
            return None
    try:
        deleted = db.purge_private_context()
    except Exception as exc:  # noqa: BLE001 - un échec de nettoyage ne doit jamais bloquer l'application
        _retry_at = now + RETRY_SECONDS
        # Jamais str(exc) : une erreur de base peut citer des valeurs de la ligne (donc du contenu privé).
        log.error(
            "ECHEC du nettoyage du contexte privé (%s, code %s) : des échanges expirés peuvent rester en base, "
            "nouvel essai dans %s s",
            type(exc).__name__, getattr(exc, "pgcode", None) or "-", RETRY_SECONDS,
        )
        return None
    _last_ok, _retry_at = now, 0.0
    if deleted:
        log.info("Contexte privé : %s échange(s) expiré(s) supprimé(s)", deleted)
    return deleted


def run_in_background_if_due():
    """Pour `/health` : ne fait jamais attendre l'appelant. Si la purge est due et qu'aucune n'est en cours dans ce
    processus, la lance dans un fil court (au plus ~4 s : connexion et requête bornées à 2 s chacune) et rend la main
    aussitôt. Un seul fil à la fois (verrou non bloquant) : aucun cumul, quelle que soit la fréquence des appels.
    Retourne True si un fil a été lancé."""
    now = time.monotonic()
    if _last_ok is not None and now - _last_ok < INTERVAL_SECONDS:
        return False
    if now < _retry_at or not _running.acquire(blocking=False):
        return False

    def work():
        try:
            run_if_due()
        finally:
            _running.release()

    try:
        threading.Thread(target=work, name="private-purge", daemon=True).start()
    except Exception:  # noqa: BLE001 - impossible de lancer le fil : on n'en fait pas une erreur de santé
        _running.release()
        return False
    return True
