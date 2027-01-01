import re
from pathlib import Path

import pytest

from actions import build_website as website_action
from core import web_builder
from core import output_paths
from core.page_design import render_page_document, render_page_markup


@pytest.fixture(autouse=True)
def isolate_test_workspace(monkeypatch, tmp_path):
    source_root = tmp_path / "JARVIS 5.0"
    source_root.mkdir()
    monkeypatch.setattr(output_paths, "EXTERNAL_WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(output_paths, "JARVIS_SOURCE_ROOT", source_root)


def test_generate_and_preview_writes_utf8_html_and_opens_local_file(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(web_builder.webbrowser, "open", lambda url: opened.append(url) or True)

    result = web_builder.generate_and_preview_website(
        "Café Landing Page",
        "<!doctype html><meta charset='utf-8'><h1>你好</h1>",
        str(tmp_path / "new" / "sites"),
    )

    output_path = Path(result)
    assert output_path.is_file()
    assert output_path.name == "Cafe-Landing-Page.html"
    assert "你好" in output_path.read_text(encoding="utf-8")
    assert opened == [output_path.as_uri()]


def test_generate_and_preview_sanitizes_traversal_and_falls_back_to_safe_name(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(web_builder.webbrowser, "open", lambda _url: True)

    result = web_builder.generate_and_preview_website(
        "../../<>",
        "<html></html>",
        str(tmp_path),
    )

    assert Path(result).parent == tmp_path.resolve()
    assert Path(result).name == "website.html"


def test_browser_failure_is_reported_after_file_is_saved(monkeypatch, tmp_path):
    monkeypatch.setattr(web_builder.webbrowser, "open", lambda _url: False)

    with pytest.raises(RuntimeError, match="was saved"):
        web_builder.generate_and_preview_website(
            "Preview Test", "<html>content</html>", str(tmp_path),
        )
    assert (tmp_path / "Preview-Test.html").is_file()


def test_default_output_is_in_external_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(web_builder, "EXTERNAL_WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(web_builder.webbrowser, "open", lambda _url: True)

    output = Path(web_builder.generate_and_preview_website(
        "External Site", "<html>content</html>",
    ))

    assert output == (tmp_path / "generated_sites" / "External-Site.html").resolve()


def test_web_builder_rejects_source_tree_output_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(web_builder.webbrowser, "open", lambda _url: True)
    source_root = tmp_path / "JARVIS 5.0"
    source_root.mkdir(exist_ok=True)

    with pytest.raises(ValueError, match="cannot be inside the JARVIS source tree"):
        web_builder.generate_and_preview_website(
            "Rejected", "<html>content</html>", source_root / "generated_sites",
        )

    assert not (source_root / "generated_sites").exists()


def test_relative_output_dir_is_anchored_to_external_root(tmp_path, monkeypatch):
    monkeypatch.setattr(web_builder.webbrowser, "open", lambda _url: True)

    output = Path(web_builder.generate_and_preview_website(
        "Relative Site", "<html>content</html>", "custom-sites",
    ))

    assert output == (tmp_path / "custom-sites" / "Relative-Site.html").resolve()


def test_action_builds_complete_tailwind_landing_page(monkeypatch, tmp_path):
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: (
            (tmp_path / f"{name}.html").write_text(content, encoding="utf-8")
            and str(tmp_path / f"{name}.html")
        ),
    )

    result = website_action.build_website({
        "project_name": "Northstar",
        "headline": "Make your next move",
        "subheadline": "A useful service for growing teams.",
        "features": ["Simple setup", "Clear insights", "Built to scale"],
        "cta_text": "Start now",
    })

    page = (tmp_path / "Northstar.html").read_text(encoding="utf-8")
    assert result.startswith("status=done action=build_website")
    assert '<script src="https://cdn.tailwindcss.com"></script>' in page
    assert "family=Inter" in page
    for section in ('<header', '<main', 'id="features"', 'id="page-end"', '<footer'):
        assert section in page
    assert "Make your next move" in page
    assert "Simple setup" in page


@pytest.mark.parametrize(
    ("page_type", "unique_section"),
    [
        ("landing", "id=\"features\""),
        ("about", "Our mission"),
        ("pricing", "Plans for every stage"),
        ("contact", "id=\"contact-form\""),
        ("dashboard", "Recent activity"),
    ],
)
def test_page_types_have_distinct_semantic_sections(page_type, unique_section):
    markup, rendered_type, _theme = render_page_markup(
        project_name="Orbit",
        description="A product for thoughtful teams.",
        page_type=page_type,
    )

    assert rendered_type == page_type
    assert unique_section in markup
    if page_type != "landing":
        assert 'id="features"' not in markup


def test_about_action_saves_a_distinct_page_file(monkeypatch, tmp_path):
    def save_page(name, document):
        target = tmp_path / f"{name}.html"
        target.write_text(document, encoding="utf-8")
        return str(target)

    monkeypatch.setattr(website_action, "generate_and_preview_website", save_page)
    result = website_action.build_website({
        "project_name": "Northstar",
        "page_type": "about",
        "headline": "Our story",
        "subheadline": "A team building better tools.",
        "values": ["Be curious", "Build with care"],
        "team": ["Avery — Founder"],
        "milestones": ["2024 — We began"],
    })

    about_path = tmp_path / "Northstar-about.html"
    about_page = about_path.read_text(encoding="utf-8")
    assert result.startswith("status=done action=build_website")
    assert "page_type=about" in result
    assert "Our mission" in about_page
    assert "The values we work by" in about_page
    assert "Meet the people" in about_page
    assert "Milestones along the way" in about_page
    assert "id=\"features\"" not in about_page


def test_context_infers_page_purpose_and_style_and_sets_root_and_body_classes():
    document, page_type, theme = render_page_document(
        project_name="Nova",
        description="Our story, mission, values, and the people behind our company.",
        context="about page, dark futuristic aesthetic",
    )

    assert page_type == "about"
    assert theme == "dark_futuristic"
    assert 'body class="bg-slate-950 text-white"' in document
    assert 'class="min-h-screen bg-slate-950 text-white"' in document
    assert "The values we work by" in document
    assert "Milestones along the way" in document


def test_aesthetic_override_and_curated_context_images_are_applied():
    about, _, _ = render_page_markup(
        project_name="Studio",
        description="An architecture studio",
        page_type="about",
        style="minimalist",
    )
    tech_landing, _, _ = render_page_markup(
        project_name="Nova",
        description="AI technology for researchers",
        page_type="landing",
        style="neon",
    )

    assert "bg-white text-slate-900" in about
    assert "photo-1534528741775-53994a69daeb" in about
    assert "bg-zinc-950 text-white" in tech_landing
    assert "photo-1451187580459-43490279c0fa" in tech_landing


def test_custom_image_only_accepts_https_curated_image_hosts():
    accepted, _, _ = render_page_markup(
        project_name="A",
        description="B",
        image_url="https://images.unsplash.com/photo-example?auto=format&fit=crop",
    )
    rejected, _, _ = render_page_markup(
        project_name="A",
        description="B",
        image_url="https://attacker.example/pixel.jpg",
    )

    assert "images.unsplash.com/photo-example?auto=format&amp;fit=crop" in accepted
    assert "attacker.example" not in rejected


def test_action_escapes_prompt_text_and_rejects_javascript_cta(monkeypatch, tmp_path):
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: (
            (tmp_path / f"{name}.html").write_text(content, encoding="utf-8")
            and str(tmp_path / f"{name}.html")
        ),
    )

    website_action.build_website({
        "project_name": "Safe Site",
        "headline": '<script>alert("x")</script>',
        "subheadline": "A safe preview.",
        "features": ["<img src=x onerror=alert(1)>"],
        "cta_text": "Continue",
        "cta_url": "javascript:alert(1)",
    })

    page = (tmp_path / "Safe Site.html").read_text(encoding="utf-8")
    assert "<script>alert" not in page
    assert "&lt;script&gt;" in page
    assert "javascript:alert" not in page
    assert 'href="#contact"' in page


def test_structured_theme_overrides_style_and_layout_is_rendered(monkeypatch, tmp_path):
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: (
            (tmp_path / f"{name}.html").write_text(content, encoding="utf-8")
            and str(tmp_path / f"{name}.html")
        ),
    )

    result = website_action.build_website({
        "project_name": "Northstar",
        "theme": "dark futuristic",
        "style": "minimalist",
        "layout_style": "editorial",
        "custom_instructions": "Use a refined editorial composition.",
    })

    page = (tmp_path / "Northstar.html").read_text(encoding="utf-8")
    assert result.startswith("status=done action=build_website")
    assert 'body class="bg-slate-950 text-white"' in page
    assert 'data-layout="editorial"' in page
    assert ".jarvis-layout-editorial h1" in page


def test_excluded_terms_are_removed_before_saving(monkeypatch, tmp_path):
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: (
            (tmp_path / f"{name}.html").write_text(content, encoding="utf-8")
            and str(tmp_path / f"{name}.html")
        ),
    )

    result = website_action.build_website({
        "project_name": "Nova",
        "headline": "A space-free start",
        "subheadline": "Technology for thoughtful teams.",
        "imagery_focus": "technology",
        "excluded_elements": ["space", "earth"],
    })

    page = (tmp_path / "Nova.html").read_text(encoding="utf-8")
    assert result.startswith("status=done action=build_website")
    assert "photo-1451187580459-43490279c0fa" not in page
    assert not re.search(r"(?<!\w)(space|earth)(?!\w)", _visible_text(page), re.I)


