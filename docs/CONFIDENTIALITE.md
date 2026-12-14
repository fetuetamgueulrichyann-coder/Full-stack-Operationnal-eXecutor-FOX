# Confidentialité de FOX (Lot 1)

Objectif : que rien de ce qui touche à tes données ne parte chez un fournisseur externe (Gemini, Groq, synthèse
vocale…) sans une règle claire, ton accord quand il le faut, et une trace sans contenu. Ce document décrit l'état
**après la phase 1c**. Les niveaux se choisissent et s'enregistrent, et tous les envois passent par un point unique qui
les **suit** (journal sans contenu) ; mais les niveaux ne **bloquent pas encore** les envois : `ENFORCEMENT_ACTIVE` reste
`False` jusqu'à la fin de la phase 1d (boutons Telegram, rappels Telegram discrets). Seuls `PRIVACY_BLOCK_ALL=1` (interrupteur
d'urgence) et la mémoire courte du mode privé sont déjà effectifs. Voir « Récapitulatif de la phase 1c » en fin de document.

Les sections sont chronologiques (1a, 1b, 1c C1 à C5) : en cas de différence, la section la plus récente fait foi.

## Phase 1a : fondations, sans changement de comportement

Rien ne change pour toi : FOX répond, lit, parle exactement comme avant. La 1a pose les briques et les
verrouille par des tests ; elles ne sont branchées qu'aux phases suivantes (1c : application dans le chat, les
fichiers, la voix et le mail).

| Brique | Rôle | État en 1a |
|---|---|---|
| `orchestrator/privacy.py` | niveaux, catégories, décision « cette donnée peut-elle partir ? », étiquetage | bibliothèque pure, testée |
| `orchestrator/privacy_store.py` | réglages, autorisations, messages retenus (base) | testé, non appelé par le flux (sauf nettoyage périodique) |
| `orchestrator/providers.py` | table fixe des fournisseurs, rôles autorisés, réalité vérifiée (`GEMINI_TIER`, `GROQ_ZDR`) | testé |
| `orchestrator/egress.py` | passerelle : refus par défaut, autorisations relues à chaque appel, journal sans contenu | écrite, **non branchée** |
| migration `022_confidentialite.sql` | tables et colonnes de support | additive, vide au départ |
| migration `023_contexte_prive_etiquettes.sql` | colonne `private_context.data_classes` (nullable) | additive ; retour arrière : [`RETOUR_ARRIERE_023.md`](RETOUR_ARRIERE_023.md) |
| `Tool.category` | chaque outil déclare la catégorie de données qu'il manipule (obligatoire) | actif |
| `conversations.data_classes` / `engine` | catégories réellement utilisées et moteur de chaque nouvel échange | actif (écriture seule) |
| `tests/test_architecture.py` | aucun nouveau chemin d'envoi externe sans déclaration | actif |

### Niveaux

- **Protégé** (défaut) : toute catégorie exige une autorisation.
- **Standard** : texte libre et données personnelles partent sans autorisation **après consentement** ;
  métier, fichiers et voix exigent une autorisation.
