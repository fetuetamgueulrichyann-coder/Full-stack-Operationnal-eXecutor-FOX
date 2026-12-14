# Modèle de données (migration 0002)

> Ce document décrit l'état après la migration 0002. Les migrations 0003 à 0010 (prompt 2) sont décrites dans [data-model-v2.md](data-model-v2.md).

Document généré à partir du schéma réellement appliqué, puis complété à la main pour les règles métier.
Les types, nullabilités et valeurs par défaut ci-dessous sont ceux de PostgreSQL.

## Principes

- Clés primaires `uuid` (`gen_random_uuid()`) pour les entités métier ; entiers d'identité pour les référentiels
  (rôles, permissions, équipements) ; `bigint` d'identité pour le journal d'audit.
- Toutes les dates sont des `timestamptz` (UTC). `updated_at` est tenu à jour par un déclencheur SQL.
- Montants : `bigint` en francs CFA (XAF n'a pas de subdivision), colonne `currency` figée à `XAF`. Aucun flottant.
- Énumérations stockées en `varchar` + contrainte `CHECK` (plus simples à faire évoluer qu'un type natif).
- Localisation : `geography(Point, 4326)` (PostGIS) avec index GiST.
- Aucun fichier en base : les médias et documents sont des **références** (`storage_key`) vers le futur stockage objet.
- Aucune donnée n'est supprimée physiquement quand elle est tracée : les clés étrangères vers `users` sont en `RESTRICT`.

## Règle de modération (garantie par la base)

Aucune annonce n'est publique avant validation par un administrateur.

1. Une annonce naît toujours en `draft` (déclencheur `listings_guard_insert`).
2. Son statut ne change que par l'insertion d'un évènement dans `listing_moderation_events`
   (déclencheur `listings_guard_update` : tout autre `UPDATE` du statut, de `submitted_at`, `approved_at` ou
   `approved_by_id` est refusé).
3. Avant insertion de l'évènement (`moderation_events_before_insert`) :
   - le statut de départ doit être le statut courant ;
   - approuver, rejeter, suspendre ou réintégrer exige un **administrateur actif** qui n'est **pas** le propriétaire ;
   - soumettre ou resoumettre exige le propriétaire (compte actif) et des détails du bien renseignés ;
   - la transition doit figurer dans la contrainte `valid_transition` ; rejet et suspension exigent un motif.
4. Après insertion (`moderation_events_after_insert`), le statut de l'annonce est mis à jour. La contrainte
   `complete_when_submitted` refuse tout statut autre que `draft` si titre, prix, période, ville ou position manquent,
   et `approved_has_approver` impose l'approbateur et la date.
5. L'historique et le journal d'audit sont en ajout seul (UPDATE et DELETE refusés).
6. La vue `public_listings` n'expose que les annonces `approved` et masque statut, adresse précise et champs internes.

Transitions autorisées : `draft → pending` (submitted) · `rejected | suspended → pending` (resubmitted) ·
`pending → approved` · `pending → rejected` · `pending | approved → suspended` · `suspended → approved` (reinstated).

Limite connue : un superutilisateur PostgreSQL peut désactiver les déclencheurs. Les comptes applicatifs ne doivent
jamais être superutilisateurs en production.

## Identité

### `users`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `uuid` | non | `gen_random_uuid()` |
| `email` | `citext` | oui |  |
| `email_verified_at` | `timestamp with time zone` | oui |  |
| `phone_e164` | `character varying(16)` | oui |  |
| `phone_verified_at` | `timestamp with time zone` | oui |  |
| `password_hash` | `character varying(255)` | oui |  |
| `status` | `character varying(24)` | non | `'active'::character varying` |
| `status_reason` | `text` | oui |  |
| `status_changed_at` | `timestamp with time zone` | oui |  |
| `preferred_locale` | `character varying(5)` | non | `'fr'::character varying` |
| `updated_at` | `timestamp with time zone` | non | `now()` |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_users` : `PRIMARY KEY (id)`

**Unicité**

- `uq_users_email` : `UNIQUE (email)`
- `uq_users_phone_e164` : `UNIQUE (phone_e164)`

**Contraintes CHECK**

- `ck_users_account_status` : `CHECK (((status)::text = ANY ((ARRAY['active'::character varying, 'suspended'::character varying, 'disabled'::character varying])::text[])))`
- `ck_users_contact_required` : `CHECK (((email IS NOT NULL) OR (phone_e164 IS NOT NULL)))`
- `ck_users_email_format` : `CHECK ((email ~* '^[^@\s]+@[^@\s]+\.[^@\s]+$'::citext))`
- `ck_users_email_verified_needs_email` : `CHECK (((email_verified_at IS NULL) OR (email IS NOT NULL)))`
- `ck_users_phone_e164_format` : `CHECK (((phone_e164)::text ~ '^\+[1-9][0-9]{7,14}$'::text))`
- `ck_users_phone_verified_needs_phone` : `CHECK (((phone_verified_at IS NULL) OR (phone_e164 IS NOT NULL)))`
- `ck_users_preferred_locale` : `CHECK (((preferred_locale)::text = ANY ((ARRAY['fr'::character varying, 'en'::character varying])::text[])))`

**Index**

- `ix_users_status` : `btree (status)`

### `user_profiles`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `user_id` | `uuid` | non |  |
| `first_name` | `character varying(80)` | oui |  |
| `last_name` | `character varying(80)` | oui |  |
| `display_name` | `character varying(100)` | oui |  |
| `date_of_birth` | `date` | oui |  |
| `avatar_storage_key` | `character varying(500)` | oui |  |
| `country_code` | `character varying(2)` | non | `'CM'::character varying` |
| `city` | `character varying(100)` | oui |  |
| `neighborhood` | `character varying(100)` | oui |  |
| `address_line` | `character varying(255)` | oui |  |
| `emergency_contact_name` | `character varying(120)` | oui |  |
| `emergency_contact_phone` | `character varying(16)` | oui |  |
| `updated_at` | `timestamp with time zone` | non | `now()` |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_user_profiles` : `PRIMARY KEY (user_id)`

**Clés étrangères**

- `fk_user_profiles_user_id_users` : `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE`

**Contraintes CHECK**

- `ck_user_profiles_birth_date_range` : `CHECK (((date_of_birth IS NULL) OR (date_of_birth > '1900-01-01'::date)))`
- `ck_user_profiles_country_code_format` : `CHECK (((country_code)::text ~ '^[A-Z]{2}$'::text))`
- `ck_user_profiles_emergency_phone_format` : `CHECK (((emergency_contact_phone IS NULL) OR ((emergency_contact_phone)::text ~ '^\+[1-9][0-9]{7,14}$'::text)))`

### `roles`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `smallint` | non |  |
| `code` | `character varying(30)` | non |  |
| `label_fr` | `character varying(60)` | non |  |
| `label_en` | `character varying(60)` | non |  |

**Clé primaire**

- `pk_roles` : `PRIMARY KEY (id)`

**Unicité**

- `uq_roles_code` : `UNIQUE (code)`

**Contraintes CHECK**

- `ck_roles_code_format` : `CHECK (((code)::text ~ '^[a-z_]+$'::text))`

### `permissions`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `smallint` | non |  |
| `code` | `character varying(60)` | non |  |
| `description` | `character varying(255)` | oui |  |

**Clé primaire**

- `pk_permissions` : `PRIMARY KEY (id)`

**Unicité**

- `uq_permissions_code` : `UNIQUE (code)`

**Contraintes CHECK**

- `ck_permissions_code_format` : `CHECK (((code)::text ~ '^[a-z_]+\.[a-z_]+$'::text))`

### `role_permissions`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `role_id` | `smallint` | non |  |
| `permission_id` | `smallint` | non |  |

**Clé primaire**

- `pk_role_permissions` : `PRIMARY KEY (role_id, permission_id)`

**Clés étrangères**

- `fk_role_permissions_permission_id_permissions` : `FOREIGN KEY (permission_id) REFERENCES permissions(id) ON DELETE CASCADE`
- `fk_role_permissions_role_id_roles` : `FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE`

### `user_roles`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `user_id` | `uuid` | non |  |
| `role_id` | `smallint` | non |  |
| `granted_at` | `timestamp with time zone` | non | `now()` |
| `granted_by_id` | `uuid` | oui |  |

**Clé primaire**

- `pk_user_roles` : `PRIMARY KEY (user_id, role_id)`

**Clés étrangères**

- `fk_user_roles_granted_by_id_users` : `FOREIGN KEY (granted_by_id) REFERENCES users(id) ON DELETE RESTRICT`
- `fk_user_roles_role_id_roles` : `FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE RESTRICT`
- `fk_user_roles_user_id_users` : `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE`

**Index**

- `ix_user_roles_role_id` : `btree (role_id)`

### `kyc_verifications`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `uuid` | non | `gen_random_uuid()` |
| `user_id` | `uuid` | non |  |
| `purpose` | `character varying(24)` | non |  |
| `document_type` | `character varying(24)` | non |  |
| `document_storage_key` | `character varying(500)` | oui |  |
| `document_number_last4` | `character varying(4)` | oui |  |
| `document_expires_on` | `date` | oui |  |
| `status` | `character varying(24)` | non | `'pending'::character varying` |
| `submitted_at` | `timestamp with time zone` | non | `now()` |
| `reviewed_by_id` | `uuid` | oui |  |
| `reviewed_at` | `timestamp with time zone` | oui |  |
| `rejection_reason` | `text` | oui |  |
| `updated_at` | `timestamp with time zone` | non | `now()` |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_kyc_verifications` : `PRIMARY KEY (id)`

**Clés étrangères**

- `fk_kyc_verifications_reviewed_by_id_users` : `FOREIGN KEY (reviewed_by_id) REFERENCES users(id) ON DELETE RESTRICT`
- `fk_kyc_verifications_user_id_users` : `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE RESTRICT`

**Contraintes CHECK**

- `ck_kyc_verifications_kyc_document_type` : `CHECK (((document_type)::text = ANY ((ARRAY['national_id'::character varying, 'passport'::character varying, 'driver_license'::character varying, 'vehicle_registration'::character varying, 'property_proof'::character varying])::text[])))`
- `ck_kyc_verifications_kyc_purpose` : `CHECK (((purpose)::text = ANY ((ARRAY['identity'::character varying, 'driver'::character varying, 'owner'::character varying])::text[])))`
- `ck_kyc_verifications_kyc_status` : `CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'approved'::character varying, 'rejected'::character varying, 'expired'::character varying])::text[])))`
- `ck_kyc_verifications_last4_format` : `CHECK (((document_number_last4 IS NULL) OR ((document_number_last4)::text ~ '^[A-Za-z0-9]{4}$'::text)))`
- `ck_kyc_verifications_rejection_needs_reason` : `CHECK ((((status)::text <> 'rejected'::text) OR ((rejection_reason IS NOT NULL) AND (length(btrim(rejection_reason)) > 0))))`
- `ck_kyc_verifications_review_consistency` : `CHECK (((((status)::text = 'pending'::text) AND (reviewed_by_id IS NULL) AND (reviewed_at IS NULL)) OR ((status)::text = 'expired'::text) OR (((status)::text = ANY ((ARRAY['approved'::character varying, 'rejected'::character varying])::text[])) AND (reviewed_by_id IS NOT NULL) AND (reviewed_at IS NOT NULL))))`

**Index**

- `ix_kyc_verifications_status` : `btree (status)`
- `ix_kyc_verifications_user_id` : `btree (user_id)`
- `uq_kyc_one_approved_per_document` : `btree (user_id, purpose, document_type) WHERE ((status)::text = 'approved'::text)` (migration 0003)
- `uq_kyc_one_pending_per_document` : `btree (user_id, purpose, document_type) WHERE ((status)::text = 'pending'::text)` (migration 0003)

## Annonces

### `listings`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `uuid` | non | `gen_random_uuid()` |
| `listing_type` | `character varying(12)` | non |  |
| `owner_id` | `uuid` | non |  |
| `title` | `character varying(150)` | oui |  |
| `description` | `text` | oui |  |
| `status` | `character varying(24)` | non | `'draft'::character varying` |
| `price_xaf` | `bigint` | oui |  |
| `price_period` | `character varying(8)` | oui |  |
| `currency` | `character varying(3)` | non | `'XAF'::character varying` |
| `city` | `character varying(100)` | oui |  |
| `neighborhood` | `character varying(100)` | oui |  |
| `address_text` | `character varying(255)` | oui |  |
| `location` | `geography(Point,4326)` | oui |  |
| `is_available` | `boolean` | non | `true` |
| `available_from` | `date` | oui |  |
| `available_until` | `date` | oui |  |
| `submitted_at` | `timestamp with time zone` | oui |  |
| `approved_at` | `timestamp with time zone` | oui |  |
| `approved_by_id` | `uuid` | oui |  |
| `updated_at` | `timestamp with time zone` | non | `now()` |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_listings` : `PRIMARY KEY (id)`

