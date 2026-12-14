# Dan'L — Prompt 2, étape A : conception du modèle de données (suite de la migration 0002)

Statut : **proposition à valider**. Aucun fichier de code n'a été modifié. Les migrations 0003 et suivantes ne seront écrites qu'après validation (étape B).

## 1. Constats sur l'existant (vérifiés dans le dépôt)

1. La migration 0002 couvre : users, user_profiles, roles, permissions, role_permissions, user_roles, kyc_verifications, listings, vehicle_details, apartment_details, amenities, listing_amenities, listing_media, listing_moderation_events, audit_logs, vue `public_listings`. Elle ne sera pas modifiée.
2. **Le déclencheur de modération exige `r.code = 'admin'` en dur** (migration 0002, ligne 95). Les nouveaux rôles « modérateur » et « super administrateur » ne pourraient donc pas modérer. À corriger par une nouvelle migration (décision D1).
3. **`uq_kyc_one_approved_per_purpose` (user_id, purpose) n'autorise qu'un seul justificatif approuvé par finalité.** Un chauffeur a besoin de plusieurs justificatifs valides en même temps (permis, assurance, visite technique…). À élargir à (user_id, purpose, document_type) (décision D2).
4. `ck_users_contact_required` (email ou téléphone obligatoire) empêche l'anonymisation d'un compte supprimé. Il faut une colonne `anonymized_at` et assouplir la contrainte (décision D12).
5. `listings` n'a qu'un seul prix et une seule période. Les tarifs jour/semaine/durée et nuit/semaine/mois, la caution et les règles de séjour exigent des tables complémentaires (section 4.2).
6. Les statuts d'annonce supplémentaires du prompt 5 (modifications demandées, expirée, archivée) **ne sont pas** traités ici.
7. Hors périmètre de cette étape, reportés au prompt 3 : codes OTP, sessions/jetons, tentatives de connexion, réinitialisation de mot de passe.

## 2. Principes (identiques à 0002)

