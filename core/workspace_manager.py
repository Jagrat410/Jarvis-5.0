"""Scaffold approved multi-file project templates into a local workspace."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from core.output_paths import (
    EXTERNAL_WORKSPACE_ROOT,
    resolve_safe_output_path,
    validate_safe_output_path,
)
from core.page_design import render_page_document, render_page_markup, resolve_theme
from core.stack_architect import build_project_manifest, sanitize_project_name


_FASTAPI_MAIN = """from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI(title=__APP_NAME__)
ROOT = Path(__file__).resolve().parents[1]
app.mount("/static", StaticFiles(directory=ROOT / "frontend"), name="static")


@app.get("/")
def home():
    return FileResponse(ROOT / "frontend" / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "app": __APP_NAME__}
"""

_VANILLA_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__TITLE__</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>body{font-family:Inter,ui-sans-serif,system-ui,sans-serif}</style>
</head>
<body class="min-h-screen bg-slate-950 text-white">
  <header class="mx-auto flex max-w-6xl items-center justify-between p-6">
    <a class="font-bold tracking-tight" href="/">__TITLE__</a>
    <span class="rounded-full border border-white/15 px-4 py-2 text-sm text-slate-300">Local preview</span>
  </header>
  <main class="mx-auto max-w-6xl px-6 py-20">
    <section class="max-w-3xl">
      <p class="font-semibold uppercase tracking-[.2em] text-cyan-300">Your project is live</p>
      <h1 class="mt-5 text-5xl font-extrabold tracking-tight sm:text-7xl">__TITLE__</h1>
      <p class="mt-6 text-lg leading-8 text-slate-300">__DESCRIPTION__</p>
      <a class="mt-9 inline-flex rounded-full bg-cyan-300 px-6 py-3 font-semibold text-slate-950 hover:bg-cyan-200" href="#app">Explore the app</a>
    </section>
    <section id="app" class="mt-20 rounded-3xl border border-white/10 bg-white/5 p-8">
      <h2 class="text-xl font-bold">Backend connection</h2>
      <p id="status" class="mt-3 text-slate-300">Checking the local API…</p>
    </section>
  </main>
  <script>
    fetch("/api/health").then(r => r.json()).then(data => {
      document.querySelector("#status").textContent = data.ok ? "API connected — " + data.app : "API is unavailable.";
    }).catch(() => {
      document.querySelector("#status").textContent = "Could not reach the local API.";
    });
  </script>
</body>
</html>
"""

_FLASK_MAIN = """from pathlib import Path
import sqlite3

from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
DB_PATH = Path(__file__).resolve().parents[1] / "instance" / "app.sqlite3"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def connect():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


with connect() as db:
    db.execute(
        "CREATE TABLE IF NOT EXISTS notes "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL)"
    )


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify(ok=True, app=__APP_NAME__)


@app.get("/api/notes")
def list_notes():
    with connect() as db:
        rows = db.execute("SELECT id, text FROM notes ORDER BY id DESC").fetchall()
    return jsonify([dict(row) for row in rows])


@app.post("/api/notes")
def create_note():
    payload = request.get_json(silent=True) or {}
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 500:
        return jsonify(error="text must be 1-500 characters"), 400
    with connect() as db:
        cursor = db.execute("INSERT INTO notes (text) VALUES (?)", (text.strip(),))
        note_id = cursor.lastrowid
    return jsonify(id=note_id, text=text.strip()), 201
"""

_FLASK_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__TITLE__</title><script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800&display=swap" rel="stylesheet">
  <style>body{font-family:Inter,ui-sans-serif,system-ui,sans-serif}</style>
</head>
<body class="min-h-screen bg-slate-100 text-slate-900">
  <main class="mx-auto max-w-3xl px-6 py-16">
    <p class="text-sm font-bold uppercase tracking-[.2em] text-indigo-600">SQLite starter</p>
    <h1 class="mt-4 text-4xl font-extrabold">__TITLE__</h1>
    <p class="mt-4 leading-7 text-slate-600">__DESCRIPTION__</p>
    <form id="form" class="mt-10 flex gap-3">
      <input id="note" maxlength="500" required placeholder="Add a note" class="min-w-0 flex-1 rounded-xl border border-slate-300 bg-white px-4 py-3">
      <button class="rounded-xl bg-indigo-600 px-5 py-3 font-semibold text-white">Save</button>
    </form>
    <ul id="notes" class="mt-8 space-y-3"></ul>
  </main>
  <script>
    const list = document.querySelector("#notes");
    async function refresh() {
      const response = await fetch("/api/notes");
      const notes = await response.json();
      list.replaceChildren(...notes.map(note => {
        const item = document.createElement("li");
        item.className = "rounded-xl border border-slate-200 bg-white p-4 shadow-sm";
        item.textContent = note.text;
        return item;
      }));
    }
    document.querySelector("#form").addEventListener("submit", async event => {
      event.preventDefault();
      await fetch("/api/notes", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({text:document.querySelector("#note").value})});
      document.querySelector("#note").value = "";
      await refresh();
    });
    refresh();
  </script>