**Clés étrangères**

- `fk_listings_approved_by_id_users` : `FOREIGN KEY (approved_by_id) REFERENCES users(id) ON DELETE RESTRICT`
- `fk_listings_owner_id_users` : `FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE RESTRICT`

**Unicité**

- `uq_listings_id_listing_type` : `UNIQUE (id, listing_type)`

**Contraintes CHECK**

- `ck_listings_approved_has_approver` : `CHECK ((((status)::text <> 'approved'::text) OR ((approved_at IS NOT NULL) AND (approved_by_id IS NOT NULL))))`
- `ck_listings_availability_window` : `CHECK (((available_from IS NULL) OR (available_until IS NULL) OR (available_from <= available_until)))`
- `ck_listings_complete_when_submitted` : `CHECK ((((status)::text = 'draft'::text) OR ((title IS NOT NULL) AND (price_xaf IS NOT NULL) AND (price_period IS NOT NULL) AND (city IS NOT NULL) AND (location IS NOT NULL))))`
- `ck_listings_currency_xaf` : `CHECK (((currency)::text = 'XAF'::text))`
- `ck_listings_listing_status` : `CHECK (((status)::text = ANY ((ARRAY['draft'::character varying, 'pending'::character varying, 'approved'::character varying, 'rejected'::character varying, 'suspended'::character varying])::text[])))`
- `ck_listings_listing_type` : `CHECK (((listing_type)::text = ANY ((ARRAY['vehicle'::character varying, 'apartment'::character varying])::text[])))`
- `ck_listings_price_period` : `CHECK (((price_period)::text = ANY ((ARRAY['day'::character varying, 'night'::character varying, 'week'::character varying, 'month'::character varying])::text[])))`
- `ck_listings_price_positive` : `CHECK (((price_xaf IS NULL) OR (price_xaf > 0)))`
- `ck_listings_title_not_blank` : `CHECK (((title IS NULL) OR (length(btrim((title)::text)) > 0)))`

