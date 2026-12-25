# 001 — Périmètre produit

Statut : socle initial approuvé ; les contrats détaillés restent à compléter avant leur implémentation.

Few Sync est une CLI Python autonome d'orchestration de rsync over SSH. Privilégier la fluidité et les fonctionnalités natives des outils existants. Aucune dépendance à un agent de développement ou au Studio.

## Socle

- Package `few-sync`, module `few_sync`, CLI `few-sync`, architecture modulaire sous `src/`.
- uv, uv_build, Ruff (120 colonnes), ty, pytest ; installation de développement via `uv tool install --editable .` (installation effective hors périmètre du bootstrap).
- Configuration JSONC ; exemples dans `conf.samples/`, données persistantes dans `data/`, configuration locale dans `conf/`. Ne jamais stocker de données dans l'environnement interne de uv. Résolution exacte des chemins à valider avant implémentation de la configuration.
- Rsync et SSH obligatoires pour les transferts, chemins exécutables configurables. Aucun provisioning de dépendances externes par Few Sync.
- README bref avec prérequis et versions réellement validées ; documentation détaillée dans `docs/` si nécessaire.

## CLI cible

`few-sync` sans argument : diagnostic local rapide, en lecture seule. `setup` initialise la configuration ; en fin de parcours, indique les exclusions globales et par projet et affiche une commande d'édition de la configuration globale si un éditeur est configuré, sinon son chemin. Ne jamais ouvrir l'éditeur. `inspect` expose les paramètres effectifs. `push` et `pull` sont explicites ; aucun transfert automatique. Raccourcis fpush/fpull facultatifs, mécanisme à définir séparément.

## Hors périmètre initial

Pas de base de données, de moteur de transfert maison, de diff, de fusion, de restauration automatique, de provisioning de worker, de packaging Shell ni de publication. Ne pas modifier l'ancien outil. Aucun transfert réel vers des projets utilisateur dans les tests.

## Compatibilité

Few Sync est un nouveau produit sans rétrocompatibilité : aucune reprise des commandes, marqueurs `.codexignore`, configurations ou comportements historiques ; aucun mécanisme de migration ni alias de compatibilité. L'ancien outil sert uniquement de référence fonctionnelle et de retour d'expérience.
