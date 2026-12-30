# SFTP Helper

[🇫🇷](https://github.com/warith-harchaoui/sftp-helper/blob/main/LISEZMOI.md) · [🇬🇧](https://github.com/warith-harchaoui/sftp-helper/blob/main/README.md)

[![CI](https://github.com/warith-harchaoui/sftp-helper/actions/workflows/ci.yml/badge.svg)](https://github.com/warith-harchaoui/sftp-helper/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/sftp-helper.svg)](https://pypi.org/project/sftp-helper/) [![License: BSD-3-Clause](https://img.shields.io/badge/License-BSD%203--Clause-blue.svg)](https://github.com/warith-harchaoui/sftp-helper/blob/main/LICENSE) [![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#)

`SFTP Helper` fait partie d'une collection de bibliothèques appelée `AI Helpers`, développée pour bâtir des applications d'intelligence artificielle.

Le SFTP — protocole de transfert de fichiers par SSH (_SSH File Transfer Protocol_) — déplace des fichiers vers puis depuis un serveur distant, par le même canal chiffré qu'utilise une connexion à distance en ligne de commande (SSH).

Laissez une [⭐️](https://github.com/warith-harchaoui/sftp-helper) sur GitHub si mon aide le mérite.

Aucun mot de passe n'est nécessaire si l'on préfère s'en passer : une paire de clés prouve qui vous êtes, de la même façon qu'une clé physique prouve qu'on a le droit d'entrer dans un bâtiment. Le serveur n'a besoin de connaître que la moitié publique de votre clé.

Un pipeline d'IA qui produit des fichiers — une vidéo rendue, un modèle entraîné, un lot de transcriptions — doit généralement les transmettre ailleurs sans qu'un humain clique dans un gestionnaire de fichiers. `sftp-helper` fait ce transfert depuis Python, avec les vérifications d'intégrité dont un script tournant sans surveillance a besoin alors qu'un humain muni d'une souris n'en a pas : transferts reprenables, hachage du contenu, écritures atomiques.

Cette boîte à outils nécessite :
  - un fichier `settings.yaml` pour les paramètres SFTP (ou JSON ou variables d'environnement ou `.env`)
  - que vous ayez préalablement ajouté la clé SSH de votre machine locale sur le serveur SFTP
  - le client OpenSSH `sftp` dans votre `PATH` (livré avec macOS, la plupart des distributions Linux puis Windows 10 1809+ / Server 2019+)

[🌍 AI Helpers](https://deraison.ai/ai-helpers)

[![logo](https://raw.githubusercontent.com/warith-harchaoui/sftp-helper/main/assets/logo.png)](https://deraison.ai/ai-helpers)

SFTP Helper est une bibliothèque Python de fonctions utilitaires pour dialoguer avec des serveurs SFTP via le client OpenSSH `sftp` du système. La vérification de la clé d'hôte est active par défaut : `~/.ssh/known_hosts` est consulté et les hôtes inconnus sont refusés.

## La promesse

**Distant par conception.** `sftp-helper` existe pour déplacer des données vers
et depuis un serveur *distant* : il n'est donc volontairement **pas**
local-first et ne fournit **aucune interface graphique**. Pour du stockage objet
cloud (S3 / GCS / Azure / MinIO) utilisez `bucket-helper` ; pour télécharger un
média depuis une URL utilisez `youtube-helper`.

**Éprouvé en production.** Dix-huit versions publiées sur PyPI, une intégration continue verte à chaque envoi — tests unitaires puis lint bloquent la fusion au même titre qu'un test qui échoue.

S'y ajoute une revue de sécurité dédiée (v3.2.1), qui a fermé une brèche d'injection de chemin dans le constructeur de commandes batch avant qu'elle n'atteigne un seul utilisateur.

Rien ici n'est promis sans preuve à l'appui : ces chiffres viennent directement de l'historique des versions sur PyPI puis du `CHANGELOG.md` du dépôt, pas d'un argument commercial.

## Documentation

[💻 Documentation](https://deraison.ai/ai-helpers/docs/sftp-helper-doc/)

[🗺️ Paysage](https://github.com/warith-harchaoui/sftp-helper/blob/main/PAYSAGE.md)

[📋 Exemples](https://github.com/warith-harchaoui/sftp-helper/blob/main/EXEMPLES.md)

## Fonctionnalités

- **Upload** d'un fichier local **ou d'un répertoire** vers le serveur.
  - **Destination.** Donnez une adresse `sftp://host/path` explicite. Omettez-la (fichier seul) pour obtenir un nom **haché sur le contenu** sous `sftp_destination_path` — des octets identiques se dédupliquent vers le même chemin.
  - **Un répertoire voyage en un seul flux.** Dès que le serveur accepte l'exécution, `upload_many` empaquette les fichiers en une archive tar unique qu'il expédie (un `put` plus une extraction `tar` distante), au lieu d'un aller-retour par fichier. Un serveur qui n'exécute aucune commande (Gandi Simple Hosting, un compte en `ForceCommand internal-sftp`) reçoit les fichiers sur une seule connexion partagée. Ils partent par lots de 50 fichiers ou 32 Mio au plus, chaque lot en deux appels `sftp`, plus un listage par répertoire. Un fichier isolé ne passe pas par l'archive.
  - **Options.** `overwrite=False` ignore les destinations déjà présentes avec la même taille (synchronisation incrémentale), `resume=False` abandonne un transfert partiel périmé au lieu de le continuer, `progress=False` masque la barre de progression.
  - **Vérification du contenu.** Avec `sha256=`, la bibliothèque calcule l'empreinte du fichier local avant l'envoi. Quand le serveur exécute des commandes, il calcule ensuite celle de la copie reçue (`sha256sum` ou `shasum -a 256`) avant qu'elle prenne son nom définitif. Sur un compte limité à SFTP, la vérification s'arrête à la taille, avec un avertissement.
  - **Les lots reprennent aussi.** Chaque archive d'`upload_many` et de `download_many` tire son nom des fichiers qu'elle contient. Après une coupure, l'appel suivant avec les mêmes fichiers continue l'archive partielle au lieu de la transférer de nouveau. Un téléchargement ne réutilise l'archive du serveur que si aucun fichier n'a changé depuis sa construction.
- **Download** d'un fichier **ou d'un répertoire** distant vers le disque (par
  défaut le nom de base distant pour un fichier seul), accéléré par archive
  comme l'envoi via `download_many`, avec les mêmes options `overwrite`/
  `resume`/`progress` plus `sha256=`. Un `.part` laissé par une version
  antérieure du fichier distant est jeté, pas continué.
- **Delete** d'un fichier distant, **idempotent** : supprimer un fichier absent
  réussit.
- **Vérifications d'existence** pour un **fichier** distant (`remote_file_exists`)
  et un **répertoire** distant (`remote_dir_exist`).
- **Lister un répertoire distant** (`list_dir`, `recursive` en option) ou
  lister avec taille/mtime par entrée en un seul passage (`list_dir_stat`) ;
  **stat d'un seul fichier distant** (`remote_stat`).
- **Création de répertoires distants** avec la sémantique `mkdir -p`
  (`make_remote_directory`) : chaque niveau intermédiaire manquant est créé.
- **Renommer des fichiers ou des répertoires distants** (`rename`, `rename_many`) :
  toutes les paires partent dans l'ordre, en un seul appel `sftp`. Le lot s'arrête
  au premier refus. Échanger un répertoire en ligne contre sa version préparée (`site`
  vers `site.bak`, puis `site.next` vers `site`) coûte une seule connexion ;
  `SFTPRenameError` donne les renommages faits avant le refus.
- **Helpers de chemin** : `normalize_path` (un seul `/` initial, pas de `/` final)
  et `strip_sftp_path` (retire un `sftp://user@hôte:port` de tête, jamais un
  nom d'hôte situé plus loin dans le chemin).
- **Context manager `remote_tempfile`** : réserve un chemin distant aléatoire
  unique (optionnellement sous un sous-dossier, optionnellement avec une
  extension) **supprimé automatiquement à la sortie du bloc**, même si une
  exception se propage ; retourne à la fois l'adresse `sftp://` et son URL HTTPS
  publique.
- **Chargeur d'identifiants** (`credentials`) résolvant JSON / YAML / dossier /
  variables d'environnement `SFTP_*` / `.env`, avec une vue masquée
  `show-credentials`.
- **Vérification stricte de la clé d'hôte, toujours active** : OpenSSH
  `StrictHostKeyChecking=yes`, sans échappatoire ; faites confiance à une clé
  supplémentaire via l'identifiant optionnel `sftp_known_hosts`.
- **Quatre surfaces, un seul comportement** : bibliothèque Python, CLI click
  (`sftp-helper`), surface HTTP FastAPI puis outils MCP montés sur cette même
  app (`sftp-helper-mcp`).
  Voir la [section multi-surface](#exposition-multi-surface).
- Catalogue de déclencheurs dans [`TRIGGERS.md`](https://github.com/warith-harchaoui/sftp-helper/blob/main/TRIGGERS.md).

## Comment ça marche

![Comment sftp-helper fonctionne : le client OpenSSH du système, emballé pour qu'un dossier ne coûte pas mille allers-retours](https://raw.githubusercontent.com/warith-harchaoui/sftp-helper/main/assets/diagrams/comment-ca-marche.png)

## Installation

**Prérequis** : **Python 3.10 ou plus récent** et **git**, multiplateforme :

- 🍎 **macOS** ([Homebrew](https://brew.sh)) : `brew install python git`
- 🐧 **Ubuntu/Debian** : `sudo apt update && sudo apt install -y python3 python3-pip git`
- 🪟 **Windows** (PowerShell) : `winget install Python.Python.3.12 Git.Git`

On recommande de travailler dans un environnement Python. Si vous ne savez pas en créer un, voir [🥸 Conseils techniques](https://deraison.ai/4ml/#install).

### Depuis PyPI (recommandé)

```bash
# Utilitaires SFTP de base (bibliothèque + CLI click)
pip install sftp-helper

# Surfaces optionnelles
pip install "sftp-helper[api]"       # surface HTTP FastAPI
pip install "sftp-helper[mcp]"       # outils MCP sur la même app (inclut [api])
```

### Depuis les sources (sans PyPI)

```bash
git clone https://github.com/warith-harchaoui/sftp-helper.git
cd sftp-helper
pip install -e .

# Surfaces optionnelles
pip install -e ".[api]"
pip install -e ".[mcp]"
```

## Écrire votre fichier de configuration

Un template prêt à remplir, commenté, est committé dans [`settings.yaml.example`](https://github.com/warith-harchaoui/sftp-helper/blob/main/settings.yaml.example). Copiez-le en `settings.yaml` et éditez-le sur place : le vrai `settings.yaml` est gitignored, donc pas de secret committé par accident.

```bash
cp settings.yaml.example settings.yaml
# puis éditez settings.yaml avec vos identifiants
```

Vous pouvez aussi fournir un fichier JSON, des variables d'environnement ou un fichier `.env` : `sftp-helper` essaie dans cet ordre via `os_helper.get_config`.

Seuls **trois** champs sont requis : `sftp_host`, `sftp_login`, `sftp_https`.
Authentifiez-vous par **clé SSH** (recommandé : sans mot de passe) en pointant
`sftp_key` vers votre clé **publique** (`~/.ssh/id_ed25519.pub`) ; OpenSSH
laisse votre agent SSH / jeton matériel réaliser la signature, donc aucune
matière de clé privée n'est jamais nommée dans ce fichier. Vous pouvez aussi charger
votre clé dans l'agent SSH et laisser `sftp_key` vide.
`sftp_destination_path` est optionnel et vaut par défaut la racine du serveur `/`.

_YAML_ (`settings.yaml`)
```yaml
sftp_host: "<sftp_host>"
sftp_login: "<sftp_login>"
sftp_https: "<sftp_https>"
sftp_key: "~/.ssh/id_ed25519.pub" # clé publique optionnelle ; vide -> agent SSH + clés par défaut
# sftp_passwd: "<sftp_passwd>"    # repli optionnel (nécessite `sshpass`)
# sftp_destination_path: "/base"  # optionnel ; vide -> racine "/"
# sftp_port: "2022"               # optionnel ; défaut 22
```
ou

_JSON_
```json
{
    "sftp_host": "<sftp_host>",
    "sftp_login": "<sftp_login>",
    "sftp_https": "<sftp_https>",
    "sftp_key": "~/.ssh/id_ed25519.pub"
}
```
ou

_VARIABLES D'ENVIRONNEMENT_
```bash
SFTP_HOST="<sftp_host>" \
SFTP_LOGIN="<sftp_login>" \
SFTP_HTTPS="<sftp_https>" \
SFTP_KEY="~/.ssh/id_ed25519.pub" \
python <votre_script_python>
```
ou

_.env_
```
SFTP_HOST                = <sftp_host>
SFTP_LOGIN               = <sftp_login>
SFTP_HTTPS               = <sftp_https>
SFTP_KEY                 = ~/.ssh/id_ed25519.pub
```

Où trouver ces informations (dans votre outil FTP préféré, le mien c'est FileZilla) :
  + `<sftp_host>` : l'hôte du serveur, type `sftp.example.com`
  + `<sftp_login>` : votre identifiant
  + `<sftp_https>` : l'URL web correspondant à `sftp_destination_path`
  + `sftp_key` : pointe vers la moitié **publique** de la clé que vous utilisez
    déjà pour `ssh`/`sftp` sur ce serveur (cette même clé publique doit être
    installée dans `authorized_keys` du serveur et la clé privée chargée dans
    votre agent SSH) ; ou laissez vide et reposez-vous sur votre agent SSH.
    Uniquement si vous n'utilisez pas d'agent, pointez plutôt vers la clé privée
    (`~/.ssh/id_ed25519`)
  + `<votre_script_python>` : votre script Python :)

### Pas encore de clé SSH ?

La commande `ssh-keygen` est identique sur tous les OS : elle écrit la clé
privée dans `~/.ssh/id_ed25519` et la clé publique dans `~/.ssh/id_ed25519.pub` :

```bash
ssh-keygen -t ed25519 -C "vous@example.com"
```

Chargez la clé **privée** dans votre agent SSH pour que la clé publique puisse
signer, puis installez la clé **publique** sur le serveur :

```bash
# Charger la clé privée dans l'agent
ssh-add --apple-use-keychain ~/.ssh/id_ed25519          # macOS
eval "$(ssh-agent -s)" && ssh-add ~/.ssh/id_ed25519     # Ubuntu / Linux
Start-Service ssh-agent; ssh-add $HOME\.ssh\id_ed25519  # Windows (PowerShell)

# Installer la clé publique sur le serveur (~/.ssh/authorized_keys)
ssh-copy-id -i ~/.ssh/id_ed25519.pub votre-login@sftp.example.com   # macOS / Ubuntu
type $HOME\.ssh\id_ed25519.pub | ssh votre-login@sftp.example.com "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"  # Windows
```

## Prise en main rapide

Pour le catalogue complet des recettes (envois, téléchargements, vérifications
d'existence, création récursive de répertoires, fichiers distants temporaires à
nettoyage automatique, vérification stricte de la clé d'hôte), voir
[📋 EXEMPLES.md](https://github.com/warith-harchaoui/sftp-helper/blob/main/EXEMPLES.md).

Voici un exemple d'utilisation de SFTP Helper (**ne fonctionnera pas sans un `path/to/settings.yaml` valide**) :

```python
import posixpath

import os_helper as osh
import sftp_helper as sftph

# Écrire un petit fichier texte
local_file = "example.txt"
with open(local_file, "wt") as f:
    f.write("Un petit exemple de texte")

# Charger les identifiants depuis JSON / YAML ou repli sur .env / variables d'environnement.
cred = sftph.credentials("path/to/settings.yaml")

# posixpath, pas « + "/" + » : avec la racine "/" par défaut, ce dernier donnait "//example.txt"
remote_file = posixpath.join(cred["sftp_destination_path"], local_file)
url = cred["sftp_https"].rstrip("/") + "/" + local_file

# upload() lève une exception en cas d'échec et retourne l'adresse distante écrite en cas de succès.
sftph.upload(local_file, cred, remote_file)
print(f"Uploadé {local_file} vers {remote_file}")
# Uploadé example.txt vers /remote/base/path/example.txt

assert osh.is_working_url(url), f"URL inaccessible : {url}"
print(f"URL en ligne : {url}")
# URL en ligne : https://files.example.com/example.txt
```

## Fichiers distants temporaires

Si vous avez besoin d'un chemin distant unique nettoyé automatiquement, utilisez le context manager `remote_tempfile` :

```python
import sftp_helper as sftph
import os_helper as osh

credentials = sftph.credentials("path/to/settings.yaml")

with sftph.remote_tempfile(credentials, ext="txt") as (sftp_address, url):
    sftph.upload("local.txt", credentials, sftp_address)
    assert osh.is_working_url(url)
# À la sortie, le fichier distant est supprimé.
```

## Vérification de la clé d'hôte

La clé d'hôte d'un serveur, c'est ce qui permet à votre machine de le reconnaître. À la première connexion, OpenSSH enregistre cette clé dans `~/.ssh/known_hosts` ; chaque connexion suivante vérifie qu'elle correspond toujours.

Sans cette vérification, quelqu'un capable d'intercepter votre trafic réseau pourrait se faire passer pour le serveur puis lire tout ce que vous envoyez comme ce que vous recevez. La vérification fait échouer cette attaque bruyamment, au lieu de la laisser réussir en silence.

`sftp_helper` ne désactive jamais la vérification de la clé d'hôte. Chaque appel `sftp` passe `StrictHostKeyChecking=yes`, puis `~/.ssh/known_hosts` est consulté automatiquement, si bien qu'un hôte dont la clé n'a pas déjà été acceptée est refusé. Pour faire confiance à un serveur dont la clé n'est pas à l'emplacement par défaut, pointez sur un fichier `known_hosts` additionnel via l'identifiant optionnel `sftp_known_hosts`.

## Quand une connexion se bloque

Deux pannes différentes demandent deux bornes différentes, qu'OpenSSH ne
confond pas :

- **Un hôte qui ne répond jamais** est borné par `ConnectTimeout=30`, qui couvre
  la connexion TCP puis la poignée de main.
- **Une session qui s'établit puis se tait** est bornée par
  `ServerAliveInterval=15` avec `ServerAliveCountMax=4`. OpenSSH documente
  `ConnectTimeout` comme s'appliquant uniquement « when connecting to the SSH
  server » : sans les keepalives, un transfert qui se bloque après une poignée
  de main réussie est attendu indéfiniment — aucun délai de lecture n'existe.
  15 × 4 signifie qu'une session morte échoue en une minute environ.

Les deux sont passées à chaque invocation de `ssh` puis de `sftp`. Pour les
ajuster ou les désactiver :

```bash
export SFTP_HELPER_SERVER_ALIVE_INTERVAL=30   # secondes ; 0 désactive les keepalives
export SFTP_HELPER_SERVER_ALIVE_COUNT_MAX=4   # sondes sans réponse avant abandon
```

Cela compte davantage ici que dans un client ponctuel, car le multiplexage de
connexion est actif (`ControlMaster=auto`) : une connexion maîtresse coincée ne
bloque pas seulement son propre transfert — tout appel ultérieur de la série
s'attache à la même socket de contrôle puis se bloque avec elle.

## Compression

Chaque appel `ssh` ou `sftp` de sftp-helper passe `-o Compression=yes`. OpenSSH compresse alors toute la session avec zlib, dans les deux sens, si le serveur propose `zlib@openssh.com`. Le SFTP de Gandi le propose mais n'exécute pas de commande : un envoi vers Gandi ne reçoit donc pas d'autre compression.

Le gain dépend des fichiers. Le HTML, le JSON, le SVG, le CSS ou le code source tombent à un tiers environ de leur taille. Les PDF, JPEG, PNG, vidéos ou fichiers zip sont déjà compressés : ils n'y gagnent presque rien, pour un coût en calcul côté client. Sur un réseau local rapide, zlib devient lui-même le goulot. On l'y coupe.

```bash
export SFTP_HELPER_COMPRESSION=no   # ou 0, false, off ; toute autre valeur la garde
```

Avec le multiplexage, la connexion maîtresse négocie la compression une fois pour les appels qui s'y attachent. Une connexion maîtresse ouverte avant le changement de variable garde son réglage jusqu'à sa fermeture, dix minutes au plus après son dernier appel.

Les archives d'`upload_many` ou de `download_many` suivent le même interrupteur. Sous compression SSH, l'archive tar part brute, car des octets déjà passés par gzip repasseraient par zlib sans rien gagner. Sans elle, l'archive reste brute ou passe par gzip au niveau 1 ou 6, selon le choix qui coûte le moins de temps « compresser puis envoyer » au débit mesuré sur les transferts précédents vers le même hôte.

## Quand une connexion est refusée

Chaque appel `ssh` ou `sftp` part avec `-v`. sftp-helper garde la trace d'OpenSSH hors de la sortie d'erreur que lisent les appelants. Quand une connexion échoue, l'erreur cite les étapes de l'authentification et nomme le cas :

- le mot de passe est arrivé au serveur, qui l’a refusé : soit un mot de passe faux, soit un compte bloqué par le serveur ;
- OpenSSH est arrivé à l'étape du mot de passe sans rien envoyer : sshpass n'a pas répondu à l'invite ;
- le serveur n'a proposé aucune méthode que ce client sache employer ;
- le serveur a fermé la connexion avant de demander un mot de passe.

La trace vient de l'appel qui a échoué. Un hôte qui refuse les connexions ne reçoit aucun appel de plus pour expliquer le refus.

```bash
export SFTP_HELPER_SSH_TRACE=no   # ou 0, false, off ; toute autre valeur la garde
```

## Exposition multi-surface

`sftp-helper` n'est pas qu'une bibliothèque : les mêmes fonctions sont
exposées comme CLI, comme surface HTTP FastAPI et comme outils MCP :

```bash
# Bibliothèque Python (par défaut)
import sftp_helper as sftph

# la CLI (installée automatiquement)
sftp-helper upload      --config settings.yaml --input local.txt --remote /uploads/local.txt
sftp-helper upload      --config settings.yaml --input ./local_dir --remote /uploads/dir
sftp-helper download    --config settings.yaml --remote /uploads/local.txt --output out.txt
sftp-helper exists      --config settings.yaml --remote /uploads/local.txt --json   # {"ok", "data", "error"}
sftp-helper list        --config settings.yaml --remote /uploads --recursive
sftp-helper remote-stat --config settings.yaml --remote /uploads/local.txt
sftp-helper mkdir       --config settings.yaml --remote /uploads/a/b/c

# Surface HTTP FastAPI (extra [api] nécessaire)
pip install "sftp-helper[api]"
SFTP_HELPER_CONFIG=./settings.yaml uvicorn sftp_helper.api:app --port 8000
# → docs OpenAPI sur http://localhost:8000/docs

# Outils MCP pour tout hôte agentique compatible (extra [mcp] nécessaire),
# la même app avec un endpoint /mcp en plus
pip install "sftp-helper[mcp]"
SFTP_HELPER_CONFIG=./settings.yaml sftp-helper-mcp
```

Image Docker (HTTP + MCP sur le port 8000) :

```bash
docker build -t sftp-helper .
docker run --rm -p 8000:8000 \
  -v $PWD/settings.yaml:/app/settings.yaml:ro \
  -e SFTP_HELPER_CONFIG=/app/settings.yaml \
  sftp-helper
```

Un conteneur n'hérite ni de votre agent SSH ni de votre `~/.ssh/known_hosts` :
la connexion par clé comme la vérification de la clé d'hôte exigent de les y
monter. [`docker-compose.yml`](https://github.com/warith-harchaoui/sftp-helper/blob/main/docker-compose.yml)
fait les deux en expliquant chaque étape dans ses commentaires
(`docker compose up --build`).

Voir [`TRIGGERS.md`](https://github.com/warith-harchaoui/sftp-helper/blob/main/TRIGGERS.md) pour le catalogue exhaustif des formulations,
commandes et fonctions qui l'invoquent (et des cas où préférer `bucket-helper` /
`youtube-helper`).

Il n'y a **aucune interface graphique**. Un *plan de conception* de tableau de
bord (dashboard pipeline, panneau de santé du stockage, flux de transferts live)
vit dans [GUI.md](https://github.com/warith-harchaoui/sftp-helper/blob/main/GUI.md), mais aucun code de ce type n'est livré aujourd'hui.

### En tant que skill d'agent

`skills/sftp-helper/` empaquette sftp-helper comme **skill Claude** *et* skill
**OpenCode**, pour qu'un agent puisse s'en saisir à votre place. Voir
[`skills/README.md`](https://github.com/warith-harchaoui/sftp-helper/blob/main/skills/README.md) pour l'installer (liens
symboliques vers `~/.claude/skills/` et `~/.opencode/skills/`) et
[`TRIGGERS.md`](https://github.com/warith-harchaoui/sftp-helper/blob/main/TRIGGERS.md) pour le catalogue exhaustif des
déclencheurs — `scripts/check_triggers.py` maintient la description du skill
alignée dessus ; la suite de tests échoue si une capacité cesse d'être
nommée.

## Auteur

 - [Warith HARCHAOUI](https://linkedin.com/in/warith-harchaoui)

## Remerciements

Remerciements chaleureux à [Mohamed Chelali](https://mchelali.github.io) et [Bachir Zerroug](https://www.linkedin.com/in/bachirzerroug) pour nos échanges fructueux.

## Licence

Ce projet est distribué sous licence BSD-3-Clause ; voir le fichier [LICENSE](https://github.com/warith-harchaoui/sftp-helper/blob/main/LICENSE) pour les détails.
