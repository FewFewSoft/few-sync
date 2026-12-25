# 002 — Synchronisation et sauvegardes

Statut : orientations initiales ; ne pas implémenter les comportements dont le contrat détaillé reste ouvert.

## Synchronisation

- Directions push et pull explicites, rsync over SSH. Exclusions globales et par projet ; protéger `.git` et `.ssh` qu'il s'agisse de fichiers ou de répertoires, ainsi que les configurations et données internes. Les exclusions ne garantissent pas la protection de tous les secrets.
- Dry-run strictement non mutatif. Prévisualisation et diagnostic concis ; éviter les confirmations systématiques et les allers-retours réseau inutiles.
- Ne pas supprimer silencieusement les fichiers propres à la destination. Le contrat exact de suppression, d'écrasement et de détection des conflits reste à valider avant les transferts réels.

## Shared backups

- Option proposée au setup, activation recommandée ; valeur par défaut définitive à confirmer. Rétention commune configurable, dix sauvegardes par historique, sans limite temporelle. Historique identifié par machine et chemin absolu de destination ; direction conservée dans les métadonnées.
- Stockage local à plat sous `data/backups/<id>/`, avec `metadata.json` et `files/` préservant les chemins relatifs d'origine. Métadonnées : version de format, identifiant, date, direction, source et destination (machine et chemin absolu), état de complétude.
- Étudier et valider `rsync --backup --backup-dir` pour conserver les fichiers remplacés ou supprimés, pas des snapshots complets. Pour push, sauvegarde côté récepteur puis rapatriement local ; ne supprimer la copie distante qu'après vérification du rapatriement. En cas d'échec ou d'interruption, conserver les données récupérables et signaler leur emplacement.
- Afficher l'emplacement des sauvegardes ; inventaire et nettoyage manuel. Rotation après succès vérifié, ne jamais purger automatiquement une sauvegarde incomplète ou incertaine. Ne jamais supprimer les données du workspace lors du nettoyage.
- Pas de diff intégré, de fusion ni de restauration automatique. Les fichiers restent directement exploitables par l'utilisateur. La rétention ne garantit pas un quota disque.

## Contrats à compléter avant implémentation

Résolution des chemins et identité des destinations, format JSONC et surcharge, options de suppression et conflits, validation des protections rsync (types de fichiers, interruptions, espace disque, concurrence), vérification du rapatriement et règles de nettoyage. Tester avec fixtures isolées ; aucune synchronisation utilisateur réelle.
