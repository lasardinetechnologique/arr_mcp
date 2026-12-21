# plex-stack-mcp

Serveur MCP sur mesure pour piloter toute la stack Plex depuis Claude :
**Sonarr** (×2 : standard + anime), **Radarr** (×2 : standard + remux), **Prowlarr**, **qBittorrent**,
**Plex** (y compris affiches et fonds personnalisés), **Seerr** et **Wizarr**, à travers un reverse proxy.

85 outils, lecture et écriture. Les actions destructrices demandent une confirmation explicite.

## Installation (Windows)

1. Installe [uv](https://docs.astral.sh/uv/) dans PowerShell :
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```
2. Décompresse le projet, par exemple dans `C:\mcp\plex-stack-mcp`.
3. Copie `config.example.yaml` en `config.yaml` et remplis les URL et les clés.
4. Teste la configuration et l'accès à chaque service à travers le proxy :
   ```powershell
   cd C:\mcp\plex-stack-mcp
   uv run plex-stack-mcp --config config.yaml --check
   ```
   Chaque instance doit répondre `"ok":true` avec sa version.

## Brancher le serveur dans Claude

**Claude Desktop** : ouvre `%APPDATA%\Claude\claude_desktop_config.json` et ajoute :

```json
{
  "mcpServers": {
    "plex-stack": {
      "command": "uv",
      "args": ["run", "--directory", "C:\\mcp\\plex-stack-mcp", "plex-stack-mcp",
               "--config", "C:\\mcp\\plex-stack-mcp\\config.yaml"]
    }
  }
}
```

Tu peux aussi garder les secrets hors du fichier avec un bloc `"env": { "SONARR_API_KEY": "..." }`,
qui alimente les `${...}` de `config.yaml`. Redémarre ensuite Claude Desktop.

**Claude Code** :
```powershell
claude mcp add plex-stack -- uv run --directory C:\mcp\plex-stack-mcp plex-stack-mcp --config C:\mcp\plex-stack-mcp\config.yaml
```

## Conteneur Docker sur le serveur Plex (mode HTTP)

Le MCP tourne alors en `streamable-http` sur le port 8765, protégé par une **clé d'accès MCP** (à ne pas confondre
avec les clés des services).

L'image est publiée par GitHub Actions sur `ghcr.io/lasardinetechnologique/arr_mcp`, pour amd64 et arm64 :
`latest` (et `1`) après des tests réussis, `staging` pour la dernière construction de `main`, et un tag par commit.
Elle est reconstruite chaque dimanche pour suivre les mises à jour de l'image Python.

1. Sur le serveur, il suffit de `docker-compose.yml` et `.env.example` :
   ```bash
   cp .env.example .env
   docker compose pull
   docker compose run --rm plex-stack-mcp plex-stack-mcp --generate-token   # -> MCP_AUTH_TOKEN dans .env
   ```
   Remplis le reste de `.env` (clés des services, token Plex). `config.docker.yaml` lit tout depuis `.env`.
2. `docker compose up -d`, puis `docker compose ps` doit afficher `healthy`.
3. Vérifie les services depuis le conteneur :
   `docker compose exec plex-stack-mcp plex-stack-mcp --check`
4. Publie `http://127.0.0.1:8765` via ton reverse proxy sous un nom dédié (ex. `https://mcp.mondomaine.fr`, déclaré dans
   `MCP_ALLOWED_HOSTS`). Le point d'entrée MCP est `/mcp`, `/healthz` est public.

**Plex** : depuis le conteneur, Plex est joint via l'hôte Docker (`http://host.docker.internal:32400`), pas via
son URL publique. Si Plex est réglé sur « Connexions sécurisées : Requises », utilise l'URL
`https://<ip-avec-tirets>.<hash>.plex.direct:32400` (visible dans Plex Web > Paramètres > Accès à distance).

**URL internes** : pour éviter l'aller-retour par le reverse proxy, mets les URL Docker internes dans `.env`
(`SONARR_URL=http://sonarr:8989`…), laisse `PROXY_USER` vide et branche le conteneur sur le réseau
Docker de la stack (bloc `networks` commenté dans `docker-compose.yml`).

