# JARVIS 5.0

A cross-platform Python AI assistant (Windows-first) with Gemini Live routing, optional local/hosted provider engines, MCP tool management, Chrome DevTools browser control, and a PyQt6 voice/HUD interface.

This repository is a sanitized baseline covering capabilities through **browser control**, with local secrets, memory stores, browser profiles, and backup snapshots excluded.

---

## Key Capabilities

* **Voice & HUD Interface (`main.py`, `ui.py`)**: Real-time Gemini Live audio/text loop, holographic avatar with lip-sync, push-to-talk (`Ctrl+Space`), self-echo guard, wake word support, session checkpointing, and live theming.
* **Browser & Desktop Control (`actions/browser_control.py`, `actions/computer_control.py`, `core/appidentity.py`)**: Action-scoped Playwright/CDP browser control, verified outcomes (`done`, `unverified`, `failed`, `ask`, `started`), safe process targeting, undo stack, and UI-issued confirmation gates.
* **Model Routing & Providers (`core/gemini.py`, `providers/`)**: Measured Gemini fallback ladder with timeouts and cooldowns, plus optional `providers/` backends (`httpx` OpenAI-compatible endpoints, `faster-whisper`, Piper TTS, system TTS, ElevenLabs) that are not imported at startup unless configured.
* **MCP & Additional Modules (`core/mcp_manager.py`, `config/mcp_servers.json`)**: Per-server MCP integration alongside:
  * `code_engineer/` — AST indexing, patching, snapshots, and verification tools
  * `repo_commander/` — Autonomous repo ingestion, CDP/MCP bridges, and agent loops
  * `dashboard/` — Local web dashboard server and UI
  * `telegram_bridge/` & `cloud_watchdog/` — Optional notification and monitoring services
  * `Agentic_Workflows/` & `SaaS_Microservices_Business/` — Standalone workflow and automation utilities
* **Documents & Market Analysis**: Validated `.docx`/`.pdf` output via `create_document` and read-only CCXT/SMC/watchdog utilities (`core/watchdog.py`).

---

## Quick Start (Windows / PowerShell)

```powershell
git clone [https://github.com/Jagrat410/Jarvis-5.0.git](https://github.com/Jagrat410/Jarvis-5.0.git)
cd Jarvis-5.0
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py

Requirements: Python 3.11–3.13, microphone/speakers for voice mode, and Node.js/npm only if using Node/React project templates.

Environment & Keys: Add your GEMINI_API_KEY to a local .env file (or configure via the app's local config/api_keys.json on first launch; never commit secrets). Copy .env.example files in telegram_bridge/ or cloud_watchdog/ only if enabling those services.

Platform Notes: On Linux Wayland or ungranted macOS Accessibility/Screen Recording permissions, screen/input automation is limited and reported rather than assumed.

Optional jarvis-mvp (@goal) Bridge
Typed commands and voice audio use Gemini Live by default.

@goal multi-step goals (engines/autonomous_bridge.py, engines/mvp_bridge_worker.py) expect a separate jarvis-mvp/ checkout containing core/jarvis_brain.py; without it, core JARVIS 5.0 still runs and @goal reports that autonomous reasoning is unavailable.

tests/test_multistep_completion_regression.py and tests/test_real_computer_capability_p1.py reference _MVP_ROOT (jarvis-mvp).

Excluded Local Data & Tests
.gitignore keeps .env, config/api_keys.json, config/certs/, memory/long_term.json, logs/, data/, venv/, .venv/, .jarvis_backups/, and jarvis-mvp/ out of Git.

Run tests with pytest (and python -m providers._tests for offline provider checks).

Third-Party Assets
core/face_model.obj: MediaPipe canonical face model (Apache License 2.0).