**Index**

- `ix_listings_location` : `gist (location)`
- `ix_listings_owner_id` : `btree (owner_id, status)`
- `ix_listings_public_search` : `btree (listing_type, city, price_xaf) WHERE ((status)::text = 'approved'::text)`

### `vehicle_details`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `listing_id` | `uuid` | non |  |
| `listing_type` | `character varying(12)` | non | `'vehicle'::character varying` |
| `category` | `character varying(12)` | non |  |
| `brand` | `character varying(60)` | non |  |
| `model` | `character varying(60)` | non |  |
| `model_year` | `smallint` | non |  |
| `registration_plate` | `character varying(20)` | oui |  |
| `seats` | `smallint` | non |  |
| `transmission` | `character varying(12)` | non |  |
| `updated_at` | `timestamp with time zone` | non | `now()` |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_vehicle_details` : `PRIMARY KEY (listing_id)`

**Clés étrangères**

- `fk_vehicle_details_listing` : `FOREIGN KEY (listing_id, listing_type) REFERENCES listings(id, listing_type) ON DELETE CASCADE`

**Contraintes CHECK**

- `ck_vehicle_details_model_year_range` : `CHECK (((model_year >= 1980) AND (model_year <= 2100)))`
- `ck_vehicle_details_moto_max_two_seats` : `CHECK ((((category)::text <> 'moto'::text) OR (seats <= 2)))`
- `ck_vehicle_details_plate_normalized` : `CHECK (((registration_plate IS NULL) OR ((registration_plate)::text ~ '^[A-Z0-9-]{3,20}$'::text)))`
- `ck_vehicle_details_seats_range` : `CHECK (((seats >= 1) AND (seats <= 60)))`
- `ck_vehicle_details_transmission` : `CHECK (((transmission)::text = ANY ((ARRAY['manual'::character varying, 'automatic'::character varying])::text[])))`
- `ck_vehicle_details_type_is_vehicle` : `CHECK (((listing_type)::text = 'vehicle'::text))`
- `ck_vehicle_details_vehicle_category` : `CHECK (((category)::text = ANY ((ARRAY['moto'::character varying, 'economy'::character varying, 'sedan'::character varying, 'suv'::character varying, 'van'::character varying, 'minibus'::character varying])::text[])))`

**Index**

- `ix_vehicle_details_category` : `btree (category)`
- `uq_vehicle_details_registration_plate` : `btree (registration_plate)`

### `apartment_details`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `listing_id` | `uuid` | non |  |
| `listing_type` | `character varying(12)` | non | `'apartment'::character varying` |
| `bedrooms` | `smallint` | non |  |
| `bathrooms` | `smallint` | non |  |
| `max_guests` | `smallint` | non |  |
| `updated_at` | `timestamp with time zone` | non | `now()` |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_apartment_details` : `PRIMARY KEY (listing_id)`