**Affiches depuis un fichier** : dépose les images dans `./artwork` sur le serveur ; pour `plex_upload_artwork_file`,
le chemin est `/artwork/mon-image.jpg`.

**Brancher Claude sur le conteneur** :
- Claude Code : `claude mcp add --transport http plex-stack https://mcp.mondomaine.fr/mcp --header "Authorization: Bearer <clé>"`
- claude.ai / Claude Desktop (Paramètres > Connecteurs > Ajouter un connecteur personnalisé) : ces clients n'envoient
  pas d'en-tête fixe ; utilise l'URL `https://mcp.mondomaine.fr/mcp?key=<clé>`. La clé apparaît alors dans les journaux
  HTTP du reverse proxy : désactive la journalisation de la query string pour ce frontend, ou change la clé si elle fuit.

Plusieurs clés sont acceptées (`MCP_AUTH_TOKEN=cle1,cle2`), pour en changer sans coupure. Sans clé, le serveur refuse
de démarrer en HTTP (sauf `--no-auth`, à réserver à un proxy qui authentifie lui-même).

## Reverse proxy : points d'attention

- **Authelia, Authentik et autres forward-auth** : les appels d'API ne passent pas une page de login.
  Ajoute une règle de contournement pour les chemins d'API, qui restent protégés par leur propre clé :
  `/api/*` pour les *arr, Seerr et Wizarr, `/api/v2/*` pour qBittorrent. Pour Plex, utilise un sous-domaine sans forward-auth.
- **Basic auth du proxy** ou **Cloudflare Access** : utilise `basic_auth` ou `headers` dans `defaults`
  (voir `config.example.yaml`).
- **qBittorrent** : le serveur envoie les en-têtes `Referer` et `Origin` attendus. Si tu obtiens encore un 401 ou un 403,
  désactive « Activer la protection contre le détournement de clic / CSRF » ou « Valider l'en-tête Host »
  dans Options > Interface Web, ou ajoute ton domaine dans la liste des domaines autorisés.
- **Certificat auto-signé** : `verify_ssl: false`, ou le chemin du certificat de ta CA.

## Trouver son token Plex

Dans Plex Web, ouvre un film, puis `⋯` > *Obtenir des infos* > *Afficher le XML*. L'URL ouverte se termine par
`X-Plex-Token=XXXX`. Utilise le token d'un compte **administrateur** du serveur.

## Ce que tu peux demander à Claude

- « Ajoute Frieren dans sonarr_anime et lance la recherche »
- « Qu'est-ce qui bloque dans la file de radarr_remux ? Supprime les releases en erreur et blackliste-les »
- « Quelles demandes Seerr sont en attente ? Approuve celles de Julie »
- « Mets cette affiche sur la saison 2 de The Bear : https://… »
- « Applique C:\Affiches\dune.png comme poster du film Dune dans Plex »
- « Liste les torrents à l'arrêt depuis plus d'une semaine avec un ratio supérieur à 2 »
- « Crée une invitation Wizarr valable 7 jours qui donne 30 jours d'accès »
- « Quels indexeurs Prowlarr sont en échec ? »

## Outils