- **Strict** : rien ne part. FOX ne répond plus aux messages, ne lit plus à voix haute et ne rédige plus de courrier ; les pages Agenda, Tâches, Devis et Comptabilité continuent (aucun fournisseur).
- Un niveau inconnu ou corrompu est traité comme Strict.
- `PRIVACY_BLOCK_ALL=1` (variable d'environnement) bloque tout envoi, quel que soit le niveau. Il ne peut que restreindre.

> Cette matrice formalise les niveaux validés ; elle est appliquée à l'activation de `ENFORCEMENT_ACTIVE`, après la phase 1d.

### Catégories

`texte_libre` (ce que tu écris ou dis), `personnel` (agenda, tâches, rappels, mémoire), `metier` (clients, devis,
chantiers, compta), `fichier` (contenu d'un fichier joint, toujours fichier par fichier), `voix` (envoi d'un
texte à une synthèse vocale). Un outil déclare aussi `systeme` quand il n'expose aucune donnée au modèle.

### Étiquetage des échanges

Les catégories d'un échange sont **calculées par le serveur** à partir de ce qui a réellement servi : outils
exécutés (leur catégorie est fixée dans le code), fichiers joints, mémoire injectée, échanges précédents repris
dans le contexte. Le modèle ne peut ni les ajouter ni les retirer. Un échange d'avant la 1a, ou dont l'origine est
incertaine, reçoit l'étiquette **inconnue** (`NULL`), traitée comme sensible dans toutes les catégories. Rien n'est
supprimé ni réétiqueté.

### Autorisations (règles déjà garanties par le store)

- l'expiration est calculée par le serveur ; une autorisation de conversation dure au plus **12 h** (contrainte en base aussi) ;
- une autorisation « message » est liée à **une opération** (un message et tous ses tours d'outils, jusqu'à 5) ;
  elle est marquée consommée à la première utilisation, tous les tours de la même opération la partagent, une
  autre opération ne peut pas l'utiliser ;
- une autorisation couvre un seul fournisseur et une seule catégorie ; une autorisation de texte ne couvre jamais
  les fichiers ni les données métier ; un fichier exige son autorisation propre ;
- la validité est relue en base à chaque appel : une révocation prend effet à l'appel suivant (un appel déjà parti ne se rappelle pas) ;
- supprimer une conversation, tout l'historique, ou purger l'ancien supprime ses autorisations (clé étrangère en cascade) ;
  `purge_expired()` nettoie en plus les messages retenus expirés, les autorisations expirées depuis plus d'un jour et celles dont le fichier a disparu.

### Synthèse vocale

Lire un texte à voix haute chez un fournisseur exige l'autorisation `voix` **et** celle de chaque catégorie du texte lu
(la politique expose `voice_categories`). Texte de catégorie inconnue : toutes les catégories. Sans autorisation : voix locale
du navigateur ou texte seul, jamais de bascule automatique vers un autre fournisseur. Branchée en 1c (C4), appliquée à l'activation (après la 1d).

### Fournisseurs et réalité vérifiée

- Gemini : uniquement pour le propriétaire. Conditions officielles (version du 18 déc. 2025) : 18 ans minimum, accès dans
  une région disponible (le Cameroun figure dans la liste), offre **payante obligatoire** pour des utilisateurs de l'EEE, de
  la Suisse ou du Royaume-Uni. Offre gratuite : contenus pouvant servir à améliorer les produits Google, relecture humaine
  possible, sans opposition. `GEMINI_TIER=paid` n'est à positionner que si c'est vrai.
- Groq : pas de conservation des échanges par défaut, journaux techniques jusqu'à 30 jours. `GROQ_ZDR=1` seulement
  après vérification dans ta console (Settings > Data Controls > « Inference APIs ZDR » activé). Sans `GROQ_ZDR=1` dans
  `.env`, FOX affiche la mention prudente « journaux jusqu'à 30 jours ». Ce que FOX affiche vient de cette déclaration :
  il ne peut pas la vérifier lui-même.

## Phase 1b : réglages, information et notifications discrètes

La 1b rend la confidentialité **visible et réglable**, sans rien appliquer. `ENFORCEMENT_ACTIVE` reste `False` (il passe à
`True` à la fin de la 1d) : tant qu'il est faux, tout l'écran le dit (bandeau permanent « Protections pas encore appliquées »), Strict
s'affiche « (pas encore actif) » et chaque résumé de niveau commence par « Quand ce niveau sera appliqué ».

| Élément | Comportement en 1b |
|---|---|
| Réglages > Confidentialité | niveau (Protégé par défaut), fournisseur préféré, détail des notifications, information lue |
| Page `/confidentialite` | les trois niveaux, les fournisseurs et leur conservation réelle, les types de données, le suivi (actif depuis la 1c) |
| `/prive` | inchangée, avec un lien vers la page Confidentialité |
| Inscription | encadré d'information ; rien d'obligatoire, aucune case |
| `GET/POST /privacy/settings`, `POST /privacy/consent`, `GET /privacy/info` | voir `API.md` ; les changements ne passent que par une session web (refusés depuis le bot Telegram) |
| Audit | événements `privacy_settings` et `privacy_consent` (journal sans contenu) |

Règles de la 1b :

- **Le consentement n'autorise rien.** Il enregistre une version et une date de lecture, ne bloque pas FOX et n'est pas une
  autorisation d'envoi. Le sens que lui donne Standard (envoi libre du texte et du personnel) n'existe qu'à partir de l'activation (après la 1d).
- **Le fournisseur préféré est seulement enregistré.** Un testeur ne peut choisir que Groq ; le propriétaire, Gemini ou Groq.
  FOX ne s'en sert pas avant l'activation (après la 1d).
- **Pas de liste des envois (état 1b).** Le suivi a commencé en 1c (C1) ; la liste « Derniers envois » existe depuis C5.
- **L'écran ne garantit rien de plus que le serveur.** Les textes de niveaux et de fournisseurs viennent de l'API ; la
  conservation affichée suit `GEMINI_TIER` et `GROQ_ZDR`, déclarés par l'administrateur. Quand `enforcement_active` passera à
  vrai, le bandeau disparaît de lui-même.
- **Les affichages de l'application ne déclenchent aucun envoi externe** : lire ou changer un réglage n'appelle aucun fournisseur.

### Notifications discrètes

Par défaut, pour tout le monde (propriétaire compris), une notification de rappel affiche seulement « Rappel FOX » et
« Touche pour ouvrir FOX. » ; toucher ouvre la bonne page (agenda ou tâches). **Le contenu n'est pas construit** en mode
discret : le titre, le lieu et les tâches ne sont pas lus pour la notification, donc rien n'est transmis au service de
notification du navigateur (Google, Apple, Mozilla). Le mode « complet » (choisi par l'utilisateur) rétablit les détails.

- Le réglage est relu à chaque envoi (`push_delivery.detail_for`) ; sans réglage enregistré, erreur de lecture ou valeur
  inconnue : **discret**. Chaque utilisateur a son propre réglage.
- Limite connue : les rappels envoyés par **Telegram** affichent encore le titre. Prévu en 1d.
- La notification de test (« Les notifications fonctionnent. ») ne contient aucune donnée de l'utilisateur.

### Polices locales

Manrope (500, 600, 700, 800) et JetBrains Mono (500, 700) viennent des paquets `@fontsource/*` en version exacte 5.3.0
(licence SIL OFL 1.1, textes dans `web/public/licences/`). FOX ne charge plus Google Fonts : `index.html` n'y fait plus
appel et la CSP de `deploy/Caddyfile` n'autorise plus `fonts.googleapis.com` ni `fonts.gstatic.com`. Ainsi, ouvrir FOX
n'envoie plus l'adresse IP de l'utilisateur à Google.

### Pas de nouvelle migration

La 1b ne change pas la base : la migration `022` de la 1a suffit (`python migrate.py --status` doit rester à 22).

## Phase 1c, étape C1 : point de sortie unique et mode observation

- `orchestrator/transport.py` est le seul module qui parle à Gemini et à Groq. Chaque appel y est précédé de
  `egress.gate(fournisseur)`. `agent.py` garde ses fonctions et signatures (`_call_with_retry`, `groq_post`, `chat`…).
- **Mode observation** (`privacy.ENFORCEMENT_ACTIVE = False`, inchangé) : `gate()` évalue chaque envoi avec les catégories
  réellement utilisées à cet instant (relues avant CHAQUE appel, y compris aux tours d'outils suivants), sans rien refuser
  ni consommer d'autorisation. Il journalise l'événement `egress` avec le résultat `observed_allowed`,
  `observed_would_need_grant` ou `observed_would_block`. Un envoi hors contexte de requête (ex. courrier, avant C4) passe
  et n'est pas journalisé. Une panne du journal n'interrompt pas l'opération.
- **Le journal ne contient que des métadonnées** : fournisseur, catégories, nombre et taille de segments, identifiant
  d'opération, résultat. Jamais de contenu de message, de fichier, de nom de fichier, de clé ni de donnée personnelle
  (tests : `tests/test_transport.py`).
- **`PRIVACY_BLOCK_ALL=1` est effectif dès C1, pour tous les points de sortie** : prioritaire sur toute autre règle, avec ou
  sans contexte de requête, observation ou non, même si une autorisation existe. Il est vérifié à l'envoi dans :
  - Gemini et Groq (`transport.py`, donc aussi le courrier IA) : `agent.SendBlocked`, avant même de consommer un quota Groq ;
  - la voix Gemini et ElevenLabs (`speech.py`) : `SpeechError("blocked")`, la route répond « voix indisponible » ;
  - Web Push (`webpush.py`) : `webpush.Blocked` ; l'abonnement n'est pas pénalisé et les rappels ne sont pas réclamés
    (`push_delivery.run_once`), ils partiront quand l'interrupteur sera levé ;
  - Google Calendar (`tools.calendar_service`) : erreur explicite, aucun échange avec Google ;
  - `check_models.py` : le script s'arrête sans appel.
  Les tests (`tests/test_kill_switch.py`) coupent tout accès réseau et vérifient qu'aucun appel ne passe.
- **Hors périmètre de l'interrupteur** : le canal Telegram (le bot parle à l'API Telegram et à l'orchestrateur interne :
  c'est le moyen de converser, pas un fournisseur de traitement), les certificats HTTPS de Caddy et `scripts/get_google_token.py`
  (outil ponctuel d'administration, sans donnée d'utilisateur).
- Quand l'application des niveaux sera activée (fin de la 1d), `gate()` appellera `authorize()` : sans contexte, refus.

## Phase 1c, étape C2 : autorisations, message retenu, reprise sûre

Routes dans `docs/API.md`. Elles restent sans effet sur les envois tant que `ENFORCEMENT_ACTIVE` est faux (fin de la 1d).
- Une autorisation ne se crée que depuis le site (jamais le bot, jamais le modèle). Elle est de portée `message` (liée à
  une opération, consommée à la première utilisation, valable pour les tours d'outils suivants) ou `conversation`.
- Un refus ne déclenche **jamais** de bascule vers un autre fournisseur (`agent.SendBlocked`) : une autorisation porte sur
  un fournisseur précis.
- **Ce que le mode privé garde réellement.** Mode privé = un indicateur par utilisateur (`private_mode`). Les échanges ne vont
  pas dans l'historique mais dans `private_context` (table courte, fenêtre de quelques minutes, effacée à la sortie du mode
  et purgée), et les fichiers joints sont supprimés après la réponse. Ce n'est donc pas « rien en base » : c'est « rien dans
  l'historique durable ».
- **Message retenu : ce que le serveur garde.**
  - Protégé / Standard : le texte (et les identifiants de fichiers) pendant 10 minutes au plus, pour permettre la reprise.
  - **Mode privé : aucun contenu.** Le serveur ne garde que de quoi valider l'autorisation (fournisseur, catégories
    manquantes) ; le navigateur renvoie le texte dans la requête de reprise (`400 message_required` sinon). Activer le mode
    privé efface le texte déjà retenu.
  - **Strict : rien.** L'envoi est refusé (403), rien n'est retenu ; passer en Strict supprime tout message retenu ; une
    reprise sous Strict est refusée et supprime la ligne.
- **Expiration : suppression physique.** Les messages retenus expirés sont supprimés à chaque retenue, lecture, reprise, et
  par le service d'arrière-plan (`push_worker`, toutes les 30 s, même sans activité sur FOX). Un message expiré n'est jamais
  lisible entre-temps.
- **Reprise sans perte silencieuse ni doublon.** La reprise « prend » le message par un verrou de ligne (`claim_held`) : il
  reste en base, état `processing`, avec un bail de 5 minutes. Deux reprises simultanées : une seule passe, l'autre reçoit
  `409 resume_in_progress`. Chaque outil non rejouable est noté en base AVANT son lancement (et à sa fin) ; si la note ne peut
  pas être écrite, l'outil ne tourne pas. Après un arrêt du serveur (bail expiré) :
  - aucun effet noté : la reprise repart de zéro, une seule fois ;
  - un effet noté : l'opération devient `uncertain`, jamais relancée ; la réponse (409) rend le texte (`message_text`) et
    demande de vérifier le résultat ; `operation_uncertain` si l'outil n'avait pas fini, `grant_required_not_resumable` sinon.
  Une panne sans effet remet le message en attente (réessayable) ; une nouvelle autorisation manquante le retient de nouveau
  (même identifiant). Quota non recompté. Pas de migration (état dans le JSON de `held_messages`).
- Les routes `/privacy/grants` (y compris la lecture) et `/privacy/held/*` sont réservées au site : le jeton de service du bot
  reçoit 403. Ils seront rouverts explicitement en 1d si les boutons Telegram l'exigent.
- **Bail renouvelé, un seul propriétaire.** Un fil d'arrière-plan renouvelle le bail (toutes les minutes ; durée 5 minutes)
  tant que le traitement vit : un traitement long n'est donc jamais pris pour interrompu. Le renouvellement prolonge aussi la
  durée de vie de la ligne (10 minutes après la dernière activité, jamais davantage). Avant chaque envoi à un fournisseur,
  avant chaque outil à effet de bord et avant d'enregistrer la réponse, le traitement vérifie qu'il est toujours propriétaire
  (une instruction SQL atomique qui contrôle jeton et état et renouvelle en même temps). S'il a perdu le bail (expiré puis
  repris par une autre reprise, ou devenu `uncertain`), il s'arrête (`409 resume_lost`) : aucun envoi, aucun outil, aucune
  réponse enregistrée. `LeaseLost` n'est volontairement pas une `Exception`, pour qu'aucun `except Exception` ne l'avale.
  Un arrêt brutal arrête aussi le fil de renouvellement : le bail expire et la reprise sûre ci-dessus s'applique.
- **Garanties PostgreSQL.** La prise repose sur `SELECT ... FOR UPDATE` (verrou de ligne, niveau READ COMMITTED : la seconde
  transaction attend puis relit l'état validé), sur `UPDATE ... WHERE jeton = ... AND état = ...` et sur
  `INSERT ... ON CONFLICT`, pas sur du code Python. Tous les tests tournent sur un vrai PostgreSQL (jamais SQLite), avec de
  vraies connexions distinctes ; un test ouvre un verrou sur une connexion et prouve qu'une prise concurrente attend.
- **Confidentialité du texte rendu.** `message_text` n'existe que dans la réponse HTTP au propriétaire : il n'est écrit ni dans
  `audit_log` ni dans aucun journal applicatif (tests, et contrôle automatique des appels de journalisation des fonctions de
  reprise). Le journal ne garde que fournisseur, catégories, noms d'outils, issue.

## Phase 1c, étape C3 : masquage de l'historique envoyé

Module `orchestrator/history_gate.py`. Les anciens échanges relus pour le contexte (Gemini, Groq, `useful_history`) passent
par `history_gate.apply()` avant d'être envoyés. **Rien n'est supprimé en base** : seul le contexte envoyé change.

- **Observation (`ENFORCEMENT_ACTIVE = False`, cas actuel)** : aucun masquage, l'historique part comme avant ; ses
  catégories sont inscrites dans la boîte d'étiquetage (un échange sans étiquette est inscrit « inconnu »).
- **Application active** : un échange n'est conservé que si TOUTES ses catégories sont couvertes pour le fournisseur
  concerné (niveau, consentement, autorisations valides, **sans rien consommer**). Sinon il est masqué et n'est ni
  inscrit dans la boîte, ni relu (ses fichiers non plus).
  - Strict (ou niveau inconnu), pas de contexte de requête, ou `PRIVACY_BLOCK_ALL=1` : tout est masqué.
  - Un fichier joint exige l'autorisation de **chaque** fichier ; étiqueté « fichier » sans fichier identifiable : jamais.
  - Échange d'avant la confidentialité (étiquette absente) : sensible dans toutes les catégories, donc masqué tant qu'il
    manque une autorisation (texte libre, personnel, métier, et chaque fichier joint s'il y en a). Il ne se démasque
    donc que si l'utilisateur autorise tout, ce qu'une conversation ancienne rend peu probable.
  - Mode privé : depuis C5 (migration 023), chaque échange du contexte temporaire porte ses étiquettes (`data_classes`) et
    passe par le même masquage ; les lignes d'avant la migration (étiquette absente) restent masquées.
- Une suite d'échanges masqués devient **une seule note**, sans contenu ni nom de fichier. `POST /message` renvoie
  `history_masked` (nombre d'échanges masqués) pour que l'interface puisse le dire honnêtement.
- Les autorisations d'un autre fournisseur ne comptent pas ; une autorisation « message » est liée à l'opération.

## Phase 1c, étape C4 : voix et courrier derrière la passerelle

- **Voix** : `speech.py` n'envoie plus rien lui-même. Chaque texte part par `transport.tts_request()`, qui appelle
  `egress.gate()` dans la même fonction (fournisseurs `gemini_tts` et `elevenlabs`). Un refus de la passerelle devient
  `SpeechError("blocked")` portant le refus : **jamais de repli vers l'autre service de voix** après un refus.
- **Catégories d'un texte lu** : la route `POST /voice/speak` rapproche le texte des réponses déjà enregistrées
  (`history_gate.spoken_segments`). Il faut `voix` + les catégories de TOUTES les réponses qui le contiennent (la plus
  sensible l'emporte) + l'autorisation de chaque fichier joint à ces échanges. Texte introuvable (par exemple mode privé,
  dont les réponses ne sont pas enregistrées) ou étiquette inconnue : toutes les catégories de texte, et un texte
  introuvable est réputé tiré de fichiers, donc **jamais autorisable**. Limite connue : en mode privé la lecture à voix haute reste donc bloquée sous application ; une lecture par identifiant d'échange est prévue à la refonte de l'interface.
- **Courrier** (`/mail/draft`, `/mail/improve`, `/mail/summary`) : le texte collé est du `texte_libre`. Le fournisseur
  est celui d'`agent.complete` (Gemini pour le propriétaire, Groq pour les testeurs).
- **Avant tout quota** : un contrôle préalable (`egress.preflight`, qui ne consomme et ne journalise rien) répond d'abord.
  - Niveau qui interdit : `403 privacy_blocked`. Fournisseur interdit pour ce compte : `403 provider_unavailable`.
  - Autorisation manquante : `409 grant_required` avec `operation_id`, `retry_with_operation_id: true`,
    `resumable: false`, `content_kept: false`. L'opération est retenue **sans aucun contenu** (10 minutes) pour que
    l'autorisation « message » puisse être donnée ; le site renvoie ensuite la même demande avec `operation_id`.
    Ce n'est pas une reprise automatique (`POST /privacy/held/<op>/resume` répond `400 not_resumable_kind`).
  - Autorisation de conversation : couvre la voix (la conversation est celle de la réponse lue), pas le courrier.
- **Une autorisation « message » vaut pour UNE demande et CE texte** :
  - l'opération retenue garde une empreinte du texte (HMAC-SHA256 avec un secret du serveur, jamais le texte) ; renvoyer
    le même identifiant avec un autre texte répond `409 operation_text_changed` et rien n'est envoyé ;
  - l'opération est prise de façon atomique pour un seul envoi à la fois (`resume_in_progress` sinon ; bail de 2 minutes si
    l'envoi a été interrompu) ; si l'envoi échoue, elle redevient disponible pour le même texte ;
  - une demande réussie solde l'opération (suppression) et révoque ses autorisations « message » ; un identifiant
    inconnu, expiré ou soldé repart pour une nouvelle demande, avec une nouvelle autorisation ;
  - sans succès, l'autorisation expire seule au bout de 10 minutes (comme l'opération retenue).
- **Morceaux de texte lus** : l'interface découpe la réponse brute en deux morceaux (`splitSpeech`). La route cherche le
  morceau brut tel quel dans les réponses enregistrées, ou une fois nettoyé ; l'ensemble est comparé sans les différences
  d'espaces. Texte modifié ou introuvable : bloqué (refus par défaut).
- `GET /privacy/grants` indique le `kind` de chaque opération retenue (`message`, `mail`, `voice`).
- `PRIVACY_BLOCK_ALL=1` et le mode observation répondent comme avant (`503 model_unavailable`, `502 voice_unavailable`).

## Phase 1c, étape C5 : interface de confidentialité

- **Carte d'autorisation** (`GrantCard`) : quand `/message` répond `409 grant_required` (ou la voix), le site montre qui reçoit
  quoi et dit que rien n'est parti. Trois choix : *Autoriser ce message*, *Autoriser pour cette conversation* (absent en mode
  privé, et pour les fichiers), *Annuler* (le message retenu est supprimé et revient dans le champ). L'autorisation est un
  geste explicite de la personne, jamais du modèle. Un message retenu est repris par `POST /privacy/held/<op>/resume` ; en
  mode privé, le texte est renvoyé depuis le navigateur (le serveur n'a rien gardé).
- **Fichiers** : l'autorisation se donne fichier par fichier, avec les fichiers joints du message. Sans fichier joint
  (par exemple une lecture à voix haute tirée d'un fichier), la carte explique qu'il faut renvoyer le message avec ses fichiers.
- **Voix** : la carte propose « Autoriser la lecture dans cette conversation » (la conversation est celle de la réponse lue,
  renvoyée dans `chat_id`), puis invite à réappuyer sur « Écouter ». Les nouveaux codes de refus ont un message honnête.
- **Page Confidentialité** : *Autorisations actives* (retirer une autorisation, « Tout retirer » avec confirmation,
  opérations en attente annulables) et *Derniers envois* (`GET /privacy/sends` : fournisseur, catégories, résultat,
  jamais le contenu). Le suivi des envois est actif dès maintenant, en mode observation.
- **Historique masqué** : la réponse affiche « N anciens échanges n'ont pas été partagés avec le fournisseur » (`history_masked`).
- **Strict, dit honnêtement** : plus aucun envoi ; FOX ne répond plus aux messages, ne lit plus à voix haute et ne rédige
  plus de courrier ; les pages Agenda, Tâches, Devis et Comptabilité continuent (elles n'utilisent aucun fournisseur).
  L'ancienne phrase « FOX ne répondra qu'avec ses règles locales » était fausse : il n'existe pas de règles locales de réponse.
- **Mode privé et mémoire courte** (migration 023) : chaque échange privé reçoit ses étiquettes à l'écriture (colonne
  nullable `private_context.data_classes`, supprimée avec la ligne au bout de quelques minutes). Sous application active,
  l'historique privé est masqué par le même `history_gate` que le reste : gardé si Standard consenti pour le texte libre
  et le personnel, ou si l'autorisation du message courant couvre ses catégories ; sinon masqué. Les lignes d'avant la
  migration (sans étiquettes) restent masquées.
- **Textes mis à jour** : l'application des niveaux est annoncée pour la phase **1d** (activation après les boutons Telegram).

## Test d'architecture et liste blanche temporaire

`tests/test_architecture.py` lit le code source et échoue si un fichier importe une bibliothèque réseau, ouvre une
connexion, lance un processus ou fait un import dynamique sans être déclaré dans `tests/architecture_allowlist.py`.

- Chaque entrée dit **pourquoi** ; elle est **temporaire** (avec sa phase de retrait) ou **permanente** (canal distinct justifié).
- Plus aucune entrée temporaire : la dernière (`speech.py`, urllib.request) a été retirée en **1c, étape C4**. `agent.py`,
  `app.py` et `speech.py` n'ont plus aucun accès réseau : seul `transport.py` (permanent : httpx, google.genai, urllib.request)
  parle aux fournisseurs, et `CURRENT_PHASE` vaut « 1c ».
- Quand `CURRENT_PHASE` atteint la phase de retrait, le test échoue tant que l'entrée n'est pas retirée.
- Une entrée devenue inutile fait échouer le test ; la liste a des plafonds (fichiers et modules).
- **`transport.py` est gelé** : le test compare exactement ses appels externes (fonction englobante, appelé, nombre
  d'arguments, mots-clés), vérifie que `egress.gate()` précède chaque envoi dans la même fonction, que `agent.py` n'a plus
  aucun appel ni import externe, et gèle toujours les chemins qui mènent aux fournisseurs (chat, complete, mail). Un appel
  ajouté, déplacé ou modifié, un alias (`post = httpx.post`) ou un nouvel appelant est refusé.
- Tout outil (`Tool(...)`) du code doit déclarer sa catégorie, y compris ceux enregistrés plus tard (Google Calendar).

## Retour arrière de la migration 022

Voir [`RETOUR_ARRIERE_022.md`](RETOUR_ARRIERE_022.md).

## Mémoire courte du mode privé : durée et nettoyage

- Un échange du mode privé (message, réponse, étiquettes `data_classes`) est lisible **30 minutes** (`PRIVATE_CONTEXT_MINUTES`).
- La ligne entière est supprimée de la base par `db.purge_private_context()` (même seuil que la lecture, donc jamais de
  suppression avant la fin des 30 minutes), dans une transaction indépendante de la purge des conversations.
- Appelée par `private_purge.run_if_due()` (aucune boucle de fond ; le seul fil est le lancement ponctuel depuis `/health`) : au démarrage du conteneur
  (`bootstrap.py`), à chaque tour du service `push_worker` (toutes les 5 minutes, `PRIVATE_PURGE_SECONDS`), et en filet
  de sécurité à l'arrivée d'un message (`app.maybe_purge`) et par `GET /health` (appelé toutes les 10 s par Docker : purge
  lancée en arrière-plan, un seul fil à la fois, jamais attendue ; la santé n'en dépend pas). Connexion de purge bornée
  à 2 s (connexion, verrou, requête).
- Le minuteur n'avance qu'après un succès ; après un échec, nouvel essai sous 30 secondes. L'erreur est journalisée sans
  contenu (type d'erreur et code PostgreSQL seulement).
- Sortie du mode privé, nouvelle conversation, reprise ou « tout supprimer » : suppression immédiate.
- `PRIVATE_CONTEXT_MINUTES` et `PRIVATE_PURGE_SECONDS` sont transmis à l'orchestrateur **et** à `push_worker` dans `docker-compose.yml` (un test le vérifie) : sinon une durée personnalisée serait purgée trop tôt par le service.
- Limite : si `push_worker` est arrêté ET que l'orchestrateur ne tourne plus, rien ne purge (rien ne s'écrit non plus) ; le démarrage suivant purge.
- Connexion de purge : `connect_timeout`, `tcp_user_timeout` (libpq 12 ou plus), `statement_timeout` et `lock_timeout` à 2 s. Vérifié avec la roue exacte de l'image
  (`psycopg2-binary==2.9.9`, cp312 manylinux, qui embarque sa propre libpq 16.0, donc indépendante du système de l'image) :
  connexion réelle acceptée, timeouts appliqués (`SHOW` = 2 s), serveur muet abandonné en 2,0 s. Le conteneur Docker réel n'a pas pu
  être lancé (accès à Docker Hub refusé dans cet environnement) : à confirmer une fois sur ta machine (voir le rapport C6).


## Retour arrière de la migration 023

Voir [`RETOUR_ARRIERE_023.md`](RETOUR_ARRIERE_023.md).

## Récapitulatif de la phase 1c

| Étape | Contenu | Actif en production ? |
|---|---|---|
| C1 | `transport.py` : point de sortie unique ; `egress.gate()` ; journal sans contenu ; `PRIVACY_BLOCK_ALL` | suivi : oui ; blocage par niveau : non |
| C2 | Autorisations (`data_grants`), messages retenus (`held_messages`), reprise sûre, routes `/privacy/*` | routes : oui ; effet sur les envois : non |
| C3 | Masquage de l'historique envoyé (`history_gate`) | non (sous `ENFORCEMENT_ACTIVE`) |
| C4 | Voix et courrier derrière la passerelle ; opération liée au texte | non (sous `ENFORCEMENT_ACTIVE`) ; `PRIVACY_BLOCK_ALL` : oui |
| C5 | Interface : carte d'autorisation, autorisations actives, derniers envois ; migration 023 ; nettoyage du contexte privé | interface : oui ; mémoire courte privée étiquetée : oui |
| C6 | Documentation, validation finale, `docker-compose.yml` (`push_worker` reçoit les durées du contexte privé) | oui |

À savoir pour l'exploitation :

- **Migrations** : 022 (confidentialité) et 023 (étiquettes du contexte privé), additives. `migrate.py` les applique au
  démarrage ; sauvegarde conseillée avant (voir les deux documents de retour arrière).
- **Telegram** reste actif, même avec `PRIVACY_BLOCK_ALL=1` (décision explicite) ; ses routes ne peuvent pas gérer les autorisations.
- **Après la 1d** : activation de `ENFORCEMENT_ACTIVE`, boutons Telegram, rappels Telegram discrets, aperçus de liens désactivés.
- **Non vérifié en 1c** (aucun accès à Docker, aux vrais fournisseurs ni à un navigateur) : le comportement dans les vrais
  conteneurs, avec Gemini/Groq/voix réels, et l'aspect visuel ; l'audit visuel est prévu à la refonte de l'interface.