**Clés étrangères**

- `fk_apartment_details_listing` : `FOREIGN KEY (listing_id, listing_type) REFERENCES listings(id, listing_type) ON DELETE CASCADE`

**Contraintes CHECK**

- `ck_apartment_details_bathrooms_range` : `CHECK (((bathrooms >= 0) AND (bathrooms <= 50)))`
- `ck_apartment_details_bedrooms_range` : `CHECK (((bedrooms >= 0) AND (bedrooms <= 50)))`
- `ck_apartment_details_max_guests_range` : `CHECK (((max_guests >= 1) AND (max_guests <= 100)))`
- `ck_apartment_details_type_is_apartment` : `CHECK (((listing_type)::text = 'apartment'::text))`

### `amenities`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `smallint` | non |  |
| `kind` | `character varying(12)` | non |  |
| `code` | `character varying(40)` | non |  |
| `label_fr` | `character varying(80)` | non |  |
| `label_en` | `character varying(80)` | non |  |

**Clé primaire**

- `pk_amenities` : `PRIMARY KEY (id)`

**Unicité**

- `uq_amenities_id_kind` : `UNIQUE (id, kind)`
- `uq_amenities_kind_code` : `UNIQUE (kind, code)`

**Contraintes CHECK**

- `ck_amenities_code_format` : `CHECK (((code)::text ~ '^[a-z_]+$'::text))`
- `ck_amenities_kind_valid` : `CHECK (((kind)::text = ANY ((ARRAY['vehicle'::character varying, 'apartment'::character varying])::text[])))`