| Domaine | Outils |
|---|---|
| Général | `stack_instances`, `stack_health`, `stack_raw_api` (n'importe quelle route d'API) |
| Sonarr et Radarr (communs) | `arr_config`, `arr_queue`, `arr_queue_remove`, `arr_calendar`, `arr_history`, `arr_wanted`, `arr_command`, `arr_release_search`, `arr_release_grab` |
| Sonarr | `sonarr_lookup`, `sonarr_list_series`, `sonarr_get_series`, `sonarr_add_series`, `sonarr_update_series`, `sonarr_delete_series`, `sonarr_episodes`, `sonarr_set_episodes_monitored`, `sonarr_search`, `sonarr_delete_episode_files` |
| Radarr | `radarr_lookup`, `radarr_list_movies`, `radarr_get_movie`, `radarr_add_movie`, `radarr_update_movie`, `radarr_delete_movie`, `radarr_search`, `radarr_delete_movie_file` |
| Prowlarr | `prowlarr_indexers`, `prowlarr_test_indexers`, `prowlarr_set_indexer_enabled`, `prowlarr_search`, `prowlarr_grab`, `prowlarr_applications`, `prowlarr_sync_apps` |
| qBittorrent | `qbit_list`, `qbit_torrent_details`, `qbit_add`, `qbit_action`, `qbit_delete`, `qbit_categories`, `qbit_set_category`, `qbit_tags`, `qbit_transfer`, `qbit_set_limits` |
| Plex | `plex_libraries`, `plex_scan_library`, `plex_search`, `plex_list_library`, `plex_get_item`, `plex_list_artwork`, `plex_set_artwork_from_url`, `plex_upload_artwork_file`, `plex_select_artwork`, `plex_lock_artwork`, `plex_refresh_item`, `plex_mark_watched`, `plex_sessions`, `plex_recently_added`, `plex_empty_trash`, `plex_delete_item` |
| Seerr | `seerr_search`, `seerr_requests`, `seerr_request_action`, `seerr_create_request`, `seerr_delete_request`, `seerr_media`, `seerr_delete_media`, `seerr_users`, `seerr_issues`, `seerr_issue_update` |
| Wizarr | `wizarr_users`, `wizarr_set_user_enabled`, `wizarr_extend_user`, `wizarr_set_user_expiry`, `wizarr_reset_password`, `wizarr_delete_user`, `wizarr_invitations`, `wizarr_create_invitation`, `wizarr_delete_invitation`, `wizarr_libraries_and_servers`, `wizarr_activity`, `wizarr_status` |

### Sécurité

- **Actions destructrices** : `*_delete_*`, `arr_queue_remove`, `qbit_delete`, `plex_empty_trash`, et `stack_raw_api` en DELETE.
  Sans `confirm=true`, elles ne font rien et renvoient un aperçu de ce qui serait supprimé.
- **`read_only: true`** sur une instance bloque toute écriture sur cette instance.
- Les clés restent sur ta machine. Le serveur ne contacte que les URL de `config.yaml`.

### Affiches Plex : comment ça marche

`plex_set_artwork_from_url` demande à Plex de télécharger l'image : le serveur Plex doit donc pouvoir joindre l'URL.
`plex_upload_artwork_file` envoie un fichier présent sur le PC qui exécute le MCP. Dans les deux cas, le champ
est **verrouillé** ensuite (`lock=true` par défaut), pour que Plex ne remette pas son affiche lors d'un rafraîchissement.
Ça fonctionne pour les films, les séries, les saisons, les épisodes (vignette) et les collections. `kind="art"` cible le fond d'écran.

### Ce qui n'a pas d'outil dédié (accessible via `stack_raw_api`)

Les outils couvrent l'usage courant. L'administration passe par `stack_raw_api` (n'importe quelle route d'API) :
- *arr : santé (`GET /health`), import manuel des téléchargements bloqués (`/manualimport`), blocklist, renommage,
  profils de qualité, formats personnalisés, clients de téléchargement, listes d'import, notifications, sauvegardes, logs ;
- Prowlarr : ajout ou modification d'indexeurs ; qBittorrent : préférences, RSS, priorité des fichiers ;
- Plex : correction de correspondance (match), édition des métadonnées, collections et playlists, arrêt d'un flux ;
  le partage du serveur avec des amis passe par plex.tv, qui n'est pas configuré ;
- Seerr : permissions et quotas des utilisateurs, paramètres.

### À vérifier sur ta version

- **Wizarr** : routes vérifiées sur la spec Swagger de Wizarr v2026.12.1 ; lectures testées en réel.
- **Seerr** : lectures testées en réel sur Seerr 3.5.2.

## Développement

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest        # tests hors ligne (services simulés)
```