- Clés `uuid` ; `bigint` identité pour les journaux. Montants `bigint` FCFA, jamais de flottant ; taux en **points de base** (entier, 1 % = 100).
- Dates `timestamptz` (UTC). Énumérations `varchar` + `CHECK`. Clés étrangères vers `users` en `RESTRICT`.
- Aucun fichier en base : table `private_files` (références `storage_key`, espace privé).
- Journaux et écritures financières **en ajout seul** (UPDATE/DELETE refusés par déclencheur), comme `audit_logs`.
- Machines à états : même patron que les annonces (table d'évènements + contrainte `valid_transition` + déclencheur qui met à jour le statut). Le statut ne change que par l'insertion d'un évènement.

## 3. Diagramme ERD (relations)

```mermaid
erDiagram
  users ||--o| driver_profiles : "est"
  users ||--o{ transport_vehicles : "possède (chauffeur)"
  vehicle_categories ||--o{ transport_vehicles : "catégorie"
  driver_profiles ||--o{ driver_availability_windows : "déclare"
  zones ||--o{ fare_grids : "départ / arrivée"
  vehicle_categories ||--o{ fare_grids : "tarifée"
  users ||--o{ rides : "voyageur"
  rides ||--o{ ride_events : "historique"
  rides ||--o{ ride_assignments : "offres"
  driver_profiles ||--o{ ride_assignments : "reçoit"
  rides ||--o{ ride_share_links : "partage"

  listings ||--o| listing_rental_terms : "conditions"
  listings ||--o{ listing_rates : "tarifs"
  cancellation_policies ||--o{ cancellation_policy_tiers : "paliers"
  cancellation_policies ||--o{ listing_rental_terms : "applique"
  listings ||--o{ bookings : "réservée"
  users ||--o{ bookings : "voyageur / propriétaire"
  bookings ||--o{ booking_events : "historique"
  bookings ||--o| listing_occupancies : "occupe"
  listings ||--o{ listing_occupancies : "calendrier"
  bookings ||--o| rental_contracts : "contrat"
  bookings ||--o{ handover_inspections : "départ / retour"
  handover_inspections ||--o{ inspection_photos : "photos"
  bookings ||--o| deposits : "caution"
  bookings ||--o{ disputes : "litige"
  disputes ||--o{ dispute_events : "échanges"
  disputes ||--o{ dispute_attachments : "pièces"
  bookings ||--o{ reviews : "avis"
  rides ||--o{ reviews : "avis"

  payment_intents ||--o{ payment_transactions : "tentatives"
  payment_transactions ||--o{ refunds : "remboursée"
  payment_transactions ||--o{ receipts : "reçu"
  payment_transactions ||--o| commission_entries : "partage"
  commission_rules ||--o{ commission_entries : "règle appliquée"
  users ||--o| wallets : "portefeuille"
  wallets ||--o{ wallet_entries : "registre"
  commission_entries ||--o{ wallet_entries : "origine"
  wallets ||--o{ payouts : "reversé"
  payouts ||--o{ payout_items : "écritures soldées"
  wallet_entries ||--o| payout_items : "soldée par"
  users ||--o{ payout_accounts : "destination"

  users ||--o{ notifications : "reçoit"
  notifications ||--o{ notification_deliveries : "canaux"
  users ||--o{ notification_preferences : "préférences"
  users ||--o{ push_subscriptions : "appareils"
  bookings ||--o| conversations : "messagerie"
  rides ||--o| conversations : "messagerie"
  conversations ||--o{ conversation_participants : "membres"
  conversations ||--o{ messages : "messages"
  messages ||--o{ contact_leak_events : "détections"
  users ||--o{ reports : "signale"
  users ||--o{ support_tickets : "ouvre"
  support_categories ||--o{ support_tickets : "catégorie"
  support_tickets ||--o{ support_ticket_events : "historique"
  support_tickets ||--o{ ticket_attachments : "pièces"
  private_files ||--o{ dispute_attachments : "fichier"
  private_files ||--o{ ticket_attachments : "fichier"
  private_files ||--o{ inspection_photos : "fichier"
```

## 4. Spécification par domaine

Notation : **PK**, **FK→**, **UQ** unicité, **CK** contrainte CHECK, **EX** contrainte d'exclusion, **IX** index, **Cons.** règle de suppression/conservation.

### 4.1 Rôles et permissions (ajouts aux tables existantes)

Nouveaux rôles : `moderator`, `finance_manager`, `support_agent`, `super_admin`. `admin` est conservé tant que D1 n'est pas tranchée.

| Rôle | Permissions |
|---|---|
| traveler | booking.create, ride.request, dispute.open, review.create |
| driver | ride.respond, wallet.read_own, availability.manage |
| owner | listing.create, booking.respond, wallet.read_own |
| moderator | listing.moderate, kyc.review |
| support_agent | support.handle, dispute.decide, ride.assign, report.handle, contact_leak.read |
| finance_manager | payment.read, payment.refund, wallet.adjust, payout.validate, commission.read |
| super_admin | toutes, plus user.manage, role.grant, commission.manage, settings.manage, audit.read, export.run |

Les permissions respectent le format existant `^[a-z_]+\.[a-z_]+$`.

### 4.2 Annonces : compléments pour la réservation

**`listing_rental_terms`** (1:1 avec `listings`)
- PK/FK→ `listing_id` (CASCADE). `cancellation_policy_id` FK→ (RESTRICT). `instant_booking` bool. `with_driver` CK ∈ {not_offered, optional, required} (décision D6). `deposit_mode` CK ∈ {collected_refunded, hand_to_hand, none}. `deposit_amount_xaf` ≥ 0, obligatoire si le mode n'est pas `none`. `min_units`, `max_units` ≥ 1. `check_in_time`, `check_out_time` (heure locale Cameroun, type `time`). `house_rules` text.
- Cons. : suit l'annonce.

**`listing_rates`** : (`listing_id`, `unit`) UQ ; `unit` CK ∈ {day, night, week, month}, `price_xaf` > 0. « Durée personnalisée » = quantité d'unités jour.

**`cancellation_policies`** (code UQ, labels fr/en) et **`cancellation_policy_tiers`** (`policy_id`, `hours_before_start_min` ≥ 0, `refund_bp` 0..10000 ; UQ (policy, hours_before_start_min)). Les politiques utilisées ne sont jamais supprimées ; une réservation en conserve un **instantané** (4.3).

### 4.3 Réservations (véhicules et appartements)

**`bookings`**
- PK `id`. FK→ `listings(id, listing_type)`, `traveler_id`, `owner_id` FK→ users (RESTRICT). `owner_id` doit égaler le propriétaire de l'annonce (déclencheur à l'insertion). Le voyageur ≠ propriétaire (CK).
- `period` **`tstzrange`** `[début, fin)` (bornes fermée/ouverte : départ et arrivée le même jour sont possibles) ; CK `NOT isempty(period)`, bornes finies.
- `status` CK ∈ {requested, accepted_awaiting_payment, confirmed, in_progress, completed, cancelled, expired, disputed}.
- Instantané de prix : `unit` , `units_count`, `unit_price_xaf`, `subtotal_xaf`, `total_xaf` ; CK `total_xaf = subtotal_xaf` (réservé aux remises v2) ; `with_driver` bool ; `deposit_mode`, `deposit_amount_xaf` ; `cancellation_policy_snapshot` jsonb (paliers figés).
- `request_expires_at`, `hold_expires_at` (délais paramétrables), `confirmed_at`, `completed_at`, `cancelled_by_id`, `cancel_reason`, `cancellation_refund_xaf`.
- IX : (traveler_id, status), (owner_id, status), (listing_id, status), partiel sur les statuts à échéance (`request_expires_at`, `hold_expires_at`) pour la tâche d'expiration.
- Cons. : jamais supprimée (RESTRICT depuis users et listings).

