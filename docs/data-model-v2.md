# Modèle de données — migrations 0003 à 0010 (prompt 2)

Conception détaillée et décisions D1 à D15 : [erd-prompt2-etape-a.md](erd-prompt2-etape-a.md). Ce document résume ce qui a été réellement appliqué et les garanties portées par la base.

## Migrations

| N° | Contenu |
|---|---|
| 0003 | Rôles `moderator`, `finance_manager`, `support_agent`, `super_admin`, 23 permissions, fonction `user_has_permission()`, index KYC par type de document, `users.anonymized_at` |
| 0004 | `audit_change()`, `platform_settings`, `service_payment_methods`, `private_files`, politiques d'annulation, conditions et tarifs de location |
| 0005 | `bookings`, `booking_events`, `listing_occupancies`, contrats, états des lieux et photos |
| 0006 | Litiges, évènements, pièces jointes |
| 0007 | Catégories de véhicules, zones, chauffeurs, véhicules de transport, disponibilités, grilles tarifaires, courses, affectations, liens de partage, avis |
| 0008 | Paiements, transactions, webhooks, remboursements, reçus, cautions |
| 0009 | Règles de commission, commissions, portefeuilles, comptes et reversements, registre, vues de dette et d'éligibilité |
| 0010 | Notifications, messagerie, signalements, support, consentements, journal de rétention |

Aucune migration déjà appliquée (0001, 0002) n'est modifiée. Chaque migration est réversible ; un retour complet à 0002 restitue le schéma d'origine.

## Garanties portées par la base

- **Pas de double réservation** : contrainte d'exclusion `ex_listing_occupancies_no_overlap` (`listing_id =`, `period &&`, `btree_gist`). Accepter une demande insère une occupation « hold » ; un chevauchement lève SQLSTATE 23P01. Périodes semi-ouvertes `[début, fin)` : départ et arrivée le même jour sont permis.
- **Statuts pilotés par évènements** (réservations, courses, modération, litiges) : le statut ne change que par l'insertion d'un évènement valide (acteur, transition, motif) ; l'historique est en ajout seul.
- **Argent** : montants en FCFA entiers, taux en points de base, partage exact `plateforme + prestataire = base` vérifié par la base (arrondi à 0,5 vers le haut).
- **Registre de portefeuille** en ajout seul, sans solde stocké (vues `wallet_balances`, `driver_debt_status`, `eligible_drivers`), motif obligatoire, ajustements réservés à la permission `wallet.adjust`, chaque écriture auditée.
- **Paiements** confirmés uniquement côté serveur (webhook signé ou API du fournisseur ; espèces déclarées) ; rejeu de webhook refusé.
- **Règles de commission** non modifiables ni supprimables (seule la clôture de la période est permise).
- **Coordonnées** des deux parties visibles seulement via la vue `counterparty_contacts` (réservation confirmée).

## Valeurs métier non décidées

Les réglages suivants existent dans `platform_settings` avec la valeur JSON `null` tant que le client n'a pas décidé ; le code ne doit pas inventer de défaut : `wallet.debt_ceiling_xaf`, `driver.required_documents`, `booking.request_ttl_minutes`, `booking.hold_ttl_minutes`, `ride.assignment_ttl_minutes`, `messaging.contact_leak_action`, `support.emergency_numbers`. `ride.slot_block_minutes` vaut 120.

## Données de démonstration

Séparées des migrations : `backend/seeds/demo_data.sql`, chargées par `python seeds/load_demo.py` (refuse de tourner hors développement). Identifiables par les e-mails `@demo.danl.invalid`, les titres `[DÉMO]` et les identifiants `de…`.

## Écarts avec le plan validé

- `admin` conservé comme alias historique, ses utilisateurs reçoivent aussi `super_admin` ; retrait prévu au prompt 3.
- Permission supplémentaire `booking.manage` ; type d'écriture supplémentaire `payout_reversal`.
- `deposits` créée en 0008 (et non 0005) ; déclencheur d'éligibilité chauffeur créé en 0009.
- Pas de clé étrangère sur `platform_settings.updated_by_id`.
- Catégorie `moto` créée inactive.
- Paiement en ligne confirmable uniquement par webhook ou API ; un seul remboursement en cours par transaction.
- Une réservation ne sort de `disputed` que par l'évènement `dispute_resolved`.