### `listing_amenities`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `listing_id` | `uuid` | non |  |
| `amenity_id` | `smallint` | non |  |
| `listing_type` | `character varying(12)` | non |  |

**Clé primaire**

- `pk_listing_amenities` : `PRIMARY KEY (listing_id, amenity_id)`

**Clés étrangères**

- `fk_listing_amenities_amenity` : `FOREIGN KEY (amenity_id, listing_type) REFERENCES amenities(id, kind) ON DELETE RESTRICT`
- `fk_listing_amenities_listing` : `FOREIGN KEY (listing_id, listing_type) REFERENCES listings(id, listing_type) ON DELETE CASCADE`

**Index**

- `ix_listing_amenities_amenity_id` : `btree (amenity_id)`

### `listing_media`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `uuid` | non | `gen_random_uuid()` |
| `listing_id` | `uuid` | non |  |
| `media_type` | `character varying(8)` | non |  |
| `storage_key` | `character varying(500)` | non |  |
| `mime_type` | `character varying(100)` | non |  |
| `byte_size` | `bigint` | non |  |
| `width` | `integer` | oui |  |
| `height` | `integer` | oui |  |
| `position` | `smallint` | non | `0` |
| `is_cover` | `boolean` | non | `false` |
| `alt_text` | `character varying(255)` | oui |  |
| `created_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_listing_media` : `PRIMARY KEY (id)`

