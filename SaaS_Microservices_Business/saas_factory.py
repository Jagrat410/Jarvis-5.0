"""Local-first Micro-SaaS scaffolding and verification."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
_MAX_GENERATED_FILE_BYTES = 500_000


class SaaSFactoryError(RuntimeError):
    """Raised when project input or a lifecycle gate is invalid."""


class SaaSFactory:
    def __init__(
        self,
        root: str | Path | None = None,
        *,
        runner: Callable = subprocess.run,
    ) -> None:
        self.root = Path(root) if root else Path(__file__).resolve().parent
        self.root = self.root.resolve()
        self.micro_repos = self.root / "micro_repos"
        self.marketing_campaigns = self.root / "marketing_campaigns"
        self.releases = self.root / "releases"
        self.runner = runner
        for directory in (self.micro_repos, self.marketing_campaigns, self.releases):
            directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def slugify(name: str) -> str:
        raw_name = str(name or "").strip()
        if "/" in raw_name or "\\" in raw_name or ".." in raw_name:
            raise SaaSFactoryError(
                f"Project name {raw_name!r} cannot contain path components."
            )
        slug = re.sub(r"[^a-z0-9]+", "-", raw_name.lower()).strip("-")
        if not _SLUG_RE.fullmatch(slug):
            raise SaaSFactoryError(
                f"Project name {raw_name!r} must produce a 2-48 character "
                "lowercase slug."
            )
        return slug

    def project_path(self, name: str) -> Path:
        path = (self.micro_repos / self.slugify(name)).resolve()
        if path.parent != self.micro_repos.resolve():
            raise SaaSFactoryError("Project path escaped the micro_repos directory.")
        return path

    def scaffold_project(
        self,
        name: str,
        description: str,
        files: dict[str, str] | None = None,
    ) -> Path:
        project = self.project_path(name)
        if project.exists():
            raise SaaSFactoryError(f"Project already exists: {project.name}")
        description = str(description or "").strip()
        if not description:
            raise SaaSFactoryError("A concise project description is required.")
        self._validate_generated_files(files or {})
        project.mkdir(parents=True)
        (project / "app.py").write_text(
            '"""Single-purpose Micro-SaaS entry point."""\n\n'
            "def run() -> str:\n"
            f"    return {description[:500]!r}\n\n\n"
            'if __name__ == "__main__":\n'
            "    print(run())\n",
            encoding="utf-8",
        )
        (project / "tests").mkdir()
        (project / "tests" / "test_app.py").write_text(
            "from app import run\n\n\ndef test_run_returns_product_description():\n"
            "    assert run()\n",
            encoding="utf-8",
        )
        (project / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (project / "pyproject.toml").write_text(
            "[project]\n"
            f'name = "{project.name}"\n'
            'version = "0.1.0"\n'
            f"description = {json.dumps(description[:200])}\n"
            'requires-python = ">=3.10"\n'
            "dependencies = []\n\n"
            "[tool.ruff]\nline-length = 100\n\n"
            "[tool.pytest.ini_options]\n"
            'testpaths = ["tests"]\n'
            'pythonpath = ["."]\n',
            encoding="utf-8",
        )
        (project / "README.md").write_text(
            f"# {project.name}\n\n{description}\n\n"
            "Run locally with `python app.py`; test with `python -m pytest -q`.\n",
            encoding="utf-8",
        )
        (project / ".gitignore").write_text(
            ".venv/\n__pycache__/\n.pytest_cache/\n.env*\n*.pem\n*.key\n*.p12\n"
            "build/\ndist/\n",
            encoding="utf-8",
        )
        (project / ".saas_project.json").write_text(
            json.dumps(
                {
                    "name": project.name,
                    "description": description,
                    "release_ready": False,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self._write_generated_files(project, files or {})
        return project

    @staticmethod
    def _validate_generated_files(files: dict[str, str]) -> None:
        if not isinstance(files, dict) or len(files) > 100:
            raise SaaSFactoryError("Generated files must be a mapping of at most 100 files.")
        for relative_name, content in files.items():
            relative = Path(str(relative_name))
            if (
                relative.is_absolute()
                or not relative.parts
                or any(part in {"..", ".git"} for part in relative.parts)
                or relative.name.casefold() == ".env"
                or (
                    relative.name.casefold().startswith(".env.")
                    and relative.name.casefold() != ".env.example"
                )
                or relative.suffix.lower() in {".exe", ".dll", ".bat", ".cmd", ".ps1"}
                or relative.suffix.lower() in {".pem", ".key", ".p12"}
            ):
                raise SaaSFactoryError(f"Unsafe generated file path: {relative_name}")
            if not isinstance(content, str) or len(content.encode("utf-8")) > _MAX_GENERATED_FILE_BYTES:
                raise SaaSFactoryError(f"Generated file is invalid or too large: {relative_name}")

    @classmethod
    def _write_generated_files(cls, project: Path, files: dict[str, str]) -> None:
        cls._validate_generated_files(files)
        for relative_name, content in files.items():
            relative = Path(str(relative_name))
            target = (project / relative).resolve()
            if project.resolve() not in target.parents:
                raise SaaSFactoryError(f"Generated file escaped project directory: {relative_name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    def verify_project(self, name: str, *, timeout: int = 180) -> dict:
        project = self.project_path(name)
        if not project.is_dir():
            raise SaaSFactoryError(f"Project does not exist: {project.name}")
        is_default_scaffold = self.is_default_scaffold(name)
        python = self._verification_python()
        test_env = os.environ.copy()
        test_env["PYTHONPATH"] = str(project)
        commands = (
            ("lint", [python, "-m", "ruff", "check", "."]),
            ("tests", [python, "-m", "pytest", "-q"]),
        )
        results = {}
        gate_outputs = {}
        for gate, command in commands:
            try:
                runner_kwargs = {
                    "cwd": project,
                    "capture_output": True,
                    "text": True,
                    "timeout": timeout,
                    "check": False,
                }
                if gate == "tests":
                    runner_kwargs["env"] = test_env
                completed = self.runner(
                    command,
                    **runner_kwargs,
                )
                stdout = completed.stdout or ""
                stderr = completed.stderr or ""
                combined_output = stdout
                if stderr:
                    combined_output = (
                        f"{combined_output.rstrip()}\n[stderr]\n{stderr}"
                        if combined_output
                        else stderr
                    )
                gate_outputs[gate] = combined_output[-1000:]
                results[gate] = {
                    "passed": completed.returncode == 0,
                    "returncode": completed.returncode,
                    "output": stdout[-1000:],
                    "error": stderr[-1000:],
                }
            except (OSError, subprocess.TimeoutExpired) as exc:
                gate_outputs[gate] = f"{type(exc).__name__}: {exc}"[-1000:]
                results[gate] = {
                    "passed": False,
                    "returncode": None,
                    "output": "",
                    "error": gate_outputs[gate],
                }
        verified = all(result["passed"] for result in results.values())
        report = {
            "project": project.name,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "release_ready": verified,
            "is_default_scaffold": is_default_scaffold,
            "gates": results,
            "lint_output": gate_outputs.get("lint", ""),
            "test_output": gate_outputs.get("tests", ""),
            "source_digest": self._source_digest(project),
        }
        (project / ".saas_verification.json").write_text(
            json.dumps(report, indent=2),
            encoding="utf-8",
        )
        metadata_path = project / ".saas_project.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["release_ready"] = verified
        metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        return report

    def package_project(
        self,
        name: str,
        *,
        windowed: bool | None = None,
        timeout: int = 300,
    ) -> dict:
        from .release_packager import ReleasePackager

        executable = ReleasePackager(self.root, runner=self.runner).package(
            name,
            windowed=windowed,
            timeout=timeout,
        )
        release_metadata = json.loads(
            (executable.parent / "release.json").read_text(encoding="utf-8")
        )
        return {
            "executable": str(executable),
            "windowed": bool(release_metadata["windowed"]),
        }

    def uses_gui(self, name: str) -> bool:
        app_path = self.project_path(name) / "app.py"
        try:
            tree = ast.parse(app_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError) as exc:
            raise SaaSFactoryError(
                f"Could not inspect app.py imports for GUI packaging: {exc}"
            ) from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = (alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules = (node.module or "",)
            else:
                continue
            if any(
                module.split(".", 1)[0] in {"tkinter", "customtkinter"}
                for module in modules
            ):
                return True
        return False

    def is_default_scaffold(self, name: str) -> bool:
        project = self.project_path(name)
        app_path = project / "app.py"
        metadata_path = project / ".saas_project.json"
        if not app_path.is_file() or not metadata_path.is_file():
            return False
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            description = str(metadata.get("description") or "").strip()
            source = app_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
            return False
        expected = (
            '"""Single-purpose Micro-SaaS entry point."""\n\n'
            "def run() -> str:\n"
            f"    return {description[:500]!r}\n\n\n"
            'if __name__ == "__main__":\n'
            "    print(run())\n"
        )
        return bool(description) and source == expected

    def _verification_python(self) -> str:
        candidates = (
            self.root / ".venv" / "Scripts" / "python.exe",
            self.root / ".venv" / "bin" / "python",
        )
        return str(next((path for path in candidates if path.is_file()), Path(sys.executable)))

    def publish_project(
        self,
        name: str,
        remote_url: str,
        gateway=None,
        *,
        initialize_remote: Callable | None = None,
    ):
        project = self.project_path(name)
        self._require_verified(project)
        self._validate_publish_tree(project)
        remote = str(remote_url or "").strip()
        if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", remote):
            raise SaaSFactoryError("Remote must be an HTTPS GitHub repository URL.")
        gateway = gateway or self._action_gateway()

        def publish() -> str:
            commands = [
                ["git", "init", "-b", "main"],
                ["git", "add", "-A"],
                ["git", "commit", "-m", "Initial Micro-SaaS release"],
            ]
            for command in commands:
                result = self.runner(
                    command, cwd=project, capture_output=True, text=True,
                    timeout=120, check=False,
                )
                if result.returncode:
                    raise SaaSFactoryError(
                        f"Git operation failed ({command[1]}): "
                        f"{(result.stderr or result.stdout or '').strip()[-1000:]}"
                    )
            repository = remote.removeprefix("https://github.com/").removesuffix(".git")
            if initialize_remote is not None:
                initialize_remote(repository, project)
                remote_commands = (
                    ["git", "remote", "add", "origin", remote],
                    ["git", "push", "-u", "origin", "main"],
                )
                for command in remote_commands:
                    result = self.runner(
                        command, cwd=project, capture_output=True, text=True,
                        timeout=120, check=False,
                    )
                    if result.returncode:
                        raise SaaSFactoryError(
                            f"Git operation failed ({command[1]}): "
                            f"{(result.stderr or result.stdout or '').strip()[-1000:]}"
                        )
            else:
                command = [
                    "gh", "repo", "create", repository, "--private",
                    "--source", ".", "--remote", "origin", "--push",
                ]
                result = self.runner(
                    command, cwd=project, capture_output=True, text=True,
                    timeout=120, check=False,
                )
                if result.returncode:
                    raise SaaSFactoryError(
                        "GitHub repository creation/push failed: "
                        f"{(result.stderr or result.stdout or '').strip()[-1000:]}"
                    )
            return f"Published {project.name} to the approved GitHub remote."

        return gateway.request_confirmed_external(
            "publish Micro-SaaS repository",
            f"Initialize, commit, and push {project.name} to {remote}.",
            publish,
        )

    def stage_supabase_schema(self, name: str, sql: str) -> Path:
        project = self.project_path(name)
        if not project.is_dir():
            raise SaaSFactoryError(f"Project does not exist: {project.name}")
        sql = str(sql or "").strip()
        if not sql or len(sql) > 100_000:
            raise SaaSFactoryError("Schema SQL must be non-empty and at most 100 KB.")
        migration = project / "supabase" / "migrations" / "001_initial_schema.sql"
        migration.parent.mkdir(parents=True, exist_ok=True)
        migration.write_text(sql + "\n", encoding="utf-8")
        return migration

    def apply_supabase_schema(
        self,
        name: str,
        apply_migration: Callable,
        *,
        gateway=None,
    ):
        project = self.project_path(name)
        migration = project / "supabase" / "migrations" / "001_initial_schema.sql"
        if not migration.is_file():
            raise SaaSFactoryError("Stage a Supabase migration before applying it.")
        if not callable(apply_migration):
            raise SaaSFactoryError("A configured Supabase MCP migration adapter is required.")
        sql = migration.read_text(encoding="utf-8")
        gateway = gateway or self._action_gateway()
        return gateway.request_confirmed_external(
            "apply Supabase schema",
            f"Apply the staged migration for {project.name} to the configured Supabase project.",
            lambda: apply_migration(sql),
        )

    @staticmethod
    def _require_verified(project: Path) -> dict:
        report_path = project / ".saas_verification.json"
        if not report_path.is_file():
            raise SaaSFactoryError("Project has no lint/test verification report.")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report.get("release_ready") is not True:
            raise SaaSFactoryError("Lint and unit-test gates have not both passed.")
        if report.get("source_digest") != SaaSFactory._source_digest(project):
            raise SaaSFactoryError(
                "Project changed after verification; rerun lint and unit tests."
            )
        return report

    @staticmethod
    def _source_digest(project: Path) -> str:
        digest = hashlib.sha256()
        for path in sorted(project.rglob("*")):
            relative = path.relative_to(project)
            if (
                not path.is_file()
                or any(
                    part in {".git", ".venv", "__pycache__", ".pytest_cache", "build", "dist"}
                    for part in relative.parts
                )
                or path.name in {".env", ".env.local", ".env.production"}
                or path.suffix.lower() in {".pem", ".key", ".p12"}
                or path.name in {
                ".saas_verification.json",
                ".saas_project.json",
                }
            ):
                continue
            digest.update(relative.as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()

    @staticmethod
    def _validate_publish_tree(project: Path) -> None:
        from .release_packager import (
            _ABSOLUTE_PERSONAL_PATH,
            _INLINE_TOKEN,
            _SECRET_ASSIGNMENT,
            _SECRET_JSON_VALUE,
            _TEXT_SUFFIXES,
        )

        for path in project.rglob("*"):
            if path.name == ".git" or ".git" in path.relative_to(project).parts:
                continue
            if path.is_symlink():
                raise SaaSFactoryError("Publishing refused: project contains symbolic links.")
            if path.is_dir() or path.name.casefold().startswith(".env"):
                continue
            if path.suffix.lower() in {".pem", ".key", ".p12"}:
                continue
            if (
                path.suffix.lower() not in _TEXT_SUFFIXES
                and path.name not in {".gitignore", ".dockerignore", "LICENSE", "Makefile"}
            ):
                raise SaaSFactoryError(
                    f"Publishing refused: unsupported binary or non-source file {path.name}."
                )
            text = path.read_text(encoding="utf-8")
            if (
                _INLINE_TOKEN.search(text)
                or _SECRET_ASSIGNMENT.search(text)
                or _SECRET_JSON_VALUE.search(text)
                or _ABSOLUTE_PERSONAL_PATH.search(text)
            ):
                raise SaaSFactoryError(
                    f"Publishing refused: sensitive material remains in {path.name}."
                )

    @staticmethod
    def _action_gateway():
        from core.action_gateway import ActionGateway

        return ActionGateway()

    def developer_mcp_manager(self):
        """Return an MCPManager bound only to this package's developer presets."""
        from core.mcp_manager import MCPManager

        return MCPManager(self.root / "developer_mcp.json")