def test_excluding_images_omits_image_markup(monkeypatch, tmp_path):
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: (
            (tmp_path / f"{name}.html").write_text(content, encoding="utf-8")
            and str(tmp_path / f"{name}.html")
        ),
    )

    result = website_action.build_website({
        "project_name": "Clean Brand",
        "excluded_elements": ["images"],
    })

    page = (tmp_path / "Clean Brand.html").read_text(encoding="utf-8")
    assert result.startswith("status=done action=build_website")
    assert "<img " not in page
    assert 'overflow-hidden rounded-[2rem] ' not in page


def test_page_is_not_saved_if_static_content_violates_exclusion(monkeypatch, tmp_path):
    saved = []
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: saved.append((name, content)) or str(tmp_path / name),
    )

    result = website_action.build_website({
        "project_name": "Northstar",
        "page_type": "about",
        "excluded_elements": ["mission"],
    })

    assert result.startswith("status=failed action=build_website")
    assert not saved


def _visible_text(document):
    parser = website_action._RenderedContent()
    parser.feed(document)
    return " ".join(parser.text + parser.image_attributes)


def test_tool_schema_exposes_explicit_constraint_fields():
    properties = website_action.TOOL["parameters"]["properties"]

    assert {
        "theme",
        "layout_style",
        "excluded_elements",
        "imagery_focus",
        "custom_instructions",
    }.issubset(properties)
    assert properties["layout_style"]["enum"] == [
        "balanced", "centered", "editorial", "wide",
    ]


