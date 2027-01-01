# JARVIS 5.0 Technical Inventory

## Scope and snapshot

This inventory documents the project at `C:\Users\jagra\Downloads\JARVIS 5.0\JARVIS 5.0` as inspected in the active Windows environment. It excludes `venv\`, `jarvis-mvp\`, and `generated_projects\` as requested. Generated Python bytecode and pytest cache directories are also omitted from the source map. The copied MVP source is excluded, although the optional bridge that refers to it is documented.

The active project interpreter is Python 3.13.14, 64-bit, at `venv\Scripts\python.exe`. The project manifest declares Python 3.11 as its minimum and tests through 3.13. `pytest.ini` points pytest at `tests\`; the active environment currently collects 328 tests. `pip check` reports no broken installed-package dependencies. One manifest/environment difference is worth tracking: `requirements.txt` pins `cryptography>=42,<50`, while the active venv contains `cryptography 50.0.2`. The package graph is currently consistent, but that installed version is outside the project's declared range.

`config\api_keys.json` and `memory\long_term.json` are local, user-specific files. Their contents are intentionally not reproduced here.

## Directory map

| Directory | Role |
|---|---|
| `actions\` | Self-describing tools for desktop, browser, file, web, media, documents, system monitoring, and project building. |
| `config\` | Local app settings, API credentials, icons, and external MCP server configuration. |
| `core\` | Runtime services, prompts, tool/plugin infrastructure, memory support, market analytics, and safety boundaries. |
| `dashboard\` | Optional local phone dashboard and its static web assets. |
| `engines\` | Isolated optional reasoning/verification bridges to the copied MVP. |
| `logs\` | Runtime log output. |
| `memory\` | Configuration accessors and persistent assistant memory. |
| `plugins\` | Community-plugin package and starter template. |
| `providers\` | Optional STT/LLM/TTS provider implementations and their shared conversation pipeline. |
| `providers\voices\` | Voice asset directory for provider-backed speech. |
| `scripts\` | One-shot diagnostics and maintenance utilities. |
| `tests\` | Pytest regression and behavior suites. |
| `vendor\` | Present but empty in the inspected tree; no Kronos vendor integration is present. |
| `dashboard\static\` | HTML and JavaScript assets served by the phone dashboard. |

There is no Qt Designer `.ui` file: the desktop interface is built in `ui.py`. Root-level launch/configuration assets are `.gitignore`, `LICENSE`, `main.py`, `pytest.ini`, `readme.md`, `requirements.txt`, `setup.py`, `ui.py`, and `permerror.png`.

## Source and configuration file map

### Application entry points and UI

- `main.py` — Starts the desktop assistant, chooses the project-local venv interpreter when available, initializes the real-time conversation/audio loops, assembles system context and tool declarations, and dispatches tool calls.
- `ui.py` — PyQt6 desktop window, animated HUD, configuration/settings overlays, text and file-drop input, audio-device controls, push-to-talk, remote-phone pairing, logs, camera preview, and memory/provider panels. The avatar is software-rendered; it does not require OpenGL or a GPU.
- `setup.py` — Installs `requirements.txt` using the active interpreter, installs Playwright Chromium/Firefox, checks Python and the shipped face mesh, and prints platform-specific setup notes.
- `requirements.txt` — Cross-platform package manifest with OS markers, bounded core dependencies, optional/plugin integrations, and comments documenting separately installed heavy features.
- `pytest.ini` — Configures pytest to discover tests under `tests\`.
- `readme.md` — User-facing quick start, capabilities, privacy notes, provider setup, crypto/watchdog behavior, optional reasoning bridge, and project structure.
- `.gitignore` — Excludes local credentials, runtime data, generated artifacts, and environment-specific files from version control.
- `LICENSE` — Project license.
- `permerror.png` — Static permission/error image asset.

### `actions\` — auto-discovered tools

`core.action_loader` loads non-private `actions\*.py` modules that export a valid module-level `TOOL` declaration. Each file below is a tool or a shared helper/capture module used by a tool.

- `actions\background_monitor.py` — User-configured topic/news monitoring and alerts.
- `actions\browser_control.py` — Browser navigation, search, page interaction, tab control, and page reading.
- `actions\build_fullstack_app.py` — Scaffolds, installs, and launches supported local full-stack application starters.
- `actions\build_website.py` — Generates and previews a single-file website.
- `actions\code_helper.py` — Writes, edits, explains, runs, and builds code.
- `actions\computer_control.py` — Structured direct desktop interaction.
- `actions\computer_settings.py` — OS settings and controls such as volume, brightness, windows, and system actions.
- `actions\desktop.py` — Desktop wallpaper and file organization operations.
- `actions\dev_agent.py` — Multi-file project creation and development workflow.
- `actions\document_creator.py` — `create_document` action; validates and writes supported DOCX/PDF document structures.
- `actions\file_controller.py` — File/folder search and management, including recoverable delete operations.
- `actions\file_processor.py` — Reads or processes uploaded/dropped files and supported media/documents.
- `actions\flight_finder.py` — Searches for flight options.
- `actions\game_updater.py` — Steam/Epic game installation, update, and download-status operations.
- `actions\open_app.py` — Opens a named application.
- `actions\proactive.py` — Context-aware proactive check-ins and background prompt context.
- `actions\reminder.py` — Schedules timed reminders using OS scheduling facilities.
- `actions\screen_processor.py` — Screen/webcam capture entry points and camera helpers used by vision tools.
- `actions\send_message.py` — Sends user-requested messages through supported messaging platforms.
- `actions\system_monitor.py` — Reads system metrics and implements system-monitor alerts.
- `actions\video_player.py` — Plays local/direct media in the assistant display.
- `actions\weather_report.py` — Retrieves and formats weather information.
- `actions\web_search.py` — Web/news/research search and result formatting.
- `actions\youtube_video.py` — YouTube playback, metadata, transcript, and summary operations.

### `core\` — shared services and analysis

- `core\__init__.py` — Core package marker.
- `core\accessibility_bridge.py` — Narrow JSON bridge to the desktop accessibility interface.
- `core\action_gateway.py` — Policy, validation, and execution boundary for structured computer actions.
- `core\action_loader.py` — Discovers, validates, registers, and dispatches `actions\*.py` tools.
- `core\appidentity.py` — Matches running applications to user-requested application names.
- `core\audio_devices.py` — Resolves and enumerates microphone/speaker devices.
- `core\avatar.py` — HUD avatar rendering and animation.
- `core\avatar_mesh.py` — Loads/poses the face mesh used by the avatar.
- `core\computer_actions.py` — Typed, validated computer-action contract.
- `core\computer_control.py` — Allowlisted desktop-control operations.
- `core\confirm.py` — User confirmation gate for sensitive or consequential actions.
- `core\crypto_mcp.py` — Allowlisted native crypto-tool and optional MCP-over-stdio dispatch.
- `core\document_writer.py` — Validates supported document structures, generates DOCX/PDF, parses the generated output, then publishes atomically.
- `core\dummy_target.py` — Small Tkinter target for opt-in desktop-focus diagnostics.
- `core\durable_memory.py` — Bounded JSON task memory kept separate from runtime objects.
- `core\echo.py` — Detects and suppresses assistant audio echo from the microphone.
- `core\execution_policy.py` — Conservative policy checks for structured computer actions.
- `core\face_model.obj` — Shipped face geometry asset used by the HUD.
- `core\gemini.py` — Shared one-shot Gemini client, timeouts, quota/error handling, model ladder, and configurable provider routing.
- `core\hotkey.py` — Push-to-talk hotkey listener.
- `core\installer.py` — Installs missing feature dependencies on demand.
- `core\jarvis_test_resources.py` — Tracks ownership of explicitly authorized runtime resources for tests.
- `core\lazyimport.py` — Defers optional dependency imports until their feature is used.
- `core\llm_client.py` — MARK XL local Ollama LLM client and streaming interface.
- `core\market_data_client.py` — Read-only public CCXT candles, order books, and tickers; validates inputs, applies request bounds/retries, supports fallback exchange and recent cached responses.
- `core\outcome.py` — Standard tool success/failure response formatting.
- `core\output_paths.py` — Anchors and restricts generated artifacts to the external workspace, outside the source tree.
- `core\page_design.py` — Page-type/theme/asset selection for website generation.
- `core\platform_support.py` — Detects and reports OS-specific capability limits.
- `core\plugin_loader.py` — Discovers, validates, and dispatches optional community plugins.
- `core\prompt.txt` — Live system prompt and tool-routing instructions; includes crypto/SMC and DOCX/PDF routing.
- `core\runtime_environment.py` — Resolves the project root and project-local Python interpreter.
- `core\runtime_task.py` — Owns in-process task lifecycle and active-executor state.
- `core\screen_observer.py` — Safe screenshot and desktop metadata observation.
- `core\security_guard.py` — Guards sensitive paths and command arguments.
- `core\session_checkpoint.py` — Bounded, atomic persistence for recent conversation context.
- `core\smc_engine.py` — Deterministic market-structure analysis: swings, BOS/ChoCH, order blocks, FVGs, liquidity pools/sweeps, order flow, regimes, and structural risk plans.
- `core\stack_architect.py` — Chooses supported application stacks and emits project manifests.
- `core\stt.py` — Optional speech-recognition engine adapters.
- `core\terminal_executor.py` — Allowlisted local dependency setup and loopback-only project preview servers.
- `core\trading_advisor.py` — Rule-based read-only trading advisory and structured trade cards.
- `core\trading_analytics.py` — OHLCV validation and deterministic pandas-ta-classic indicators, support/resistance, and risk scenarios.
- `core\tts.py` — Text-to-speech engine selection and shared speech interface.
- `core\undo.py` — Shared undo stack for reversible state-changing actions.
- `core\verifier.py` — Offline post-action checks using accessible UI and visual evidence.
- `core\viseme.py` — Text/audio-derived avatar mouth-shape stream.
- `core\vision_analyzer.py` — Local chart-image geometry extraction; only reports numeric levels when the scale can be read.
- `core\visual_assertion.py` — Local visual checks against the active desktop.
- `core\visual_loop.py` — Bounded capture/action/verification loop for desktop tasks.
- `core\wake_word.py` — Optional lazy-loaded local “Hey Jarvis” wake-word detection.
- `core\watchdog.py` — Opt-in async read-only crypto monitor; polls candles/depth and alerts on eligible advisory cards.
- `core\web_builder.py` — Single-file website generation and local preview support.
- `core\working_memory.py` — Bounded in-process working memory for active tasks.
- `core\workspace_manager.py` — Scaffolds approved multi-file project templates into a local workspace.

### `config\` and `memory\`

- `config\__init__.py` — Configuration package marker.
- `config\api_keys.json` — Local API key and assistant/UI preferences. It includes a configured Gemini credential; values are deliberately not included in this report.
- `config\debug_settings.ini` — Local debug settings.
- `config\jarvis.ico` — Windows application icon.
- `config\mcp_servers.json` — MCP server configuration for the legacy crypto allowlists and seven web-builder starter presets. Presets that need cloud credentials are disabled by default and contain environment-variable placeholders rather than secrets.
- `memory\__init__.py` — Memory package marker.
- `memory\config_manager.py` — Reads/writes assistant identity, voice, provider, wake-word, audio, and other UI settings in the local config.
- `memory\memory_manager.py` — Loads/saves bounded long-term memory, builds a compact prompt block, supports recall/search, and stores session summaries.
- `memory\long_term.json` — Local persistent user memory; contents are intentionally omitted.

### `dashboard\`

- `dashboard\__init__.py` — Dashboard package marker.
- `dashboard\server.py` — Optional FastAPI/Uvicorn phone dashboard, pairing and encrypted command transport, upload handling, and command/audio queues.
- `dashboard\static\app.html` — Main dashboard interface.
- `dashboard\static\login.html` — Dashboard pairing/login page.
- `dashboard\static\crypto-js.min.js` — Browser-side cryptography dependency for the dashboard client.

### `engines\`

- `engines\__init__.py` — Optional reasoning integrations package marker.
- `engines\autonomous_bridge.py` — Starts the copied MVP reasoning worker only for explicitly sequenced/multi-step goals; ordinary conversation and audio remain on the existing pipeline.
- `engines\folder_path_verifier.py` — Isolated bridge for checking the selected folder with copied MVP observers.
- `engines\mvp_bridge_worker.py` — JSON-lines subprocess worker that imports the MVP reasoning runtime separately from JARVIS 5.0.
- `engines\mvp_folder_path_worker.py` — Worker for MVP-backed folder-path verification.

### `plugins\`

- `plugins\__init__.py` — Community plugin package marker.
- `plugins\_template.py` — Starter template showing the expected plugin interface.

### `providers\`

- `providers\__init__.py` — Optional provider package; not loaded unless the configured engine uses it.
- `providers\_tests.py` — Provider-folder self-test entry point.
- `providers\audio.py` — Shared audio format, sample-rate, and conversion helpers.
- `providers\base.py` — Provider/session/event contract used by the alternate engine pipeline.
- `providers\engine_pipeline.py` — STT → LLM → TTS conversation adapter that presents the same session interface as Gemini Live.
- `providers\llm_openai.py` — OpenAI-compatible local and hosted text-model endpoints (including Ollama/LM Studio and hosted API providers).
- `providers\registry.py` — Provider discovery, configuration validation, and construction.
- `providers\schema.py` — Converts tool declarations between Gemini and OpenAI-compatible formats and applies local-model tool budgets.
- `providers\stt_whisper.py` — Optional local faster-whisper or remote transcription provider.
- `providers\tts_elevenlabs.py` — Optional ElevenLabs cloud speech provider.
- `providers\tts_piper.py` — Optional local Piper neural speech provider.
- `providers\tts_system.py` — Operating-system speech synthesis provider.
- `providers\voices\` — Provider voice asset directory.

### `scripts\`

- `scripts\diagnose_crypto_mcp.py` — One-shot diagnostic for the native crypto indicators tool.

### `tests\`

- `tests\test_accessibility_bridge.py` — Accessibility protocol, refreshed observations, and failure reporting.
- `tests\test_autonomous_bridge.py` — Multi-step goal routing and isolated reasoning bridge behavior.
- `tests\test_browser_lifecycle.py` — Browser context/thread cleanup and browser action dispatch.
- `tests\test_crypto_mcp.py` — Native crypto dispatch, argument validation, MCP allowlisting, and disabled-server behavior.
- `tests\test_document_writer.py` — DOCX/PDF parse validation, unsupported structures, extension checks, and action dispatch from another working directory.
- `tests\test_folder_path_verification.py` — Full-path and visual-evidence requirements for folder verification.
- `tests\test_fullstack_generator.py` — Stack selection, project scaffolding, names, style, and source validity.
- `tests\test_goal_routing_bridge.py` — Explicit multi-step routing versus normal conversation/single-step routing.
- `tests\test_multistep_completion_regression.py` — Planning, execution, observation, verification, and completion behavior.
- `tests\test_mvp_bridge_worker.py` — Worker protocol, submit/poll forwarding, and serialized tool errors.
- `tests\test_native_mvp_core.py` — Native bounded memory, action validation/gateway policy, and import isolation.
- `tests\test_real_computer_capability_p1.py` — Desktop action capability behavior and UI automation fallbacks.
- `tests\test_runtime_environment.py` — Project root and venv selection independent of current working directory.
- `tests\test_security_guard.py` — Private-path, symlink, command, and file access guards.
- `tests\test_session_checkpoint.py` — UTF-8 checkpoint persistence, bounds, recovery, and invalid input handling.
- `tests\test_smc_engine.py` — Structure, order blocks, FVGs, order flow, regime, and risk-plan analysis.
- `tests\test_trading_advisor.py` — Advisory confluence, directional cards, and ATR risk parameters.
- `tests\test_trading_analytics.py` — Indicator families, OHLCV validation, reports, and trade scenarios.
- `tests\test_verifier.py` — UI/visual evidence requirements and local OCR assertions.
- `tests\test_visual_loop.py` — Before/after observation, safe retries, and error-modal handling.
- `tests\test_wake_sleep.py` — Wake/sleep behavior, checkpoints, and short-term context.
- `tests\test_watchdog.py` — Polling and alert threshold/deduplication behavior.
- `tests\test_web_builder.py` — HTML generation, path safety, preview behavior, and fallback naming.

## System architecture and data flow

### User input and session lifecycle

1. `python main.py` is the desktop application entry point, not a separate interactive text CLI. When run as a script, it resolves the root from `main.py`, re-executes under `venv\Scripts\python.exe` if that interpreter exists, and sets the project working directory and `PYTHONPATH`.
2. The PyQt6 `ui.py` window accepts microphone speech, typed text, push-to-talk input, dropped files, and optional phone-dashboard commands/audio. Typed UI requests call `JarvisLive._on_text_command`; ordinary text is sent as a user turn to the active session. There is no standalone conversational stdin loop.
3. Microphone and speaker work is handled by `JarvisLive` async tasks in `main.py`; capture is queued and streamed to the active session, audio is played from a separate queue, and transcripts and log events update the HUD. Wake-word, mute, push-to-talk, echo suppression, and interrupt controls gate or manage the existing audio path.
4. By default the session is Gemini Live. If the user selects an alternate engine, `providers\engine_pipeline.py` adapts separate STT, LLM, and TTS components behind the same session/tool interface. The UI, memory, action dispatch, and audio/HUD services remain shared.

### Prompt, memory, tools, and result flow

- At session setup, `main.py` builds the system prompt from `core\prompt.txt`, identity/settings, current time, discovered capabilities, platform limits, and a compact memory block.
- `memory\memory_manager.py` keeps durable data in `memory\long_term.json`, inserts a bounded subset into the prompt, and exposes `recall_memory` for on-demand lookup. `core\session_checkpoint.py` stores a bounded recent conversation checkpoint separately.
- Tool declarations are combined from inline live-session tools, `CryptoMCPBridge`, every valid `actions\*.py` `TOOL`, and discovered plugins. Providers may translate/filter schemas for their model capability. Each tool call returns a `FunctionResponse` to the same conversation; action work is offloaded from the audio/UI loop when appropriate.
- The dispatcher handles built-in live-state tools directly, crypto bindings through `CryptoMCPBridge`, auto-discovered actions through `ActionRegistry`, and optional extensions through `PluginRegistry`. UI logs and content panels and the optional phone dashboard receive selected status/results.
- The `engines.autonomous_bridge` is a separate, optional path for explicit sequenced goals such as “do A, then B.” It launches `mvp_bridge_worker.py` in a subprocess and communicates using JSON lines. The copied `jarvis-mvp\` source is outside this inventory; the bridge does not replace ordinary chat/audio dispatch.

### Crypto, quantitative analysis, and watchdog

- Crypto tool bindings live in `core\crypto_mcp.py`. The native path calls `core.market_data_client.MarketDataClient` for public CCXT OHLCV/order-book data and `core.trading_analytics.py` for local pandas/pandas-ta-classic indicators and advisory calculations. `config\mcp_servers.json` separately controls the optional `trading-signals-mcp` read-only tools.
- The SMC path uses `core\smc_engine.py` for swing structure, BOS/ChoCH, unmitigated OB/FVG zones, liquidity pools/sweeps, order flow, volatility regime, and trade plan. OBI uses top-10 order-book volumes; CVD is explicitly an OHLCV candle approximation, not exchange aggressor trade data. Weighted confluence is structure 40%, OBI 20%, CVD 25%, volatility regime 15%, with the 80% SMC gate and market/regime checks controlling scenario emission.
- `core.market_data_client.py` applies CCXT request limits and rate limiting, retry/fallback behavior (Binance to Kraken by default), and a recent cache whose stale status is returned to callers. Analysis is read-only; the quantitative modules do not place orders.
- `core.watchdog.py` is an opt-in standalone async monitor (`python -m core.watchdog`), with default BTC/USDT and ETH/USDT pairs and a 60–300 second interval. It checks 1h/15m candles and order book in worker threads, uses the separate `trading_advisor` 75% advisory threshold, deduplicates per 15m candle/direction, and logs structured cards; an optional Windows beep can be enabled. Its 75% threshold is distinct from SMC's 80% threshold.

### Document generation

Document requests are directed by `core\prompt.txt` to the auto-discovered `create_document` action in `actions\document_creator.py`. Its schema accepts a title, optional subtitle, DOCX/PDF format, output path, and supported sections (heading, paragraph(s), bullets). `core\document_writer.py` validates input, creates DOCX via `python-docx` or PDF via ReportLab, parses the output, and only then atomically publishes it. `core\output_paths.py` anchors relative paths to the external workspace and prevents writing into the JARVIS source tree.

### Other subsystems

- Browser, web search, messaging, file operations, reminders, weather, media, application building, and desktop control are provided by the corresponding `actions\` modules.
- `core\vision_analyzer.py` and `actions\screen_processor.py` perform screen/camera capture and local chart geometry analysis; the chart parser treats pixel coordinates as geometry and only reports numeric prices when scale mapping is readable.
- `dashboard\server.py` optionally exposes a paired local phone interface over HTTPS with encrypted commands, plus upload and phone-audio relays.
- `core\action_gateway.py`, `core\execution_policy.py`, `core\confirm.py`, `core\security_guard.py`, `core\undo.py`, `core\verifier.py`, and `core\visual_loop.py` supply action policy, sensitive-operation confirmation, path/argument checks, rollback, and post-action verification.

## Technology stack, dependencies, and external services

### Runtime and principal libraries

The inspected runtime is Windows with Python 3.13.14 in the project venv. The manifest's main dependencies are:

- **Desktop/audio/LLM:** `PyQt6`, `sounddevice`, `numpy`, `google-genai`, and `httpx`.
- **Web/browser:** `requests`, `beautifulsoup4`, `playwright`, and `ddgs`.
- **Quantitative crypto:** `ccxt`, `pandas`, and `pandas-ta-classic`.
- **Vision/media/files:** `Pillow`, `opencv-python`, `mss`, `python-pptx`, `python-docx`, `pdfplumber`, `PyPDF2`, and `yt-dlp`.
- **Documents:** `reportlab>=4,<5` for PDF and `python-docx` for Word.
- **Local dashboard and system:** `fastapi`, `uvicorn[standard]`, `cryptography`, `python-multipart`, `qrcode[pil]`, `psutil`, and `send2trash`.
- **Optional integrations listed in the manifest:** Google API/OAuth clients, `tinytuya`, `paho-mqtt`, `openpyxl`, `youtube-transcript-api`, `pygetwindow`, and NVIDIA `pynvml`.
- **Windows-marked packages:** `comtypes`, `pycaw`, `win10toast`, `pywin32`, `wmi`, and `pywinauto`. Pip skips these on other operating systems.

In the active venv, key installed versions include PyQt6 6.12.0, google-genai 2.34.0, CCXT 4.5.92, pandas 3.1.1, pandas-ta-classic 0.9.0, ReportLab 4.5.1, python-docx 1.2.0, FastAPI 0.162.0, and pytest 9.2.0. Optional large features such as `faster-whisper`, `piper-tts`, and `openwakeword` are intentionally not installed by default; the UI or explicit feature setup installs/enables them when requested.

### External APIs and integrations

- **Google Gemini:** Gemini Live is the default real-time speech/conversation provider; `core\gemini.py` also centralizes one-shot calls and its model/provider fallback logic.
- **Alternative language models:** The provider layer supports local OpenAI-compatible servers (Ollama, LM Studio, llama.cpp, vLLM, LocalAI, and similar) and hosted compatible providers such as OpenAI, Groq, DeepSeek, Mistral, xAI, OpenRouter, and Together, depending on configuration.
- **Speech:** Optional local faster-whisper and Piper, OS-native speech, remote transcription, and ElevenLabs TTS.
- **Market data:** Public CCXT exchange APIs, configured primarily for Binance with Kraken fallback. No exchange order/account API credentials are part of the market-data client.
- **MCP:** Optional configured `trading-signals-mcp` subprocess using the Model Context Protocol over stdio.
- **Search/browser/content:** DDGS/DuckDuckGo-backed search and browser automation through Playwright; web/search actions may also use Gemini services where configured.
- **Phone dashboard:** Local FastAPI/Uvicorn TLS listener and paired phone client; it is optional and disabled if its dependencies or startup are unavailable.

### System and setup requirements

`python setup.py` installs Python dependencies and Playwright's Chromium/Firefox browsers. The setup script accepts Python 3.11+ and has 3.13 as its documented tested ceiling. The desktop requires a working Qt/audio device stack. The holographic HUD uses software painting and NumPy, not OpenGL/GPU. Optional OS actions may require native tools: Linux volume/brightness/reminders/URL actions use tools such as `pactl`, `brightnessctl`, `systemd-run`/`at`, and `xdg-utils`; macOS uses native scripting/scheduling. Optional video conversion may need `ffmpeg`; local wake-word operation needs its separately installed package/model.

## Key engineering features and design decisions

- **Isolated Windows runtime:** Startup derives the project root from the entry point, re-executes with the project's own venv Python, and fixes the working directory/import path. This avoids dependence on the shell's global interpreter or launch directory.
- **Low-latency live pipeline:** UI/audio loops remain owned by `main.py`; tool discovery and slower work are separated behind registries, worker threads, and optional subprocesses.
- **Composable tools:** Inline tools, self-describing action modules, plugins, and MCP bindings share one declaration/dispatch path with validation and capability filtering.
- **Read-only quantitative analysis:** Native CCXT and pandas-ta-classic computations provide local indicators, and SMC combines structure/order-flow/regime checks behind its weighted 80% gate. The optional watchdog is separately opt-in and uses the trading advisor's 75% threshold.
- **Validated document output:** DOCX and PDF files are parsed before publication, written atomically, and constrained to the external output workspace.
- **Privacy and safety boundaries:** Private-path checks, allowlisted commands/actions, confirmations, undo, local visual verification, bounded memory, and explicit read-only market-data interfaces constrain the action surface.
- **Cross-platform with optional features:** OS-specific dependencies are marked in the package manifest; local STT/TTS, wake word, dashboard, and hardware telemetry remain optional.

## Test strategy

Run the complete suite from the project root with:

```powershell
.\venv\Scripts\python.exe -m pytest -q
```

`pytest.ini` discovers `tests\`; the inspected suite collects 328 tests. Coverage is organized by feature in the `tests\` map above. Provider-specific self-tests can also be run with `python -m providers._tests`. The inspected test configuration has no custom test markers or external service requirement declaration; the listed tests primarily exercise deterministic behavior with mocks/fakes and local temporary workspaces.
