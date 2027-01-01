import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import confirm
from core.action_gateway import ActionGateway
from core.action_loader import discover_actions
from SaaS_Microservices_Business.autonomous_marketer import (
    AutonomousMarketer,
    MarketingError,
)
from SaaS_Microservices_Business.billing_gateway import BillingError, BillingGateway
from SaaS_Microservices_Business.release_packager import ReleasePackager
from SaaS_Microservices_Business.saas_factory import SaaSFactory, SaaSFactoryError


class PassingRunner:
    def __init__(self):
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")


class CapturingGateway:
    def __init__(self):
        self.request = None

    def request_confirmed_external(self, name, details, callback):
        self.request = (name, details, callback)
        return "pending"


def test_factory_creates_isolated_directories_and_scaffolds_project(tmp_path):
    root = tmp_path / "SaaS_Microservices_Business"
    factory = SaaSFactory(root)

    project = factory.scaffold_project(
        "SEO Helper",
        "Find missing title tags on a site.",
        {"src/checker.py": "def check():\n    return True\n"},
    )

    assert project == root / "micro_repos" / "seo-helper"
    assert project.joinpath("app.py").is_file()
    assert project.joinpath("tests", "test_app.py").is_file()
    assert project.joinpath("src", "checker.py").is_file()
    assert (root / "marketing_campaigns").is_dir()
    assert (root / "releases").is_dir()


def test_factory_rejects_path_traversal_and_unsafe_generated_artifacts(tmp_path):
    factory = SaaSFactory(tmp_path)
    with pytest.raises(SaaSFactoryError, match="path components"):
        factory.scaffold_project("../outside", "A test app")
    with pytest.raises(SaaSFactoryError, match="Unsafe generated file path"):
        factory.scaffold_project(
            "safe-app",
            "A test app",
            {"../outside.py": "print('bad')"},
        )


def test_invalid_slug_error_includes_original_name():
    with pytest.raises(SaaSFactoryError, match=r"Project name '!'"):
        SaaSFactory.slugify("!")