</body>
</html>
"""

_NODE_SERVER = """const express = require("express");
const path = require("node:path");

const app = express();
const port = Number(process.env.PORT || 3000);
app.use(express.json({limit: "32kb"}));
app.use(express.static(path.join(__dirname, "public")));
app.get("/api/health", (_req, res) => res.json({ok: true, app: __APP_NAME__}));

app.listen(port, "127.0.0.1", () => {
  console.log(__APP_NAME__ + " listening on http://127.0.0.1:" + port);
});
"""

_REACT_APP = """import { useEffect } from "react";

const pageMarkup = __PAGE_MARKUP__;

export default function App() {
  useEffect(() => {
    const form = document.querySelector("#contact-form");
    const submitContact = (event) => {
      event.preventDefault();
      const status = document.querySelector("#form-status");
      if (status) status.textContent =
        "Thanks — this demo form is ready to connect to your contact service.";
    };
    form?.addEventListener("submit", submitContact);
    fetch("/api/health")
      .then((response) => response.json())
      .then((data) => {
        const badge = document.querySelector("#api-health");
        if (badge) badge.textContent = data.ok ? "API connected" : "API unavailable";
      })
      .catch(() => {
        const badge = document.querySelector("#api-health");
        if (badge) badge.textContent = "Local preview";
      });
    return () => form?.removeEventListener("submit", submitContact);
  }, []);

  return <div dangerouslySetInnerHTML={{ __html: pageMarkup }} />;
}
"""

_REACT_INDEX = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>__TITLE__</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <style>body{font-family:Inter,ui-sans-serif,system-ui,sans-serif}</style>
  </head>
  <body class="min-h-screen __BODY_CLASS__"><div id="root"></div><script type="module" src="/src/main.jsx"></script></body>
</html>
"""


def _replace(source: str, *, title: str, app_name_json: str, description: str) -> str:
    return (
        source.replace("__TITLE__", title)
        .replace("__APP_NAME__", app_name_json)
        .replace("__DESCRIPTION__", description)
    )


