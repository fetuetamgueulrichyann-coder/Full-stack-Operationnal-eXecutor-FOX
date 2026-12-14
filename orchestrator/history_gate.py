"""Masquage de l'historique envoyé à un fournisseur (confidentialité, C3).

Rien n'est supprimé en base : seul le contexte envoyé change. Actif uniquement quand ENFORCEMENT_ACTIVE est vraie ;
en observation, l'historique part comme avant (et ses catégories sont inscrites dans la boîte d'étiquetage).

Un ancien échange n'est inclus que si TOUTES ses catégories sont couvertes pour ce fournisseur (niveau, consentement,
autorisations valides sans rien consommer ; un fichier joint exige l'autorisation de CHAQUE fichier). Étiquette
inconnue (échange d'avant la confidentialité, mode privé) : sensible partout, donc masquée tant qu'il manque une
autorisation. Les échanges masqués ne sont pas inscrits dans la boîte et leurs fichiers ne sont pas relus.
Une suite d'échanges masqués devient UNE seule note, sans contenu ni nom de fichier.
"""
import db
import egress
import privacy
import privacy_store

PLACEHOLDER_USER = "[Échanges plus anciens masqués : leur contenu n'est pas partagé avec ce fournisseur sans autorisation.]"
PLACEHOLDER_BOT = "[Contenu masqué.]"


def _granted(context, provider, chat_id):
    kwargs = dict(operation_id=context.operation_id, chat_id=chat_id)
    return (
        privacy_store.covered_categories(context.user_id, provider, **kwargs),
        privacy_store.covered_files(context.user_id, provider, **kwargs),
    )


def apply(rows, provider, chat_id=None):
    """rows : [(message, réponse, fichiers, étiquettes)] -> même forme, échanges masqués remplacés par une note.

    Inscrit les catégories des échanges conservés et le nombre d'échanges masqués. Sans effet si l'application
    des règles n'est pas active."""
    if not privacy.ENFORCEMENT_ACTIVE:
        for row in rows:
            privacy.mark_classes(row[3])
        return list(rows)
    context = egress.current()
    grants, granted_files = (set(), set())
    if context is not None and not privacy.block_all():
        grants, granted_files = _granted(context, provider, chat_id if chat_id is not None else context.chat_id)
    out, masked, in_run = [], 0, False
    for row in rows:
        user_message, bot_reply, attached, classes = row
        file_ids = [a["id"] for a in attached if isinstance(a, dict) and a.get("id")]
        unidentified = len(file_ids) != len(attached)  # fichier joint sans identifiant valide : impossible à autoriser
        ok = (
            not unidentified
            and context is not None
            and not privacy.block_all()
            and context.level in (privacy.STANDARD, privacy.PROTEGE)  # Strict (ou niveau inconnu) : rien ne part
            and privacy.history_included(
                context.level, classes, grants, context.consented, file_ids=file_ids, granted_files=granted_files
            )
        )
        if ok:
            privacy.mark_classes(classes)
            out.append(row)
            in_run = False
            continue
        masked += 1
        if not in_run:
            out.append((PLACEHOLDER_USER, PLACEHOLDER_BOT, [], ()))
            in_run = True
    privacy.note_history_masked(masked)
    return out


def spoken_segments(user_id, spoken, raw=None):
    """(segments, conversation) à couvrir pour lire `spoken` à voix haute chez un service de synthèse.

    `conversation` : celle de la ou des réponses retrouvées (None si plusieurs, ou introuvable) ; c'est elle qui permet
    à une autorisation de conversation de couvrir la lecture.

    Le texte lu est rapproché des réponses déjà enregistrées : les étiquettes (et les fichiers joints) de TOUTES les
    réponses qui le contiennent s'appliquent (le plus prudent). Texte introuvable (mode privé, texte extérieur) ou
    étiquette inconnue : toutes les catégories de texte, et un texte introuvable est aussi réputé tiré de fichiers
    (jamais autorisable : il faut alors l'autorisation de chaque fichier, impossible à désigner)."""
    import speech  # chargé à la demande : la voix n'est pas utile aux autres chemins

    needle = " ".join(str(spoken).split())
    raw_needle = " ".join(str(raw).split()) if raw else None
    matched, unknown, categories, file_ids, labeled_files = False, False, set(), set(), False
    chats = set()
    for reply, attached, classes, chat_id in db.recent_replies(user_id):
        # le morceau reçu est cherché tel quel (l'interface découpe la réponse brute), ou une fois nettoyé
        if not (raw_needle and raw_needle in " ".join(str(reply).split())) and \
                needle not in " ".join(speech.clean_for_speech(reply, limit=len(reply) + 1).split()):
            continue
        matched = True
        chats.add(chat_id)
        ids = [a["id"] for a in attached if isinstance(a, dict) and a.get("id")]
        file_ids.update(str(i) for i in ids)
        if len(ids) != len(attached):
            labeled_files = True  # fichier joint sans identifiant valide : impossible à autoriser
        if classes is None:
            unknown = True
        else:
            categories.update(classes)
    if not matched:
        unknown = True
    if unknown:
        categories.update((privacy.TEXTE_LIBRE, privacy.PERSONNEL, privacy.METIER))
    segments = [egress.Segment(privacy.VOIX)]
    segments += [egress.Segment(c) for c in (privacy.TEXTE_LIBRE, privacy.PERSONNEL, privacy.METIER) if c in categories]
    segments += [egress.Segment(privacy.FICHIER, file_id=i) for i in sorted(file_ids)]
    if not matched or labeled_files or (privacy.FICHIER in categories and not file_ids):
        segments.append(egress.Segment(privacy.FICHIER))
    return segments, (next(iter(chats)) if len(chats) == 1 else None)