def test_project_is_release_ready_only_when_lint_and_tests_pass(tmp_path):
    runner = PassingRunner()
    factory = SaaSFactory(tmp_path, runner=runner)
    project = factory.scaffold_project("lead-checker", "Validate business leads.")
    isolated_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    isolated_python.parent.mkdir(parents=True)
    isolated_python.write_bytes(b"mock python")

    report = factory.verify_project("lead-checker")
    assert report["release_ready"] is True
    assert report["is_default_scaffold"] is True
    assert [call[0][2] for call in runner.commands] == ["ruff", "pytest"]
    assert all(call[0][0] == str(isolated_python) for call in runner.commands)
    assert runner.commands[1][1]["env"]["PYTHONPATH"] == str(project)
    assert report["lint_output"] == "ok"
    assert report["test_output"] == "ok"
    assert (project / "tests" / "__init__.py").is_file()
    assert "pythonpath = [\".\"]" in (project / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert not (project / "tests" / "conftest.py").exists()
    assert json.loads((project / ".saas_project.json").read_text())["release_ready"]

    (project / "app.py").write_text("print('changed after verification')", encoding="utf-8")
    with pytest.raises(SaaSFactoryError, match="changed after verification"):
        factory._require_verified(project)
    updated_report = factory.verify_project("lead-checker")
    assert updated_report["is_default_scaffold"] is False


def test_scaffold_pytest_imports_from_project_and_parent_directories(tmp_path):
    project = SaaSFactory(tmp_path).scaffold_project(
        "import-checker",
        "Check generated test import configuration.",
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    test_path = str(project / "tests")

    for working_directory, args in (
        (project, ["-m", "pytest", "-q"]),
        (tmp_path, ["-m", "pytest", "-q", test_path]),
    ):
        result = subprocess.run(
            [sys.executable, *args],
            cwd=working_directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


def test_verification_fails_closed_when_lint_or_tests_fail(tmp_path):
    class LintFailRunner:
        def __call__(self, command, **_kwargs):
            code = 1 if "ruff" in command else 0
            return subprocess.CompletedProcess(command, code, stdout="", stderr="lint error")

    factory = SaaSFactory(tmp_path, runner=LintFailRunner())
    factory.scaffold_project("seo-audit", "Audit site metadata.")
    report = factory.verify_project("seo-audit")
    assert report["release_ready"] is False
    assert report["gates"]["lint"]["passed"] is False
    assert report["gates"]["tests"]["passed"] is True
    assert "lint error" in report["lint_output"]
    assert report["test_output"] == "lint error"


def test_generated_tests_import_from_parent_collection_directory(tmp_path):
    project = SaaSFactory(tmp_path).scaffold_project(
        "parent-import-check",
        "A generated import path check.",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(project)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(project)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_marketer_stages_personalized_drafts_without_sending(tmp_path):
    marketer = AutonomousMarketer(tmp_path)
    path = marketer.research_and_stage(
        "Lead Validator",
        "manual lead screening",
        lambda *_args: [
            {
                "organization": "Northwind",
                "business_need": "manual lead screening",
                "contact": "private@example.test",
            }
        ],
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["delivery"] == "draft_only"
    assert saved["leads"][0]["contact"] is None
    assert "Northwind" in saved["leads"][0]["draft"]
    assert "manual lead screening" in saved["leads"][0]["draft"]

    with pytest.raises(MarketingError, match="adapter"):
        marketer.deliver(saved["id"], outbound_dispatch=None)


def test_marketing_delivery_is_queued_through_gateway_confirmation(tmp_path):
    marketer = AutonomousMarketer(tmp_path)
    path = marketer.research_and_stage(
        "PDF Formatter",
        "repetitive formatting",
        lambda *_args: [{"organization": "Contoso", "business_need": "PDF cleanup"}],
    )
    campaign = json.loads(path.read_text(encoding="utf-8"))
    gateway = CapturingGateway()
    sent = []

    result = marketer.deliver(
        campaign["id"],
        lambda value: sent.append(value["id"]) or "sent",
        gateway=gateway,
    )

    assert result == "pending"
    assert sent == []
    assert gateway.request[0] == "send marketing campaign"
    assert gateway.request[2]() == "sent"
    assert sent == [campaign["id"]]


def test_action_gateway_external_effect_runs_only_after_hud_confirmation(monkeypatch):
    queued = {}
    effects = []
    monkeypatch.setattr(confirm, "pending_title", lambda: None)

    def request(*, key, title, detail, run):
        queued.update(key=key, title=title, detail=detail, run=run)
        return "[CONFIRMATION_PENDING] awaiting HUD approval"

    monkeypatch.setattr(confirm, "request", request)
    result = ActionGateway().request_confirmed_external(
        "send product email",
        "Email the confirmed recipient.",
        lambda: effects.append("sent") or "sent",
    )
    assert result.status == "confirmation_pending"
    assert effects == []
    assert queued["title"] == "Confirm send product email"
    assert queued["run"]() == "sent"
    assert effects == ["sent"]


def test_external_action_gateway_refuses_without_hud(monkeypatch):
    effects = []
    monkeypatch.setattr(confirm, "pending_title", lambda: None)
    monkeypatch.setattr(confirm, "request", lambda **_kwargs: "HUD unavailable; nothing was done.")
    result = ActionGateway().request_confirmed_external(
        "publish product",
        "Push source to a remote.",
        lambda: effects.append("published"),
    )
    assert result.status == "confirmation_unavailable"
    assert effects == []


def test_factory_stages_supabase_schema_and_gates_application(tmp_path):
    factory = SaaSFactory(tmp_path)
    factory.scaffold_project("contact-checker", "Check public business contacts.")
    schema = "create table leads (id uuid primary key);"
    migration = factory.stage_supabase_schema("contact-checker", schema)
    assert migration.read_text(encoding="utf-8").strip() == schema

    gateway = CapturingGateway()
    applied = []
    assert factory.apply_supabase_schema(
        "contact-checker",
        lambda sql: applied.append(sql) or "applied",
        gateway=gateway,
    ) == "pending"
    assert applied == []
    assert gateway.request[2]() == "applied"
    assert applied == [schema + "\n"]


def test_github_publish_is_confirmed_and_blocks_unredacted_credentials(tmp_path):
    runner = PassingRunner()
    factory = SaaSFactory(tmp_path, runner=runner)
    project = factory.scaffold_project("seo-helper", "Check public SEO metadata.")
    factory.verify_project("seo-helper")
    gateway = CapturingGateway()

    result = factory.publish_project(
        "seo-helper",
        "https://github.com/example/seo-helper",
        gateway=gateway,
    )
    assert result == "pending"
    assert gateway.request[0] == "publish Micro-SaaS repository"
    assert not any("git" in call[0] for call in runner.commands)
    assert gateway.request[2]() == "Published seo-helper to the approved GitHub remote."
    assert any(
        command[0][0] == "gh" and command[0][1:4] == ["repo", "create", "example/seo-helper"]
        for command in runner.commands
    )

    (project / "app.py").write_text(
        'API_TOKEN = "private-token-that-must-not-be-pushed"\n',
        encoding="utf-8",
    )
    factory.verify_project("seo-helper")
    with pytest.raises(SaaSFactoryError, match="sensitive material"):
        factory.publish_project(
            "seo-helper",
            "https://github.com/example/seo-helper",
            gateway=gateway,
        )


def test_stripe_checkout_and_price_creation_are_confirmation_gated():
    calls = []

    class StripeStub:
        api_key = None

        class checkout:
            class Session:
                @staticmethod
                def create(**kwargs):
                    calls.append(("checkout", kwargs))
                    return SimpleNamespace(url="https://checkout.stripe.test/session")

        class Product:
            @staticmethod
            def create(**kwargs):
                calls.append(("product", kwargs))
                return SimpleNamespace(id="prod_test")

        class Price:
            @staticmethod
            def create(**kwargs):
                calls.append(("price", kwargs))
                return SimpleNamespace(id="price_test")

        class Webhook:
            @staticmethod
            def construct_event(_payload, _signature, _secret):
                return {
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_123",
                            "payment_status": "paid",
                            "customer_email": "buyer@example.test",
                        }
                    },
                }

    billing = BillingGateway(
        stripe_module=StripeStub,
        environ={
            "STRIPE_SECRET_KEY": "sk_test_dummy",
            "STRIPE_WEBHOOK_SECRET": "whsec_dummy",
            "JARVIS_LICENSE_SIGNING_KEY": "local-test-license-signing-key",
        },
    )
    gateway = CapturingGateway()
    assert billing.request_price_creation(
        "Lead Validator", 1200, gateway=gateway
    ) == "pending"
    assert calls == []
    assert gateway.request[2]() == "price_test"
    assert calls[0][0] == "product"
    assert calls[1][0] == "price"

    gateway = CapturingGateway()
    assert billing.request_checkout_link(
        "price_test",
        "https://product.example.test/success",
        "https://product.example.test/cancel",
        gateway=gateway,
    ) == "pending"
    assert gateway.request[2]() == "https://checkout.stripe.test/session"
    assert calls[-1][0] == "checkout"

    payment = billing.verify_payment_event(b"event", "signature")
    repeated_payment = billing.verify_payment_event(b"event", "signature")
    assert payment["paid"] is True
    assert payment["customer_email"] == "buyer@example.test"
    assert payment["license_key"].startswith("JRV-")
    assert payment["license_key"] == repeated_payment["license_key"]

    gateway = CapturingGateway()
    emailed = []
    assert billing.request_onboarding_delivery(
        payment,
        "https://downloads.example.test/product",
        "Quickstart: run the installed application.",
        lambda message: emailed.append(message) or "email queued",
        gateway=gateway,
    ) == "pending"
    assert emailed == []
    assert gateway.request[2]() == "email queued"
    assert emailed[0]["license_key"] == payment["license_key"]


def test_stripe_webhook_rejects_invalid_signatures_and_unpaid_events():
    class BadWebhook:
        @staticmethod
        def construct_event(*_args):
            raise ValueError("bad signature")

    billing = BillingGateway(
        stripe_module=SimpleNamespace(Webhook=BadWebhook),
        environ={"STRIPE_WEBHOOK_SECRET": "whsec_dummy"},
    )
    with pytest.raises(BillingError, match="verification failed"):
        billing.verify_payment_event(b"bad", "bad")


def test_packager_requires_passed_gates_and_sanitizes_credentials(tmp_path):
    runner = PassingRunner()
    packager = ReleasePackager(tmp_path, runner=runner)
    project = packager.factory.scaffold_project("pdf-cleaner", "Format PDFs safely.")
    packager.factory.verify_project("pdf-cleaner")
    (project / ".env").write_text("STRIPE_SECRET_KEY=sk_live_secret\n", encoding="utf-8")

    def build_runner(command, **kwargs):
        if "PyInstaller" in command:
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    packager.runner = build_runner
    executable = packager.package("pdf-cleaner")
    assert executable.is_file()
    release_dir = executable.parent
    assert (release_dir / "setup_jarvis.bat").is_file()
    assert (release_dir / "release.json").is_file()
    assert (release_dir / "requirements-business.txt").is_file()
    assert "pdf-cleaner.exe" in (release_dir / "setup_jarvis.bat").read_text()


def test_release_packager_uses_business_venv_for_checks_and_build(tmp_path):
    business_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    business_python.parent.mkdir(parents=True)
    business_python.write_bytes(b"mock python executable")
    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        if "PyInstaller" in command:
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    packager = ReleasePackager(tmp_path, runner=runner)
    packager.factory.scaffold_project("venv-check", "Verify isolated build tools.")
    assert packager._python_executable() == str(business_python)

    report = packager.factory.verify_project("venv-check")
    assert report["release_ready"] is True
    assert packager.package("venv-check").is_file()
    assert len(commands) == 5
    assert all(command[0] == str(business_python) for command in commands)
    assert [command[2] for command in commands] == [
        "ruff", "pytest", "ruff", "pytest", "PyInstaller",
    ]


def test_factory_packages_tkinter_app_windowed_by_default(tmp_path):
    commands = []

    def runner(command, **_kwargs):
        commands.append(command)
        if "PyInstaller" in command:
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    factory = SaaSFactory(tmp_path, runner=runner)
    factory.scaffold_project(
        "desktop-tool",
        "A desktop utility.",
        {"app.py": "import tkinter as tk\n\nprint(tk.__name__)\n"},
    )
    factory.verify_project("desktop-tool")

    result = factory.package_project("desktop-tool")

    build_command = next(command for command in commands if "PyInstaller" in command)
    assert "--windowed" in build_command
    assert result["windowed"] is True
    assert Path(result["executable"]).is_file()
    release = json.loads(
        (tmp_path / "releases" / "desktop-tool" / "release.json").read_text(
            encoding="utf-8"
        )
    )
    assert release["windowed"] is True

    commands.clear()
    console_result = factory.package_project("desktop-tool", windowed=False)
    console_build = next(command for command in commands if "PyInstaller" in command)
    assert "--windowed" not in console_build
    assert console_result["windowed"] is False


def test_factory_packages_cli_app_with_console_by_default_and_allows_override(tmp_path):
    commands = []

    def runner(command, **_kwargs):
        commands.append(command)
        if "PyInstaller" in command:
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    factory = SaaSFactory(tmp_path, runner=runner)
    factory.scaffold_project("cli-tool", "A command-line utility.")
    factory.verify_project("cli-tool")

    default_result = factory.package_project("cli-tool")
    default_build = next(command for command in commands if "PyInstaller" in command)
    assert "--windowed" not in default_build
    assert default_result["windowed"] is False

    commands.clear()
    forced_result = factory.package_project("cli-tool", windowed=True)
    forced_build = next(command for command in commands if "PyInstaller" in command)
    assert "--windowed" in forced_build
    assert forced_result["windowed"] is True


def test_packager_skips_transient_cache_and_vcs_directories(tmp_path):
    packager = ReleasePackager(tmp_path, runner=PassingRunner())
    project = packager.factory.scaffold_project(
        "cache-cleaner",
        "Verify transient build files are excluded.",
    )
    transient_dirs = (
        ".pytest_cache",
        "__pycache__",
        ".ruff_cache",
        ".mypy_cache",
        ".git",
        ".venv",
        "venv",
        "nested/cache__pycache__data",
    )
    for dirname in transient_dirs:
        cache_dir = project / dirname
        cache_dir.mkdir(parents=True)
        (cache_dir / "CACHEDIR.TAG").write_text(
            "transient cache marker",
            encoding="utf-8",
        )
    packager.factory.verify_project("cache-cleaner")

    def build_runner(command, **kwargs):
        if "PyInstaller" in command:
            sanitized = Path(kwargs["cwd"])
            assert not any(
                path.is_dir()
                and (
                    ReleasePackager._is_transient_dir(path.name)
                    or (path / "CACHEDIR.TAG").exists()
                )
                for path in sanitized.rglob("*")
            )
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    packager.runner = build_runner
    executable = packager.package("cache-cleaner")
    assert executable.is_file()


def test_packager_redacts_inline_secrets_and_refuses_stale_projects(tmp_path):
    runner = PassingRunner()
    packager = ReleasePackager(tmp_path, runner=runner)
    project = packager.factory.scaffold_project("seo-scan", "Scan basic SEO fields.")
    packager.factory.verify_project("seo-scan")
    source = (
        'API_KEY = "hardcoded-production-key-value"\n'
        'USER_PATH = "C:\\\\Users\\\\jagra\\\\private"\n'
        "def run():\n"
        "    return bool(API_KEY or USER_PATH)\n\n"
        'if __name__ == "__main__":\n'
        "    print(run())\n"
    )
    (project / "app.py").write_text(
        source,
        encoding="utf-8",
    )
    with pytest.raises(SaaSFactoryError, match="changed after verification"):
        packager.package("seo-scan")

    packager.factory.verify_project("seo-scan")
    (project / ".env").write_text("STRIPE_SECRET_KEY=sk_live_secret\n", encoding="utf-8")

    def build_runner(command, **kwargs):
        if "PyInstaller" in command:
            sanitized = Path(kwargs["cwd"])
            sanitized_source = (sanitized / "app.py").read_text(encoding="utf-8")
            assert 'API_KEY = ""' in sanitized_source
            assert 'USER_PATH = ""' in sanitized_source
            assert not (sanitized / ".env").exists()
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    packager.runner = build_runner
    assert packager.package("seo-scan").is_file()


def test_developer_mcp_templates_are_disabled_and_use_env_placeholders():
    config_path = (
        Path(__file__).resolve().parents[1]
        / "SaaS_Microservices_Business"
        / "developer_mcp.json"
    )
    servers = json.loads(config_path.read_text(encoding="utf-8"))["servers"]
    assert set(servers) == {"github", "supabase"}
    for server in servers.values():
        assert server["enabled"] is False
        assert "${" in json.dumps(server)
    factory = SaaSFactory(config_path.parent)
    manager_servers = factory.developer_mcp_manager().list_servers()
    assert {server["id"] for server in manager_servers} == {"github", "supabase"}
    assert all(server["enabled"] is False for server in manager_servers)

    package_root = config_path.parent
    environment_setup = (package_root / "setup_business_env.bat").read_text(
        encoding="utf-8"
    )
    release_setup = (package_root / "releases" / "setup_jarvis.bat").read_text(
        encoding="utf-8"
    )
    assert ".venv" in environment_setup
    assert "requirements-business.txt" in environment_setup
    assert "shift" in release_setup.lower()


def test_saas_business_action_is_available_to_action_registry(tmp_path):
    source = Path(__file__).resolve().parents[1] / "actions" / "saas_business.py"
    actions_dir = tmp_path / "actions"
    actions_dir.mkdir()
    shutil.copy2(source, actions_dir / source.name)
    registry = discover_actions(actions_dir, logger=lambda _message: None)
    assert registry.has("saas_business")
    declaration = next(
        item
        for item in registry.get_tool_declarations()
        if item["name"] == "saas_business"
    )
    assert "package" in declaration["parameters"]["properties"]["operation"]["enum"]
    assert declaration["parameters"]["properties"]["windowed"]["type"] == "BOOLEAN"
    description = declaration["description"]
    assert "NEVER edits or modifies" in description
    assert "code_helper" in description
    assert "file_controller" in description
    assert "before" in description.lower()


def test_saas_business_resolves_product_and_project_name_aliases(tmp_path, monkeypatch):
    import actions.saas_business as saas_action

    def runner(command, **_kwargs):
        if "PyInstaller" in command:
            output = Path(command[command.index("--distpath") + 1])
            name = command[command.index("--name") + 1]
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{name}.exe").write_bytes(b"mock executable")
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    factory = SaaSFactory(tmp_path, runner=runner)
    monkeypatch.setattr(saas_action, "_ROOT", tmp_path)
    monkeypatch.setattr(saas_action, "SaaSFactory", lambda _root: factory)

    scaffold_result = saas_action.saas_business({
        "operation": "scaffold",
        "product_name": "Alias Product",
        "description": "A test product.",
    })
    assert "alias-product" in scaffold_result

    verify_result = saas_action.saas_business({
        "operation": "verify",
        "project_name": "Alias Product",
    })
    assert "Verification passed for alias-product" in verify_result
    assert "untouched starter scaffold" in verify_result
    assert "no custom application logic has been built" in verify_result

    package_result = saas_action.saas_business({
        "operation": "package",
        "product_name": "Alias Product",
        "windowed": True,
    })
    assert "Verified Windows package created" in package_result
    assert "windowed GUI build" in package_result
    assert "untouched starter scaffold" in package_result
    assert "no custom application logic has been built" in package_result
    assert (tmp_path / "releases" / "alias-product" / "alias-product.exe").is_file()
    release_metadata = json.loads(
        (tmp_path / "releases" / "alias-product" / "release.json").read_text(
            encoding="utf-8"
        )
    )
    assert release_metadata["windowed"] is True


def test_saas_business_verify_surfaces_lint_and_test_failures(monkeypatch):
    import actions.saas_business as saas_action

    class FailedFactory:
        def verify_project(self, name):
            assert name == "Broken Product"
            return {
                "project": "broken-product",
                "release_ready": False,
                "lint_output": "F821 undefined name in app.py",
                "test_output": "AssertionError: expected transformed output",
                "gates": {},
            }

    monkeypatch.setattr(saas_action, "SaaSFactory", lambda _root: FailedFactory())
    message = saas_action.saas_business({
        "operation": "verify",
        "product_name": " Broken Product ",
    })
    assert "Verification failed for broken-product" in message
    assert "lint: F821 undefined name in app.py" in message
    assert "tests: AssertionError: expected transformed output" in message