def _project_files(manifest: dict[str, Any]) -> dict[str, str]:
    stack = manifest["stack_type"]
    title = html.escape(manifest["display_name"], quote=True)
    description = html.escape(manifest["description"][:1000], quote=True)
    app_name_json = json.dumps(manifest["display_name"], ensure_ascii=True)
    files: dict[str, str] = {}
    page_kwargs = {
        "project_name": manifest["display_name"],
        "description": manifest["description"],
        "headline": None,
        "page_type": manifest["page_type"],
        "style": manifest["style"],
        "context": manifest["description"],
        "include_api_status": True,
    }
    page_markup, _, _ = render_page_markup(**page_kwargs)
    page_document, _, _ = render_page_document(**page_kwargs)

    readme = (
        f"# {manifest['display_name']}\n\n"
        f"{manifest['description']}\n\n"
        f"Stack: `{stack}`. Generated locally by JARVIS.\n\n"
        "## Development\n\n"
    )
    if stack.startswith("fastapi"):
        readme += (
            "Create an environment with `python -m venv .venv`, install "
            "`requirements.txt`, then run "
            "`python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000`.\n"
        )
        if stack == "fastapi_react":
            readme += (
                "In `frontend/`, run `npm install` and `npm run dev`. "
                "The Vite development server proxies `/api` to the backend.\n"
            )
    elif stack == "flask_sqlite":
        readme += (
            "Create a virtual environment, install `requirements.txt`, then run "
            "`python -m flask --app backend.main:app run --host 127.0.0.1`.\n"
            "SQLite data is stored in the local `instance/` directory.\n"
        )
    else:
        readme += (
            "Run `npm install`, then `npm start`. The server binds to "
            "`127.0.0.1` only.\n"
        )
    files["README.md"] = readme
    files[".gitignore"] = (
        ".venv/\n.pip-cache/\n.npm-cache/\n__pycache__/\n*.py[cod]\nnode_modules/\n"
        "instance/*.sqlite3\n.env\n"
    )

    if stack.startswith("fastapi"):
        files["backend/__init__.py"] = ""
        files["backend/main.py"] = _FASTAPI_MAIN.replace(
            "__APP_NAME__", app_name_json,
        )
        files["requirements.txt"] = "\n".join(
            manifest["dependencies"]["pip"]
        ) + "\n"
        if stack == "fastapi_vanilla":
            files["frontend/index.html"] = page_document
        else:
            _, body_theme = resolve_theme(manifest["style"])
            files["frontend/index.html"] = (
                _REACT_INDEX.replace("__TITLE__", title)
                .replace("__BODY_CLASS__", body_theme["body"])
            )
            files["frontend/src/App.jsx"] = _REACT_APP.replace(
                "__PAGE_MARKUP__", json.dumps(page_markup, ensure_ascii=True),
            )
            files["frontend/src/main.jsx"] = (
                'import React from "react";\n'
                'import { createRoot } from "react-dom/client";\n'
                'import App from "./App.jsx";\n'
                '\n'
                'createRoot(document.getElementById("root")).render(\n'
                '  <React.StrictMode><App /></React.StrictMode>,\n'
                ");\n"
            )
            files["frontend/package.json"] = json.dumps({
                "name": f"{manifest['project_name']}-frontend",
                "private": True,
                "version": "1.0.0",
                "type": "module",
                "scripts": {"dev": "vite"},
                **manifest["dependencies"]["npm"],
            }, indent=2) + "\n"
            files["frontend/vite.config.js"] = (
                'import { defineConfig } from "vite";\n'
                'import react from "@vitejs/plugin-react";\n'
                'const backendPort = Number(process.env.JARVIS_BACKEND_PORT || 8000);\n'
                'export default defineConfig({\n'
                '  plugins: [react()],\n'
                '  server: { proxy: { "/api": `http://127.0.0.1:${backendPort}` } },\n'
                '});\n'
            )
    elif stack == "flask_sqlite":
        files["backend/__init__.py"] = ""
        files["backend/main.py"] = _FLASK_MAIN.replace(
            "__APP_NAME__", app_name_json,
        )
        files["backend/templates/index.html"] = page_document
        files["requirements.txt"] = "\n".join(
            manifest["dependencies"]["pip"]
        ) + "\n"
    elif stack == "node_express_vanilla":
        files["server.js"] = _NODE_SERVER.replace(
            "__APP_NAME__", app_name_json,
        )
        files["public/index.html"] = page_document
        files["package.json"] = json.dumps({
            "name": manifest["project_name"],
            "version": "1.0.0",
            "private": True,
            "scripts": {"start": "node server.js"},
            **manifest["dependencies"]["npm"],
        }, indent=2) + "\n"
    else:
        raise ValueError(f"Unsupported stack_type: {stack!r}")

    files[".jarvis-project.json"] = json.dumps(
        manifest, indent=2, ensure_ascii=False,
    ) + "\n"
    expected = set(manifest["directory_structure"])
    if set(files) != expected:
        raise ValueError("Manifest files do not match the supported template.")
    return files


class WorkspaceManager:
    """Create projects only from known stack templates; never run model code."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        target = (
            EXTERNAL_WORKSPACE_ROOT / "generated_projects"
            if base_dir is None else base_dir
        )
        self.base_dir = resolve_safe_output_path(target)

    def scaffold(self, manifest: dict[str, Any]) -> Path:
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be a mapping.")
        expected = build_project_manifest(
            manifest.get("description"),
            manifest.get("display_name"),
            manifest.get("stack_type"),
        )
        if manifest != expected:
            raise ValueError("Manifest does not match the approved project template.")
        files = _project_files(expected)
        self.base_dir = validate_safe_output_path(self.base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        project_dir = validate_safe_output_path(
            self.base_dir / sanitize_project_name(expected["project_name"])
        )
        if project_dir.parent != self.base_dir:
            raise ValueError("Project path escaped the generated-project workspace.")
        project_dir.mkdir(exist_ok=False)
        try:
            for relative_path, content in files.items():
                target = project_dir / relative_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
        except Exception:
            # Only remove files under the newly-created project directory.
            import shutil

            shutil.rmtree(project_dir)
            raise
        return project_dir