def test_medical_and_fitness_generation_have_distinct_structures_and_assets():
    medical, _, medical_theme = render_page_document(
        project_name="Carewell",
        description="A medical clinic for primary care and diagnostics.",
        page_type="landing",
    )
    fitness, _, fitness_theme = render_page_document(
        project_name="Pulse",
        description="A fitness gym for strength training and group workouts.",
        page_type="landing",
    )

    assert medical_theme == "clinical"
    assert fitness_theme == "light"
    assert 'data-domain="medical"' in medical
    assert 'id="appointment-form"' in medical
    assert 'id="services"' in medical
    assert "photo-1576091160399-112ba8d25d1d" in medical
    assert 'data-domain="fitness"' in fitness
    assert 'id="training"' in fitness
    assert 'id="membership"' in fitness
    assert "photo-1534438327276-14e5300c3a48" in fitness
    assert 'id="appointment-form"' not in fitness
    assert medical != fitness


def test_explicit_dark_theme_overrides_medical_default():
    document, _, theme = render_page_document(
        project_name="Carewell",
        description="A medical clinic.",
        page_type="landing",
        domain="medical",
        style="dark futuristic",
    )

    assert theme == "dark_futuristic"
    assert 'body class="bg-slate-950 text-white"' in document
    assert "id=\"appointment-form\"" in document


def test_action_infers_medical_domain_from_design_request(monkeypatch, tmp_path):
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: (
            (tmp_path / f"{name}.html").write_text(content, encoding="utf-8")
            and str(tmp_path / f"{name}.html")
        ),
    )

    result = website_action.build_website({
        "project_name": "Carewell",
        "design_context": "Create a welcoming medical clinic website.",
    })

    document = (tmp_path / "Carewell.html").read_text(encoding="utf-8")
    assert result.startswith("status=done action=build_website")
    assert "data-domain=\"medical\"" in document
    assert 'id="appointment-form"' in document
    assert "photo-1576091160399-112ba8d25d1d" in document


def test_unsupported_explicit_theme_fails_instead_of_using_light_fallback(
    monkeypatch, tmp_path,
):
    saved = []
    monkeypatch.setattr(
        website_action,
        "generate_and_preview_website",
        lambda name, content: saved.append((name, content)) or str(tmp_path / name),
    )

    result = website_action.build_website({
        "project_name": "Carewell",
        "theme": "corporate blue",
    })

    assert result.startswith("status=failed action=build_website")
    assert not saved


def test_build_website_is_registered_by_normal_action_discovery():
    from core.action_loader import discover_actions

    registry = discover_actions(
        Path(__file__).resolve().parents[1] / "actions",
        logger=lambda _message: None,
    )

    assert registry.has("build_website")
