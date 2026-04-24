"""
Auto-Installer Backend — FastAPI server
Analyzes repos, plans installations, relays commands to local agent
"""

import asyncio
import json
import re
import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
import os

app = FastAPI(title="Auto-Installer API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Store active agent connections: session_id -> WebSocket
agent_connections: dict[str, WebSocket] = {}
# Store active browser connections: session_id -> WebSocket
browser_connections: dict[str, WebSocket] = {}
# Store pending results: session_id -> list of messages
pending_messages: dict[str, list] = {}


# ─── Models ──────────────────────────────────────────────────────────────────

class AnalyzeRequest(BaseModel):
    url: str
    os_type: str  # linux | macos | windows


class InstallRequest(BaseModel):
    session_id: str
    url: str
    os_type: str
    plan: dict


# ─── Repo Parsing ─────────────────────────────────────────────────────────────

def parse_repo_url(url: str) -> dict:
    """Extract platform, owner, repo from URL."""
    url = url.strip().rstrip("/")
    
    # GitHub
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", url)
    if m:
        return {"platform": "github", "owner": m.group(1), "repo": m.group(2), "url": url}
    
    # GitLab
    m = re.match(r"https?://gitlab\.com/([^/]+)/([^/]+?)(?:\.git)?$", url)
    if m:
        return {"platform": "gitlab", "owner": m.group(1), "repo": m.group(2), "url": url}
    
    # Hugging Face
    m = re.match(r"https?://huggingface\.co/([^/]+)/([^/]+)$", url)
    if m:
        return {"platform": "huggingface", "owner": m.group(1), "repo": m.group(2), "url": url}
    
    raise ValueError(f"Unrecognized URL format: {url}")


async def fetch_github_files(owner: str, repo: str) -> dict:
    """Fetch key files from GitHub API."""
    headers = {"Accept": "application/vnd.github.v3+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"token {token}"
    
    async with httpx.AsyncClient(timeout=15) as client:
        # Get repo info
        r = await client.get(f"https://api.github.com/repos/{owner}/{repo}", headers=headers)
        repo_info = r.json() if r.status_code == 200 else {}
        
        # Get root tree
        r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/git/trees/HEAD", headers=headers)
        tree = r.json() if r.status_code == 200 else {}
        
        files = {f["path"]: True for f in tree.get("tree", [])}
        
        # Fetch key files content
        key_files = ["README.md", "README.rst", "requirements.txt", "setup.py", 
                     "setup.cfg", "pyproject.toml", "package.json", "Cargo.toml",
                     "go.mod", "Makefile", "install.sh", "INSTALL.md", "Dockerfile",
                     "docker-compose.yml", "environment.yml", "conda_requirements.txt"]
        
        contents = {}
        for fname in key_files:
            if fname in files or fname.lower() in [f.lower() for f in files]:
                r = await client.get(
                    f"https://api.github.com/repos/{owner}/{repo}/contents/{fname}",
                    headers=headers
                )
                if r.status_code == 200:
                    data = r.json()
                    if data.get("encoding") == "base64":
                        import base64
                        try:
                            contents[fname] = base64.b64decode(data["content"]).decode("utf-8", errors="replace")[:3000]
                        except:
                            pass
        
        return {"repo_info": repo_info, "files": list(files.keys()), "contents": contents}


async def fetch_huggingface_info(owner: str, repo: str) -> dict:
    """Fetch info from Hugging Face API."""
    async with httpx.AsyncClient(timeout=15) as client:
        # Try model API
        r = await client.get(f"https://huggingface.co/api/models/{owner}/{repo}")
        if r.status_code == 200:
            info = r.json()
            return {"platform": "huggingface", "type": "model", "info": info}
        
        # Try dataset API
        r = await client.get(f"https://huggingface.co/api/datasets/{owner}/{repo}")
        if r.status_code == 200:
            info = r.json()
            return {"platform": "huggingface", "type": "dataset", "info": info}
        
        return {"platform": "huggingface", "type": "unknown"}


# ─── Stack Detection & Plan Generation ───────────────────────────────────────

def detect_stack(files: list, contents: dict) -> dict:
    """Detect tech stack from files."""
    stack = {
        "language": None,
        "package_manager": None,
        "frameworks": [],
        "has_docker": False,
        "has_conda": False,
        "has_makefile": False,
        "install_script": None,
    }
    
    files_lower = [f.lower() for f in files]
    
    # Language detection
    if "requirements.txt" in files or "setup.py" in files or "pyproject.toml" in files or "setup.cfg" in files:
        stack["language"] = "python"
        stack["package_manager"] = "pip"
    elif "package.json" in files:
        stack["language"] = "javascript"
        stack["package_manager"] = "npm"
        if "yarn.lock" in files:
            stack["package_manager"] = "yarn"
        elif "pnpm-lock.yaml" in files:
            stack["package_manager"] = "pnpm"
    elif "cargo.toml" in files_lower:
        stack["language"] = "rust"
        stack["package_manager"] = "cargo"
    elif "go.mod" in files:
        stack["language"] = "go"
        stack["package_manager"] = "go"
    elif any(f.endswith(".gemspec") or f == "Gemfile" for f in files):
        stack["language"] = "ruby"
        stack["package_manager"] = "bundler"
    
    # Special configs
    if "environment.yml" in files or "conda_requirements.txt" in files:
        stack["has_conda"] = True
    if "Dockerfile" in files or "docker-compose.yml" in files:
        stack["has_docker"] = True
    if "Makefile" in files:
        stack["has_makefile"] = True
    if "install.sh" in files:
        stack["install_script"] = "install.sh"
    
    # Framework detection from package.json
    if "package.json" in contents:
        pkg = contents["package.json"]
        if "react" in pkg:
            stack["frameworks"].append("react")
        if "vue" in pkg:
            stack["frameworks"].append("vue")
        if "next" in pkg:
            stack["frameworks"].append("nextjs")
        if "express" in pkg:
            stack["frameworks"].append("express")
    
    # Python frameworks
    if "requirements.txt" in contents:
        req = contents["requirements.txt"].lower()
        for fw in ["django", "flask", "fastapi", "pytorch", "tensorflow", "transformers"]:
            if fw in req:
                stack["frameworks"].append(fw)
    
    return stack


def generate_install_plan(parsed: dict, stack: dict, contents: dict, os_type: str) -> list:
    """Generate ordered list of installation steps."""
    steps = []
    repo_name = parsed.get("repo", "repo")
    clone_url = parsed.get("url", "")
    if parsed.get("platform") == "github":
        clone_url = f"https://github.com/{parsed['owner']}/{parsed['repo']}.git"
    elif parsed.get("platform") == "gitlab":
        clone_url = f"https://gitlab.com/{parsed['owner']}/{parsed['repo']}.git"
    elif parsed.get("platform") == "huggingface":
        clone_url = f"https://huggingface.co/{parsed['owner']}/{parsed['repo']}"
    
    # Step 1: System dependencies check
    steps.append({
        "id": "check_deps",
        "title": "Vérification des dépendances système",
        "type": "check",
        "commands": {
            "linux": "git --version && python3 --version 2>/dev/null || python --version 2>/dev/null; node --version 2>/dev/null; echo 'Check done'",
            "macos": "git --version && python3 --version 2>/dev/null; node --version 2>/dev/null; echo 'Check done'",
            "windows": "git --version && python --version 2>NUL; node --version 2>NUL; echo Check done"
        },
        "requires_sudo": False,
        "critical": False
    })
    
    # Step 2: Install system packages if needed
    if stack["language"] == "python":
        if os_type == "linux":
            steps.append({
                "id": "install_python",
                "title": "Installation de Python & pip",
                "type": "system",
                "commands": {
                    "linux": "which python3 && which pip3 || (sudo apt-get update -y && sudo apt-get install -y python3 python3-pip python3-venv)",
                    "macos": "which python3 || brew install python3",
                    "windows": "python --version || echo 'Please install Python from python.org'"
                },
                "requires_sudo": True,
                "critical": True
            })
    
    if stack["language"] == "javascript":
        steps.append({
            "id": "install_node",
            "title": "Vérification Node.js",
            "type": "system",
            "commands": {
                "linux": "node --version || (curl -fsSL https://deb.nodesource.com/setup_lts.x | sudo -E bash - && sudo apt-get install -y nodejs)",
                "macos": "node --version || brew install node",
                "windows": "node --version || echo 'Please install Node.js from nodejs.org'"
            },
            "requires_sudo": True,
            "critical": True
        })
    
    # Step 3: Clone repo
    steps.append({
        "id": "clone",
        "title": f"Clonage du dépôt",
        "type": "git",
        "commands": {
            "linux": f"git clone {clone_url} {repo_name} && cd {repo_name}",
            "macos": f"git clone {clone_url} {repo_name} && cd {repo_name}",
            "windows": f"git clone {clone_url} {repo_name} && cd {repo_name}"
        },
        "requires_sudo": False,
        "critical": True
    })
    
    # Step 4: Virtual env / conda
    if stack["has_conda"] and stack["language"] == "python":
        steps.append({
            "id": "conda_env",
            "title": "Création environnement Conda",
            "type": "env",
            "commands": {
                "linux": f"cd {repo_name} && conda env create -f environment.yml",
                "macos": f"cd {repo_name} && conda env create -f environment.yml",
                "windows": f"cd {repo_name} && conda env create -f environment.yml"
            },
            "requires_sudo": False,
            "critical": True
        })
    elif stack["language"] == "python":
        steps.append({
            "id": "venv",
            "title": "Création environnement virtuel Python",
            "type": "env",
            "commands": {
                "linux": f"cd {repo_name} && python3 -m venv .venv && source .venv/bin/activate",
                "macos": f"cd {repo_name} && python3 -m venv .venv && source .venv/bin/activate",
                "windows": f"cd {repo_name} && python -m venv .venv && .venv\\Scripts\\activate"
            },
            "requires_sudo": False,
            "critical": True
        })
    
    # Step 5: Install dependencies
    if stack["language"] == "python":
        if "requirements.txt" in contents or "requirements.txt" in [f.lower() for f in contents]:
            steps.append({
                "id": "pip_install",
                "title": "Installation des dépendances Python",
                "type": "dependencies",
                "commands": {
                    "linux": f"cd {repo_name} && source .venv/bin/activate && pip install -r requirements.txt",
                    "macos": f"cd {repo_name} && source .venv/bin/activate && pip install -r requirements.txt",
                    "windows": f"cd {repo_name} && .venv\\Scripts\\activate && pip install -r requirements.txt"
                },
                "requires_sudo": False,
                "critical": True
            })
        if "setup.py" in contents or "pyproject.toml" in contents:
            steps.append({
                "id": "pip_install_pkg",
                "title": "Installation du package Python",
                "type": "dependencies",
                "commands": {
                    "linux": f"cd {repo_name} && source .venv/bin/activate && pip install -e .",
                    "macos": f"cd {repo_name} && source .venv/bin/activate && pip install -e .",
                    "windows": f"cd {repo_name} && .venv\\Scripts\\activate && pip install -e ."
                },
                "requires_sudo": False,
                "critical": True
            })
    
    elif stack["language"] == "javascript":
        pm = stack["package_manager"]
        steps.append({
            "id": "npm_install",
            "title": f"Installation des dépendances ({pm})",
            "type": "dependencies",
            "commands": {
                "linux": f"cd {repo_name} && {pm} install",
                "macos": f"cd {repo_name} && {pm} install",
                "windows": f"cd {repo_name} && {pm} install"
            },
            "requires_sudo": False,
            "critical": True
        })
        # Build step if needed
        if any(fw in stack["frameworks"] for fw in ["react", "vue", "nextjs"]):
            steps.append({
                "id": "build",
                "title": "Build du projet",
                "type": "build",
                "commands": {
                    "linux": f"cd {repo_name} && {pm} run build",
                    "macos": f"cd {repo_name} && {pm} run build",
                    "windows": f"cd {repo_name} && {pm} run build"
                },
                "requires_sudo": False,
                "critical": False
            })
    
    elif stack["language"] == "rust":
        steps.append({
            "id": "cargo_build",
            "title": "Compilation Rust (cargo build)",
            "type": "build",
            "commands": {
                "linux": f"cd {repo_name} && cargo build --release",
                "macos": f"cd {repo_name} && cargo build --release",
                "windows": f"cd {repo_name} && cargo build --release"
            },
            "requires_sudo": False,
            "critical": True
        })
    
    elif stack["language"] == "go":
        steps.append({
            "id": "go_build",
            "title": "Compilation Go",
            "type": "build",
            "commands": {
                "linux": f"cd {repo_name} && go mod tidy && go build ./...",
                "macos": f"cd {repo_name} && go mod tidy && go build ./...",
                "windows": f"cd {repo_name} && go mod tidy && go build ./..."
            },
            "requires_sudo": False,
            "critical": True
        })
    
    # Custom install script
    if stack["install_script"]:
        steps.append({
            "id": "install_script",
            "title": "Exécution du script d'installation",
            "type": "script",
            "commands": {
                "linux": f"cd {repo_name} && chmod +x install.sh && ./install.sh",
                "macos": f"cd {repo_name} && chmod +x install.sh && ./install.sh",
                "windows": f"cd {repo_name} && bash install.sh"
            },
            "requires_sudo": False,
            "critical": False
        })
    
    # Makefile install
    if stack["has_makefile"]:
        steps.append({
            "id": "make_install",
            "title": "Installation via Makefile",
            "type": "build",
            "commands": {
                "linux": f"cd {repo_name} && make install",
                "macos": f"cd {repo_name} && make install",
                "windows": f"cd {repo_name} && make install"
            },
            "requires_sudo": False,
            "critical": False
        })
    
    # Final verification
    steps.append({
        "id": "verify",
        "title": "Vérification de l'installation",
        "type": "verify",
        "commands": {
            "linux": f"ls -la {repo_name}/ && echo 'Installation terminée avec succès ✓'",
            "macos": f"ls -la {repo_name}/ && echo 'Installation terminée avec succès ✓'",
            "windows": f"dir {repo_name} && echo Installation terminee avec succes"
        },
        "requires_sudo": False,
        "critical": False
    })
    
    return steps


# ─── API Endpoints ────────────────────────────────────────────────────────────

@app.post("/api/analyze")
async def analyze_repo(req: AnalyzeRequest):
    """Analyze a repository and return installation plan."""
    try:
        parsed = parse_repo_url(req.url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    
    try:
        if parsed["platform"] == "github":
            data = await fetch_github_files(parsed["owner"], parsed["repo"])
            files = data.get("files", [])
            contents = data.get("contents", {})
            repo_info = data.get("repo_info", {})
        elif parsed["platform"] == "gitlab":
            # GitLab: use their API
            async with httpx.AsyncClient(timeout=15) as client:
                slug = f"{parsed['owner']}%2F{parsed['repo']}"
                r = await client.get(f"https://gitlab.com/api/v4/projects/{slug}/repository/tree")
                tree = r.json() if r.status_code == 200 else []
                files = [f["name"] for f in tree if isinstance(f, dict)]
                contents = {}
                repo_info = {}
        elif parsed["platform"] == "huggingface":
            hf_data = await fetch_huggingface_info(parsed["owner"], parsed["repo"])
            # HF models use git-lfs, treat as Python with transformers
            files = ["requirements.txt"]
            contents = {"requirements.txt": "transformers\ntorch\n"}
            repo_info = hf_data
        else:
            files = []
            contents = {}
            repo_info = {}
    except Exception as e:
        # Fallback: minimal plan
        files = []
        contents = {}
        repo_info = {"error": str(e)}
    
    stack = detect_stack(files, contents)
    steps = generate_install_plan(parsed, stack, contents, req.os_type)
    
    return {
        "success": True,
        "parsed": parsed,
        "stack": stack,
        "steps": steps,
        "repo_info": {
            "name": repo_info.get("name", parsed.get("repo")),
            "description": repo_info.get("description", ""),
            "stars": repo_info.get("stargazers_count", 0),
            "language": repo_info.get("language", stack.get("language", "unknown")),
        }
    }


@app.websocket("/ws/agent/{session_id}")
async def agent_websocket(websocket: WebSocket, session_id: str):
    """WebSocket endpoint for the local agent to connect."""
    await websocket.accept()
    agent_connections[session_id] = websocket
    print(f"[Agent connected] session={session_id}")
    
    try:
        while True:
            data = await websocket.receive_text()
            msg = json.loads(data)
            
            # Forward agent output to browser
            if session_id in browser_connections:
                try:
                    await browser_connections[session_id].send_text(data)
                except:
                    pass
            else:
                # Buffer messages
                if session_id not in pending_messages:
                    pending_messages[session_id] = []
                pending_messages[session_id].append(msg)
    except WebSocketDisconnect:
        print(f"[Agent disconnected] session={session_id}")
        agent_connections.pop(session_id, None)


@app.websocket("/ws/browser/{session_id}")
async def browser_websocket(websocket: WebSocket, session_id: str):
    """WebSocket endpoint for the browser dashboard."""
    await websocket.accept()
    browser_connections[session_id] = websocket
    print(f"[Browser connected] session={session_id}")
    
    # Send buffered messages
    if session_id in pending_messages:
        for msg in pending_messages.pop(session_id):
            try:
                await websocket.send_text(json.dumps(msg))
            except:
                break
    
    try:
        while True:
            data = await websocket.receive_text()
            msg = json.loads(data)
            
            # Forward browser commands to agent
            if session_id in agent_connections:
                try:
                    await agent_connections[session_id].send_text(data)
                except:
                    pass
    except WebSocketDisconnect:
        print(f"[Browser disconnected] session={session_id}")
        browser_connections.pop(session_id, None)


@app.get("/api/agent-status/{session_id}")
async def agent_status(session_id: str):
    return {"connected": session_id in agent_connections}


@app.get("/health")
async def health():
    return {"status": "ok", "agents": len(agent_connections), "browsers": len(browser_connections)}
