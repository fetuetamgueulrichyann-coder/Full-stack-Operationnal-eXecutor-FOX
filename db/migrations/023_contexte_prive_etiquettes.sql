-- Lot 1 / phase 1c (C5) : étiquettes du contexte temporaire du mode privé. Migration uniquement additive.
-- Chaque échange du mode privé reçoit, comme ceux d'une conversation normale, les catégories de données réellement
-- utilisées (calculées par le serveur, jamais par le modèle). Elles servent à garder la mémoire courte du mode privé
-- quand les niveaux seront appliqués, sans contourner les règles : le même masquage s'applique (history_gate).
-- Les lignes existantes restent NULL (= origine inconnue, sensible partout) ; ce contexte ne vit de toute façon que
-- quelques minutes. Aucune ligne n'est modifiée.
ALTER TABLE private_context ADD COLUMN IF NOT EXISTS data_classes TEXT[]
    CONSTRAINT private_context_data_classes_check CHECK (data_classes IS NULL OR data_classes <@ ARRAY['texte_libre', 'personnel', 'metier', 'fichier']::text[]);