**`booking_events`** (ajout seul) : booking_id, action, from_status, to_status, actor_user_id (NULL autorisé pour `system`), reason, at. CK `valid_transition` (accepter ← requested ; confirmer ← accepted_awaiting_payment ; démarrer ← confirmed ; terminer ← in_progress ; annuler ← requested/accepted/confirmed ; expirer ← requested/accepted ; litige ← confirmed/in_progress/completed). Motif obligatoire pour annulation. Confirmer exige un paiement réussi côté serveur (déclencheur : existe une `payment_transactions` `succeeded` pour la réservation, hors espèces).

**`listing_occupancies`** : **le cœur de la prévention des doubles réservations.**
- `listing_id` FK→, `period` tstzrange, `kind` CK ∈ {booking, owner_block, hold}, `booking_id` FK→ bookings (UQ, NULL si `owner_block`), `reason`, `created_by_id`.
- CK `(kind = 'owner_block') = (booking_id IS NULL)`.
- **EX** `EXCLUDE USING gist (listing_id WITH =, period WITH &&)` : une seule occupation par annonce et par instant, qu'il s'agisse d'une réservation, d'une provisoire (accepted_awaiting_payment) ou d'un blocage du propriétaire.
- Déclencheur sur `booking_events` : passage à `accepted_awaiting_payment` → INSERT d'une occupation `hold` ; `confirmed` → `booking` ; annulation/expiration → suppression ; `completed` et `disputed` → conservation. Si deux requêtes concurrentes visent la même période, PostgreSQL en refuse une (`exclusion_violation`) : atomique, sans verrou applicatif.
- Un blocage du propriétaire qui chevauche une réservation confirmée est refusé par la même contrainte.
- IX : celui de la contrainte (gist). Cons. : les lignes `booking` suivent la réservation ; les `owner_block` passés sont purgeables.

**`rental_contracts`** : booking_id UQ, `version`, `storage_key`, `content_sha256`, `generated_at`, `accepted_by_traveler_at`, `accepted_by_owner_at`. Cons. : conservé comme la réservation.

**`handover_inspections`** : booking_id, `phase` CK ∈ {departure, return}, UQ (booking_id, phase), `checklist` jsonb, `notes`, `recorded_by_id`, `recorded_at`, `acknowledged_by_other_at`. **`inspection_photos`** : inspection_id, file_id FK→ private_files, position.

**`deposits`** : booking_id UQ, `mode`, `amount_xaf`, `status` CK ∈ {pending, held, released, partially_retained, retained, not_applicable}, `payment_transaction_id` FK→ (NULL si main propre ou aucune), `retained_xaf`, `released_xaf`, `frozen_by_dispute_id`. CK `retained_xaf + released_xaf <= amount_xaf` ; CK `mode = 'none'` ⇒ `amount_xaf = 0`.

**`reviews`** : author_id, subject_user_id, `booking_id` ou `ride_id` (CK : exactement un des deux), `rating` 1..5, `comment`. UQ (author_id, booking_id) et (author_id, ride_id). Déclencheur : la réservation/course doit être `completed` et l'auteur en être une partie (« avis uniquement après prestation terminée »). Cons. : conservé ; modération des avis hors périmètre v1.

