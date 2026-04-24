#!/usr/bin/env python3
"""
Auto-Installer Local Agent
Runs on the user's machine, connects to the server via WebSocket,
executes installation commands and streams output back.

Usage:
    python agent.py --server http://localhost:8000 --session <session_id>
    python agent.py --server https://auto-installer.example.com --session <session_id>
"""

import asyncio
import json
import os
import platform
import subprocess
import sys
import argparse
import signal
import shutil
from pathlib import Path
import websockets
import websockets.exceptions


# ─── Config ──────────────────────────────────────────────────────────────────

DEFAULT_SERVER = "http://localhost:8000"
INSTALL_BASE_DIR = Path.home() / "auto-installer-projects"

# ─── Helpers ─────────────────────────────────────────────────────────────────

def detect_os() -> str:
    s = platform.system().lower()
    if "linux" in s:
        return "linux"
    elif "darwin" in s:
        return "macos"
    elif "windows" in s:
        return "windows"
    return "linux"


def get_shell():
    """Return shell command prefix for current OS."""
    os_type = detect_os()
    if os_type == "windows":
        return ["cmd", "/c"]
    return ["/bin/bash", "-c"]


class Agent:
    def __init__(self, server_url: str, session_id: str):
        self.server_url = server_url.rstrip("/")
        self.session_id = session_id
        self.os_type = detect_os()
        self.ws = None
        self.running = True
        self.current_process = None
        
        # Convert http(s) to ws(s)
        ws_url = self.server_url.replace("https://", "wss://").replace("http://", "ws://")
        self.ws_url = f"{ws_url}/ws/agent/{session_id}"
        
        INSTALL_BASE_DIR.mkdir(parents=True, exist_ok=True)
    
    async def send(self, msg: dict):
        """Send message to server."""
        if self.ws:
            try:
                await self.ws.send(json.dumps(msg))
            except Exception as e:
                print(f"[Agent] Send error: {e}")
    
    async def log(self, text: str, level: str = "info", step_id: str = None):
        """Send log message to server."""
        await self.send({
            "type": "log",
            "level": level,
            "text": text,
            "step_id": step_id,
            "session_id": self.session_id
        })
        print(f"[{level.upper()}] {text}")
    
    async def step_status(self, step_id: str, status: str, message: str = ""):
        """Update step status."""
        await self.send({
            "type": "step_status",
            "step_id": step_id,
            "status": status,  # running | done | error | skipped
            "message": message,
            "session_id": self.session_id
        })
    
    async def run_command(self, command: str, step_id: str, cwd: Path = None) -> tuple[int, str]:
        """Execute a shell command, stream output via WebSocket."""
        shell = get_shell()
        await self.step_status(step_id, "running")
        await self.log(f"$ {command}", "cmd", step_id)
        
        output_lines = []
        try:
            proc = await asyncio.create_subprocess_exec(
                *shell, command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(cwd) if cwd else str(INSTALL_BASE_DIR)
            )
            self.current_process = proc
            
            async for line in proc.stdout:
                line_text = line.decode("utf-8", errors="replace").rstrip()
                output_lines.append(line_text)
                await self.send({
                    "type": "output",
                    "text": line_text,
                    "step_id": step_id,
                    "session_id": self.session_id
                })
            
            await proc.wait()
            self.current_process = None
            return proc.returncode, "\n".join(output_lines)
        
        except asyncio.CancelledError:
            if self.current_process:
                self.current_process.terminate()
            raise
        except Exception as e:
            return 1, str(e)
    
    async def execute_plan(self, plan: dict):
        """Execute all steps from the installation plan."""
        steps = plan.get("steps", [])
        os_type = plan.get("os_type", self.os_type)
        
        await self.send({
            "type": "plan_started",
            "total_steps": len(steps),
            "session_id": self.session_id
        })
        
        for i, step in enumerate(steps):
            step_id = step["id"]
            commands = step.get("commands", {})
            command = commands.get(os_type) or commands.get("linux", "echo 'No command for this OS'")
            requires_sudo = step.get("requires_sudo", False)
            critical = step.get("critical", True)
            
            await self.log(f"[{i+1}/{len(steps)}] {step['title']}", "step", step_id)
            
            # Ask for confirmation if requires sudo
            if requires_sudo:
                await self.send({
                    "type": "confirm_required",
                    "step_id": step_id,
                    "title": step["title"],
                    "command": command,
                    "reason": "Cette étape nécessite des droits administrateur (sudo)",
                    "session_id": self.session_id
                })
                
                # Wait for confirmation
                confirmed = await self.wait_for_confirmation(step_id)
                if not confirmed:
                    await self.step_status(step_id, "skipped", "Étape ignorée par l'utilisateur")
                    await self.log(f"Étape ignorée: {step['title']}", "warn", step_id)
                    if critical:
                        await self.log("Étape critique ignorée — installation peut être incomplète", "error")
                    continue
            
            returncode, output = await self.run_command(command, step_id)
            
            if returncode == 0:
                await self.step_status(step_id, "done", "Succès")
                await self.log(f"✓ {step['title']} — terminé", "success", step_id)
            else:
                await self.step_status(step_id, "error", f"Code de sortie: {returncode}")
                await self.log(f"✗ {step['title']} — erreur (code {returncode})", "error", step_id)
                
                if critical:
                    await self.send({
                        "type": "critical_error",
                        "step_id": step_id,
                        "title": step["title"],
                        "returncode": returncode,
                        "session_id": self.session_id
                    })
                    
                    # Ask user to continue or abort
                    continue_on_error = await self.wait_for_continue_decision(step_id)
                    if not continue_on_error:
                        await self.log("Installation annulée par l'utilisateur.", "error")
                        await self.send({"type": "installation_aborted", "session_id": self.session_id})
                        return
        
        await self.send({"type": "installation_complete", "session_id": self.session_id})
        await self.log("🎉 Installation terminée avec succès !", "success")
    
    async def wait_for_confirmation(self, step_id: str, timeout: float = 120) -> bool:
        """Wait for user confirmation from browser."""
        self._pending_confirm = asyncio.Future()
        self._pending_confirm_step = step_id
        try:
            result = await asyncio.wait_for(self._pending_confirm, timeout=timeout)
            return result
        except asyncio.TimeoutError:
            return True  # Auto-confirm on timeout
    
    async def wait_for_continue_decision(self, step_id: str, timeout: float = 60) -> bool:
        """Wait for user decision to continue or abort."""
        self._pending_decision = asyncio.Future()
        try:
            result = await asyncio.wait_for(self._pending_decision, timeout=timeout)
            return result
        except asyncio.TimeoutError:
            return False  # Auto-abort on timeout
    
    async def handle_message(self, raw: str):
        """Handle message from server (coming from browser)."""
        try:
            msg = json.loads(raw)
        except:
            return
        
        msg_type = msg.get("type")
        
        if msg_type == "start_installation":
            plan = msg.get("plan", {})
            asyncio.create_task(self.execute_plan(plan))
        
        elif msg_type == "confirm_response":
            step_id = msg.get("step_id")
            confirmed = msg.get("confirmed", True)
            if hasattr(self, "_pending_confirm") and not self._pending_confirm.done():
                self._pending_confirm.set_result(confirmed)
        
        elif msg_type == "continue_response":
            continue_val = msg.get("continue", False)
            if hasattr(self, "_pending_decision") and not self._pending_decision.done():
                self._pending_decision.set_result(continue_val)
        
        elif msg_type == "cancel":
            if self.current_process:
                self.current_process.terminate()
            await self.log("Installation annulée.", "warn")
    
    async def run(self):
        """Main agent loop — connect and listen."""
        print(f"""
╔══════════════════════════════════════════╗
║        AUTO-INSTALLER AGENT              ║
║  OS: {self.os_type:<36}║
║  Session: {self.session_id[:30]:<30}...║
╚══════════════════════════════════════════╝
""")
        print(f"Connexion au serveur: {self.ws_url}")
        
        while self.running:
            try:
                async with websockets.connect(self.ws_url, ping_interval=30) as ws:
                    self.ws = ws
                    print("✓ Connecté au serveur. En attente d'instructions...")
                    
                    await self.send({
                        "type": "agent_ready",
                        "os": self.os_type,
                        "python": sys.version,
                        "cwd": str(INSTALL_BASE_DIR),
                        "session_id": self.session_id
                    })
                    
                    async for message in ws:
                        await self.handle_message(message)
            
            except websockets.exceptions.ConnectionClosedError:
                print("Connexion perdue. Reconnexion dans 5s...")
                await asyncio.sleep(5)
            except ConnectionRefusedError:
                print(f"Impossible de se connecter à {self.ws_url}. Nouvelle tentative dans 10s...")
                await asyncio.sleep(10)
            except Exception as e:
                print(f"Erreur: {e}. Reconnexion dans 5s...")
                await asyncio.sleep(5)


# ─── Entry Point ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Auto-Installer Local Agent")
    parser.add_argument("--server", default=DEFAULT_SERVER, help="Server URL")
    parser.add_argument("--session", required=True, help="Session ID from the web interface")
    args = parser.parse_args()
    
    agent = Agent(args.server, args.session)
    
    # Handle Ctrl+C gracefully
    def handle_exit(sig, frame):
        print("\nAgent arrêté.")
        agent.running = False
        sys.exit(0)
    
    signal.signal(signal.SIGINT, handle_exit)
    signal.signal(signal.SIGTERM, handle_exit)
    
    asyncio.run(agent.run())


if __name__ == "__main__":
    main()