**Clés étrangères**

- `fk_listing_media_listing_id_listings` : `FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE CASCADE`

**Unicité**

- `uq_listing_media_listing_position` : `UNIQUE (listing_id, "position")`
- `uq_listing_media_storage_key` : `UNIQUE (storage_key)`

**Contraintes CHECK**

- `ck_listing_media_byte_size_positive` : `CHECK ((byte_size > 0))`
- `ck_listing_media_height_positive` : `CHECK (((height IS NULL) OR (height > 0)))`
- `ck_listing_media_media_type` : `CHECK (((media_type)::text = ANY ((ARRAY['image'::character varying, 'video'::character varying])::text[])))`
- `ck_listing_media_mime_matches_type` : `CHECK (((((media_type)::text = 'image'::text) AND ((mime_type)::text ~~ 'image/%%'::text)) OR (((media_type)::text = 'video'::text) AND ((mime_type)::text ~~ 'video/%%'::text))))`
- `ck_listing_media_position_non_negative` : `CHECK (("position" >= 0))`
- `ck_listing_media_width_positive` : `CHECK (((width IS NULL) OR (width > 0)))`

**Index**

- `ix_listing_media_listing_id` : `btree (listing_id)`
- `uq_listing_media_one_cover` : `btree (listing_id) WHERE is_cover`

### `listing_moderation_events`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `uuid` | non | `gen_random_uuid()` |
| `listing_id` | `uuid` | non |  |
| `action` | `character varying(16)` | non |  |
| `from_status` | `character varying(24)` | non |  |
| `to_status` | `character varying(24)` | non |  |
| `actor_user_id` | `uuid` | non |  |
| `reason` | `text` | oui |  |
| `decided_at` | `timestamp with time zone` | non | `now()` |

**Clé primaire**

- `pk_listing_moderation_events` : `PRIMARY KEY (id)`

**Clés étrangères**

- `fk_listing_moderation_events_actor_user_id_users` : `FOREIGN KEY (actor_user_id) REFERENCES users(id) ON DELETE RESTRICT`
- `fk_listing_moderation_events_listing_id_listings` : `FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE RESTRICT`

**Contraintes CHECK**