### 4.4 Litiges

**`disputes`** : booking_id FK→ (RESTRICT), `opened_by_id`, `category` CK ∈ {property_condition, damage, no_show, deposit_disagreement, other}, `description`, `status` CK ∈ {open, under_review, resolved, closed_no_action}, `assigned_agent_id`, `decision` CK ∈ {full_refund, partial_refund, deposit_retention, refund_and_retention, no_action}, `decision_reason`, `refund_xaf`, `deposit_retained_xaf`, `decided_by_id`, `decided_at`.
- CK : statut `resolved`/`closed_no_action` ⇒ décision, motif non vide, décideur et date renseignés. Le décideur doit détenir `dispute.decide` et ne pas être partie à la réservation (déclencheur).
- UQ partiel : **un seul litige ouvert par réservation** (`status IN ('open','under_review')`).
- Ouvrir un litige insère un évènement `booking_events` → `disputed` (gel des fonds et de la caution : écritures `dispute_hold` au portefeuille, 4.6).
- **`dispute_events`** (ajout seul) : type ∈ {opened, message, attachment_added, status_changed, decision}, `actor_user_id`, `body`, `visibility` ∈ {parties, internal}. **`dispute_attachments`** : dispute_id, event_id, file_id.
- Chaque décision écrit une ligne dans `audit_logs` (`dispute.decide`).
- Cons. : jamais supprimés.

### 4.5 Transport v1

**`vehicle_categories`** : `code` (moto, economy, sedan, suv, van, minibus), labels fr/en, `is_active` (moto-taxi activable selon D9). **`zones`** : `id`, `city`, `name`, `boundary geography(Polygon)` NULL, `is_active`.

**`driver_profiles`** : `user_id` PK/FK→ users (RESTRICT), `status` CK ∈ {pending, active, suspended}, `home_city`, `accepts_cash` bool, `created_at`. La **vérification** d'un chauffeur est dérivée : vue `eligible_drivers` = profil `active` + compte actif + justificatifs requis `approved` non expirés + (plafond de dette non dépassé, 4.6). Pas de booléen « vérifié » stocké qui pourrait dériver de la réalité.

**`transport_vehicles`** : `driver_user_id` FK→, `category_code` FK→, brand, model, `model_year`, `registration_plate` (UQ, même format que `vehicle_details`), `seats`, `color`, `status` ∈ {pending, active, retired}. CK moto ≤ 2 places comme l'existant. Séparé des véhicules de location (`vehicle_details`).

**`driver_availability_windows`** : `driver_user_id` FK→, `during` tstzrange. **EX** `(driver_user_id WITH =, during WITH &&)` : pas de fenêtres qui se chevauchent pour un chauffeur.

**`fare_grids`** : `pickup_zone_id`, `dropoff_zone_id` (NULL = toute zone), `category_code` FK→, `base_price_xaf` > 0, `per_km_xaf` NULL (préparé pour la v2), `valid_during` tstzrange, `created_by_id`. **EX** sur (pickup_zone, dropoff_zone, category, valid_during) : une seule grille active par couple. Les grilles modifiées sont remplacées par une nouvelle ligne (historique).

