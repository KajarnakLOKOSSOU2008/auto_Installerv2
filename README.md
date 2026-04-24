# ⚡ Auto-Installer

> Colle un lien GitHub/GitLab/Hugging Face — le système installe tout automatiquement sur ta machine, sans que tu tapes une seule commande.

---

## Architecture

```
┌─────────────────┐         ┌─────────────────┐         ┌─────────────────┐
│   Navigateur    │◄────────│  Backend FastAPI │◄────────│  Agent Local    │
│  (frontend)     │ WebSocket│  (serveur)      │ WebSocket│  (ta machine)   │
│                 │─────────►│                 │─────────►│                 │
│ • Coller URL    │         │ • Analyse repo   │         │ • Exécute cmds  │
│ • Voir étapes   │         │ • Détecte stack  │         │ • Stream output │
│ • Confirmer     │         │ • Génère plan    │         │ • Gère erreurs  │
│ • Terminal live │         │ • Relay WS       │         │                 │
└─────────────────┘         └─────────────────┘         └─────────────────┘
```

## Démarrage rapide

### 1. Lance le serveur backend

```bash
cd auto-installer
chmod +x start.sh
./start.sh
```

Ou manuellement :
```bash
cd backend
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### 2. Ouvre le frontend

Ouvre `frontend/index.html` dans ton navigateur, ou :
```bash
python3 -m http.server 3000 --directory frontend
# → http://localhost:3000
```

### 3. Lance l'agent local sur ta machine

```bash
cd agent
pip install -r requirements.txt

# Lance l'agent (remplace SESSION_ID par celui affiché dans l'interface)
python agent.py --server http://localhost:8000 --session SESSION_ID
```

### 4. Installe un repo

1. Colle un lien GitHub/GitLab/Hugging Face dans l'interface
2. Choisis ton OS
3. Clique **Analyser** — le backend analyse le repo et génère le plan
4. Clique **Lancer l'installation** — l'agent exécute tout sur ta machine
5. Regarde le terminal en temps réel

---

## Plateformes supportées

| Plateforme | Support |
|------------|---------|
| GitHub | ✅ Complet (README, requirements, package.json, etc.) |
| GitLab | ✅ Via API publique |
| Hugging Face | ✅ Models & Datasets |

## Stacks détectées

| Langage | Package Manager | Env |
|---------|----------------|-----|
| Python | pip | venv ou conda |
| JavaScript/TypeScript | npm, yarn, pnpm | — |
| Rust | cargo | — |
| Go | go modules | — |
| Ruby | bundler | — |

## Structure des fichiers

```
auto-installer/
├── backend/
│   ├── main.py          # FastAPI server (analyse + WebSocket relay)
│   ├── requirements.txt
│   └── Dockerfile
├── agent/
│   ├── agent.py         # Agent local Python
│   └── requirements.txt
├── frontend/
│   └── index.html       # Interface web complète
├── docker-compose.yml
├── start.sh
└── README.md
```

## Variables d'environnement

| Variable | Description | Défaut |
|----------|-------------|--------|
| `GITHUB_TOKEN` | Token GitHub pour augmenter les rate limits | — |

## Docker

```bash
GITHUB_TOKEN=ghp_xxx docker-compose up
```

---

## Fonctionnement détaillé

### Analyse du dépôt (backend)
1. Parse l'URL → plateforme, owner, repo
2. Appelle l'API GitHub/GitLab/HuggingFace
3. Récupère les fichiers clés (README, requirements.txt, package.json, etc.)
4. Détecte la stack technique
5. Génère un plan JSON ordonné avec les commandes exactes par OS

### Exécution (agent local)
1. Se connecte au backend via WebSocket (avec reconnnexion automatique)
2. Reçoit le plan JSON
3. Exécute chaque commande dans un sous-processus
4. Stream chaque ligne de sortie vers le backend
5. Demande confirmation pour les actions avec sudo
6. Gère les erreurs et demande à l'utilisateur de continuer ou annuler

### Communication temps réel
- `browser ←→ backend ←→ agent` via deux WebSockets
- Le backend agit comme relay entre le navigateur et l'agent
- Messages typés : `log`, `output`, `step_status`, `confirm_required`, `installation_complete`
