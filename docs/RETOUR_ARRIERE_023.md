# Retour arrière de la migration 023 (étiquettes du mode privé)

**En général, tu n'as rien à faire.** La migration ajoute une seule colonne nullable, `private_context.data_classes`. L'ancien
code l'ignore. Le contexte du mode privé ne vit que quelques minutes : la colonne ne contient jamais rien de durable.

Pour la retirer quand même (après avoir remis l'ancien code) :

```sql
ALTER TABLE private_context DROP COLUMN IF EXISTS data_classes;
```

C'est une opération destructive au sens du lanceur de migrations : elle ne se lance pas depuis `db/migrations/`, mais à la
main, après `scripts\backup.ps1`.