- `ck_listing_moderation_events_from_listing_status` : `CHECK (((from_status)::text = ANY ((ARRAY['draft'::character varying, 'pending'::character varying, 'approved'::character varying, 'rejected'::character varying, 'suspended'::character varying])::text[])))`
- `ck_listing_moderation_events_moderation_action` : `CHECK (((action)::text = ANY ((ARRAY['submitted'::character varying, 'resubmitted'::character varying, 'approved'::character varying, 'rejected'::character varying, 'suspended'::character varying, 'reinstated'::character varying])::text[])))`
- `ck_listing_moderation_events_reason_required` : `CHECK ((((action)::text <> ALL ((ARRAY['rejected'::character varying, 'suspended'::character varying])::text[])) OR ((reason IS NOT NULL) AND (length(btrim(reason)) > 0))))`
- `ck_listing_moderation_events_to_listing_status` : `CHECK (((to_status)::text = ANY ((ARRAY['draft'::character varying, 'pending'::character varying, 'approved'::character varying, 'rejected'::character varying, 'suspended'::character varying])::text[])))`
- `ck_listing_moderation_events_valid_transition` : `CHECK (((((action)::text = 'submitted'::text) AND ((from_status)::text = 'draft'::text) AND ((to_status)::text = 'pending'::text)) OR (((action)::text = 'resubmitted'::text) AND ((from_status)::text = ANY ((ARRAY['rejected'::character varying, 'suspended'::character varying])::text[])) AND ((to_status)::text = 'pending'::text)) OR (((action)::text = 'approved'::text) AND ((from_status)::text = 'pending'::text) AND ((to_status)::text = 'approved'::text)) OR (((action)::text = 'rejected'::text) AND ((from_status)::text = 'pending'::text) AND ((to_status)::text = 'rejected'::text)) OR (((action)::text = 'suspended'::text) AND ((from_status)::text = ANY ((ARRAY['pending'::character varying, 'approved'::character varying])::text[])) AND ((to_status)::text = 'suspended'::text)) OR (((action)::text = 'reinstated'::text) AND ((from_status)::text = 'suspended'::text) AND ((to_status)::text = 'approved'::text))))`

**Index**

- `ix_listing_moderation_events_actor` : `btree (actor_user_id)`
- `ix_listing_moderation_events_listing` : `btree (listing_id, decided_at)`

## Audit

### `audit_logs`

| Colonne | Type | Null | Défaut |
|---|---|---|---|
| `id` | `bigint` | non |  |
| `occurred_at` | `timestamp with time zone` | non | `now()` |
| `actor_user_id` | `uuid` | oui |  |
| `action` | `character varying(80)` | non |  |
| `entity_type` | `character varying(50)` | non |  |
| `entity_id` | `character varying(64)` | non |  |
| `details` | `jsonb` | non | `'{}'::jsonb` |
| `request_id` | `character varying(64)` | oui |  |

**Clé primaire**

- `pk_audit_logs` : `PRIMARY KEY (id)`

**Clés étrangères**

- `fk_audit_logs_actor_user_id_users` : `FOREIGN KEY (actor_user_id) REFERENCES users(id) ON DELETE RESTRICT`

**Contraintes CHECK**

- `ck_audit_logs_action_format` : `CHECK (((action)::text ~ '^[a-z_]+\.[a-z_]+$'::text))`

**Index**

- `ix_audit_logs_action` : `btree (action, occurred_at)`
- `ix_audit_logs_actor` : `btree (actor_user_id, occurred_at)`
- `ix_audit_logs_entity` : `btree (entity_type, entity_id, occurred_at)`

## Vue publique

`public_listings` (security_barrier) : `id, listing_type, owner_id, title, description, price_xaf, price_period,
currency, city, neighborhood, location, is_available, available_from, available_until, approved_at, created_at`
pour les seules annonces `approved`.

## Données de référence (migration 0002)

- Rôles : `traveler`, `driver`, `owner`, `admin`.
- Permissions : `listing.create`, `listing.moderate`, `user.manage`, `kyc.review`, `audit.read`.
- Équipements d'appartement (11) et de véhicule (6), avec libellés français et anglais.