**`rides`** (fusionne « ride_requests » et « rides » du cahier des charges : une demande est une course au statut `created`)
- `traveler_id` FK→, `category_code` FK→, `pickup_text`, `pickup_landmark`, `pickup_location geography(Point)` **NULL** (un échec de géocodage ne bloque jamais), idem `dropoff_*`.
- `asap` bool, `scheduled_at` timestamptz ; CK `asap OR scheduled_at IS NOT NULL`.
- `status` CK ∈ {created, awaiting_assignment, driver_assigned, driver_accepted, driver_en_route, arrived, in_progress, completed, cancelled, failed}.
- `fare_grid_id` FK→ (instantané), `estimated_fare_xaf`, `final_fare_xaf`, `payment_method` CK ∈ {online, cash}, `driver_user_id`, `transport_vehicle_id` (renseignés à l'acceptation), `cancel_reason`, `cancelled_by_id`, `cancellation_fee_xaf`.
- IX : (status, scheduled_at) pour la file de l'agent ; (traveler_id, created_at) ; (driver_user_id, status) ; gist sur les points.
- **`ride_events`** (ajout seul) : mêmes règles que `booking_events` (transitions valides, motif d'annulation obligatoire).
- **`ride_assignments`** : `ride_id`, `driver_user_id`, `assigned_by_id` (agent), `status` CK ∈ {offered, accepted, declined, expired, cancelled}, `offered_at`, `expires_at`, `responded_at`, `decline_reason`. UQ partiel : **une seule attribution active** (`offered`/`accepted`) par course.
  - **Déclencheur avant insertion** (même philosophie que la modération) : le chauffeur doit être dans `eligible_drivers`, de la bonne catégorie (via un véhicule actif), disponible (fenêtre couvrante), **et sous son plafond de dette**. Un chauffeur non vérifié ou endetté ne peut donc pas être attribué, même si le code applicatif est défaillant.
  - **EX** `(driver_user_id WITH =, tstzrange(scheduled_at, scheduled_at + durée_blocage) WITH &&) WHERE status IN ('offered','accepted')` : pas de double attribution à un même créneau (décision D8 sur la durée de blocage).
- **`ride_share_links`** : ride_id, `token_hash` (UQ, jamais le jeton en clair), `expires_at`, `revoked_at`.
- Numéros d'urgence : paramètre de configuration (4.9), pas une table.

### 4.6 Paiements, commissions, portefeuille, reversements

**`payment_intents`** : `payer_id`, `purpose` CK ∈ {booking_payment, deposit, ride_payment, wallet_topup}, `booking_id` / `ride_id` / `wallet_id` (CK cohérent avec `purpose`), `gross_amount_xaf` > 0, `discount_xaf` ≥ 0 défaut 0 (réservé v2), `amount_xaf = gross − discount` (CK), `currency` = XAF, `method` CK ∈ {orange_money, mtn_momo, card, cash}, `provider`, `status`, `idempotency_key` UQ, `expires_at`.

**`payment_transactions`**
- `intent_id` FK→, `provider`, `provider_reference`, **UQ (provider, provider_reference)**, `amount_xaf` > 0, `fee_xaf` ≥ 0, `status` CK ∈ {pending, initiated, succeeded, failed, cancelled, refund_pending, refunded, partially_refunded}, `confirmed_via` CK ∈ {provider_webhook, provider_api, cash_declared, manual_adjustment}, `confirmed_at`.
- **CK `status = 'succeeded'` ⇒ `confirmed_via` et `confirmed_at` non NULL.** Il n'existe pas de valeur « redirection navigateur » : un paiement ne peut pas être marqué réussi sur cette seule base.
- Aucune donnée de carte (aucune colonne PAN/CVV). Cons. : jamais supprimées.

**`payment_webhook_events`** : `provider`, `provider_event_id`, **UQ (provider, provider_event_id)** (un évènement rejoué est rejeté par la base), `signature_valid` bool, `payload` jsonb (nettoyé), `received_at`, `processed_at`, `outcome`. Cons. : à purger après la durée à valider (D11).

**`refunds`** : `transaction_id` FK→, `amount_xaf` > 0, `mode` CK ∈ {provider_api, manual}, `manual_reference` (obligatoire si `manual`), `status` CK ∈ {requested, approved, completed, failed}, `reason` non vide, `requested_by_id`, `approved_by_id` (≠ demandeur, `payment.refund`), `dispute_id` NULL. Déclencheur : somme des remboursements ≤ montant de la transaction.

**`receipts`** : `receipt_number` UQ (séquence PostgreSQL, sans trou garanti non exigé), `kind` ∈ {payment, refund, payout}, `transaction_id`/`refund_id`/`payout_id` (un seul), `issued_to_id`, `amount_xaf`, `file_id` NULL (PDF généré à la demande), `issued_at`. Ajout seul.

**`commission_rules`** : `service` CK ∈ {ride, vehicle_rental, apartment_stay}, `rate_bp` 0..10000, `base` CK ∈ {amount_paid, amount_excl_fees} (D3), `effective_during` tstzrange, `created_by_id`, `reason`. **EX** `(service WITH =, effective_during WITH &&)` : une seule règle en vigueur par service ; un changement de taux = nouvelle ligne, jamais une modification (ajout seul sauf clôture de la borne supérieure). Chaque changement est audité.

**`commission_entries`** : `payment_transaction_id` FK→ (UQ avec `entry_type`), `entry_type` CK ∈ {accrual, reversal}, `reversal_of_id`, `rule_id` FK→ (RESTRICT), `rate_bp_applied` (instantané), `base_amount_xaf`, `platform_share_xaf`, `provider_share_xaf`, `provider_user_id`.
- **CK `platform_share_xaf + provider_share_xaf = base_amount_xaf`** : l'égalité est garantie par la base.
- Règle d'arrondi (D3, proposée) : `platform = round_half_up(base × rate_bp / 10000)`, `provider = base − platform`. Les remises v2 s'intègrent en modifiant la base, sans toucher à la contrainte.
- Les courses payées en espèces produisent aussi une `payment_transaction` (`cash_declared`) donc une `commission_entry`, qui génère le débit au portefeuille du chauffeur.

**`wallets`** : `user_id` UQ FK→ (chauffeurs et propriétaires), `currency` = XAF, `debt_ceiling_override_xaf` NULL (sinon plafond global des paramètres).

**`wallet_entries`** (registre, **ajout seul**, bigint identité)
- `wallet_id`, `entry_type` CK ∈ {earning, commission_debit, topup, payout, adjustment, dispute_hold, dispute_release, refund_clawback}, `amount_xaf` signé non nul (CK du signe selon le type), `available_at` (date à partir de laquelle un gain est reversable), **`reason` non vide obligatoire**, `created_by_id` (NULL seulement pour les écritures `system` issues d'un évènement tracé), `commission_entry_id`, `payment_transaction_id`, `payout_id`, `dispute_id`, `idempotency_key` UQ.
- UQ (`commission_entry_id`, `entry_type`) : une commission n'est jamais débitée deux fois.
- **Pas de colonne « solde »** : vue `wallet_balances` (somme des écritures, solde disponible = hors gels). Corrections par écriture compensatoire.
- `adjustment` exige un auteur détenant `wallet.adjust` (déclencheur) et un motif ; il est écrit aussi dans `audit_logs`.
- Vue `driver_debt_status` : `solde < −plafond` ⇒ bloqué (utilisée par `eligible_drivers` et par le déclencheur d'attribution).

**`payout_accounts`** : `user_id`, `method` CK ∈ {mobile_money, bank_transfer}, `label`, `account_ref_encrypted` (chiffré côté application, jamais en clair, D10), `is_default`, `verified_at`.

**`payouts`** : `wallet_id`, `amount_xaf` > 0, `status` CK ∈ {to_pay, in_progress, paid, failed}, `method`, `payout_account_id`, `scheduled_for`, `validated_by_id`, `validated_at`, `paid_at`, `provider_reference`, `is_manual`, `failure_reason`. CK : `in_progress`/`paid` ⇒ validé ; validateur ≠ bénéficiaire et détenteur de `payout.validate` (déclencheur) ; `is_manual` ⇒ `provider_reference` renseignée au passage à `paid`. **`payout_items`** : `payout_id`, `wallet_entry_id` **UQ** : une écriture de gain ne peut être reversée qu'une fois.

### 4.7 Notifications

**`notifications`** : `user_id`, `event_type`, `entity_type`, `entity_id`, `payload` jsonb (données minimales, jamais de coordonnées), `idempotency_key` **UQ** (un évènement rejoué ne crée pas deux notifications), `read_at`, `created_at`.
**`notification_deliveries`** : `notification_id`, `channel` CK ∈ {in_app, email, sms, whatsapp, push}, `status` CK ∈ {pending, sent, failed, **not_configured**, skipped_by_preference}, `attempts`, `last_error`, `provider_reference`, `sent_at` ; UQ (notification_id, channel). Un canal non configuré est enregistré comme tel, jamais simulé en silence.
**`notification_preferences`** : PK (user_id, category, channel), `enabled`. Les catégories critiques gardent au moins un canal autre que push (règle appliquée côté serveur, testée).
**`push_subscriptions`** : `user_id`, `endpoint` UQ, `keys` jsonb chiffré, `platform`, `revoked_at`.

### 4.8 Messagerie, signalements, support

**`conversations`** : `booking_id` ou `ride_id` (CK exactement un), UQ par cible, `closed_at`. **`conversation_participants`** : PK (conversation_id, user_id), `left_at`. **`messages`** : `conversation_id`, `sender_id`, `body`, `status` CK ∈ {delivered, blocked}, `contact_filter_action` ∈ {none, warned, blocked}, `created_at`. Ajout seul (retrait par `deleted_at` à des fins de modération, D11). Le sélecteur API filtre sur la participation, et l'accès à une conversation est refusé aux non-participants.
**`contact_leak_events`** : `message_id`, `user_id`, `kind` ∈ {phone, email, link}, `action` ∈ {warn, block}, `rule_snapshot`, `masked_excerpt` (jamais la valeur complète), `detected_at`. Lecture réservée à `contact_leak.read`.
**Vue `counterparty_contacts`** (même patron que `public_listings`) : n'expose téléphone/email de l'autre partie **que** si la réservation est `confirmed` ou au-delà, ou si l'attribution de course est `accepted`. L'API ne lit les coordonnées d'autrui que par cette vue.
**`reports`** : `reporter_id`, `target_type` CK ∈ {user, listing, booking, ride, message}, `target_id` uuid, `reason_code`, `description`, `status` ∈ {open, in_review, actioned, dismissed}, `handled_by_id`, `resolution`.
**`support_categories`** (code, labels fr/en, `default_priority`) ; **`support_tickets`** (`ticket_number` UQ, `requester_id`, `category_code`, `priority` ∈ {low, normal, high, urgent}, `status` ∈ {open, in_progress, waiting_user, resolved, closed}, `assignee_id`, `related_booking_id`/`related_ride_id` NULL, `subject`) ; **`support_ticket_events`** (ajout seul : commentaire public ou interne, changement de statut/priorité/responsable) ; **`ticket_attachments`** (ticket_id, file_id).
**`private_files`** : `storage_key` UQ, `owner_user_id`, `purpose`, `mime_type`, `byte_size`, `sha256`, `scan_status`, `created_at`. Jamais d'URL publique ; accès par URL signée courte après contrôle de permission.

### 4.9 Conformité et paramètres

**`consent_records`** (user_id, `document_type` ∈ {terms, privacy}, `version`, `accepted_at`) ; **`data_retention_events`** (entity_type, entity_id, `action` ∈ {anonymized, purged}, `performed_by_id`, `performed_at`, `policy_ref`).
**`platform_settings`** : `key` (PK), `value` jsonb, `updated_by_id`, `updated_at` ; chaque modification est écrite dans `audit_logs`. Contient : plafond de dette global, délais d'acceptation (course et réservation), durée de la réservation provisoire, règle anti-contournement (`warn`/`block`), espèces autorisées par service, numéros d'urgence locaux (affichés avec la mention « pas un service d'urgence garanti »), politique de remodération.
**`service_payment_methods`** : PK (service, method), `is_enabled` (moyens de paiement et espèces autorisés par type de service).

## 5. Règles de suppression et de conservation

| Donnée | Règle |
|---|---|
| Comptes | Pas de suppression physique ; **anonymisation** (D12). FK vers users en RESTRICT partout. |
| Réservations, courses, litiges, contrats | Conservées, jamais supprimées. |
| Écritures financières, transactions, remboursements, reçus, commissions, reversements | Ajout seul, jamais supprimées ; durée légale à valider (D11). |
| `audit_logs`, `*_events` | Ajout seul. |
| Occupations (`listing_occupancies`) | Suivent la réservation ; les blocages passés sont purgeables. |
| Messages | Conservation à valider (D11) ; lecture limitée aux participants et au support habilité. |
| Webhooks bruts, `contact_leak_events` | Purge après durée à valider. |
| Fichiers privés | Références conservées tant que l'objet métier existe ; objets supprimés à l'anonymisation si la loi le permet. |
| Positions GPS | Hors v1 (v2 : `ride_locations`, rétention à définir). |

## 6. Index (synthèse)

Tous les gist des contraintes d'exclusion ; `bookings` (traveler/owner/listing + statuts) ; partiels d'expiration ; `rides` (statut + date) ; `wallet_entries` (wallet_id, created_at) ; `notifications` (user_id, read_at) ; `messages` (conversation_id, created_at) ; `support_tickets` (assignee_id, status) ; tous les index sur clés étrangères fréquemment jointes. Les index définitifs seront confirmés par `EXPLAIN` sur le jeu de démonstration à l'étape B.

## 7. Plan des migrations (étape B)

| Migration | Contenu |
|---|---|
| 0003 | Rôles et permissions, correctif du déclencheur de modération (par permission), élargissement de l'index KYC, `anonymized_at` |
| 0004 | Paramètres, fichiers privés, politiques d'annulation, conditions et tarifs d'annonce |
| 0005 | Réservations, évènements, **occupations + contrainte d'exclusion**, contrats, états des lieux, caution, avis |
| 0006 | Litiges |
| 0007 | Transport (catégories, zones, chauffeurs, véhicules, disponibilité, grilles, courses, attributions) |
| 0008 | Paiements, remboursements, reçus |
| 0009 | Commissions, portefeuilles, reversements, vues de solde et d'éligibilité |
| 0010 | Notifications, messagerie, signalements, support, conformité |

Chaque migration a un `downgrade` testé sur base vide. Les données de démonstration sont dans un script séparé (`scripts/seed_demo.py`) qui marque ses lignes (courriel `@demo.danl.invalid`, indicateur dédié) et refuse de s'exécuter si `APP_ENV` = production.

## 8. Décisions à valider avant l'étape B

Le schéma ci-dessus s'applique avec les **valeurs par défaut proposées**. Une réponse différente ne change qu'une valeur ou une migration ; aucune n'invalide l'ensemble.

| # | Décision | Défaut proposé | Source |
|---|---|---|---|
| D1 | Rôle `admin` existant et déclencheur de modération | Le déclencheur vérifie la **permission** `listing.moderate` ; `admin` migré vers `super_admin`. Les tests de modération sont mis à jour. | Technique, à confirmer |
| D2 | Plusieurs justificatifs approuvés par chauffeur | Index unique élargi à (utilisateur, finalité, type de document) | Constat 3 |
| D3 | Base de calcul des commissions, TVA, arrondi | Base = montant payé ; taux en points de base ; plateforme arrondie à l'entier, prestataire = reste. TVA non modélisée tant que non tranchée (colonne ajoutable plus tard). | §12 du cahier des charges |
| D4 | Taux de commission | Non figés : 15 % / 10 % / 12 % du cahier des charges sont **indicatifs**, saisis en paramètres | §12 |
| D5 | Réservation provisoire (en attente de paiement) | Elle **bloque** le calendrier (occupation `hold`) ; durée dans `platform_settings` | §4.5 |
| D6 | Location avec chauffeur | Colonne `with_driver` prévue ; **aucune règle métier** tant que le client n'a pas confirmé qui fournit le chauffeur | §12 |
| D7 | Caution | Les trois modes sont supportés par le schéma ; la liste autorisée reste à confirmer | §12 |
| D8 | Attribution des courses : durée de blocage d'un créneau chauffeur | 2 h par défaut pour l'exclusion de chevauchement (paramétrable) | À confirmer |
| D9 | Moto-taxi et catégories | `is_active` par catégorie ; moto-taxi désactivable | §12 |
| D10 | Coordonnées de reversement (Mobile Money / banque) | Stockées chiffrées côté application, jamais en clair ni dans les journaux | Sécurité |
| D11 | Durées de conservation (messages, webhooks, positions, financier) | **Aucune durée inventée** ; à faire valider juridiquement (législation camerounaise) | §6 |
| D12 | Suppression de compte | Anonymisation (colonne `anonymized_at`, contrainte « contact obligatoire » assouplie) | Constat 4 |
| D13 | Calendrier | `tstzrange` UTC `[début, fin)` pour véhicules et appartements ; heures d'arrivée/départ en heure du Cameroun | Technique |
| D14 | Avis | Possibles uniquement après `completed` ; fenêtre de dépôt à définir (sans limite tant que non décidé) | §4.9 |
| D15 | Tarification des courses v1 | Grille par zone et catégorie ; calcul distance/durée préparé (`per_km_xaf`) mais inactif | §12 |

Questions métier de la section 12 **non couvertes par une valeur par défaut** (à transmettre au client) : zone de lancement, liste exacte des justificatifs (chauffeurs, véhicules, annonces), prestataire de paiement, plafond de dette, calendrier et mode des reversements, délais et pénalités d'annulation, règle anti-contournement (avertissement ou blocage).
