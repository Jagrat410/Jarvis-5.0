"""Generate a context-aware standalone website and preview it locally."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser

from core import outcome
from core.page_design import (
    LAYOUT_STYLES,
    PAGE_TYPES,
    curated_image_url,
    render_page_document,
    resolve_domain,
    resolve_theme,
)
from core.web_builder import generate_and_preview_website


class _RenderedContent(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.image_attributes: list[str] = []
        self.tags: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.casefold())
        if tag.casefold() in {"script", "style"}:
            self._ignored_depth += 1
        if tag.casefold() == "img":
            self.image_attributes.extend(
                value or ""
                for name, value in attrs
                if name.casefold() in {"src", "alt"}
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() in {"script", "style"} and self._ignored_depth:
            self._ignored_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.text.append(data)


def _enforcement_header(parameters: dict) -> str:
    """Keep the original user constraints together as an internal contract."""
    constraints = {
        key: parameters.get(key)
        for key in (
            "theme",
            "style",
            "layout_style",
            "excluded_elements",
            "imagery_focus",
            "custom_instructions",
            "domain",
        )
    }
    return "[SYSTEM ENFORCEMENT HEADER]\n" + json.dumps(
        constraints, ensure_ascii=False, sort_keys=True
    )


def _excluded_terms(parameters: dict) -> list[str]:
    excluded = parameters.get("excluded_elements", [])
    if not isinstance(excluded, list) or any(
        not isinstance(item, str) or not item.strip() for item in excluded
    ):
        raise ValueError("excluded_elements must be a list of non-empty strings.")
    return [item.strip() for item in excluded]


def _contains_term(text: str, term: str) -> bool:
    return re.search(
        rf"(?<!\w){re.escape(term)}(?!\w)", text, flags=re.IGNORECASE
    ) is not None


def _validate_document(
    document: str,
    theme_name: str,
    layout_style: str,
    excluded: list[str],
    expected_image: str | None = None,
) -> list[str]:
    parser = _RenderedContent()
    parser.feed(document)
    visible = " ".join(parser.text + parser.image_attributes)
    failures: list[str] = []
    theme_class = resolve_theme(theme_name)[1]["body"]
    body_match = re.search(r'<body\b[^>]*class="([^"]*)"', document, re.IGNORECASE)
    if not body_match or not set(theme_class.split()).issubset(
        set(body_match.group(1).split())
    ):
        failures.append("requested theme classes are missing")
    if f'data-layout="{layout_style}"' not in document:
        failures.append("requested layout is missing")
    if layout_style != "balanced" and f"jarvis-layout-{layout_style}" not in document:
        failures.append("requested layout styling is missing")
    if expected_image and expected_image not in parser.image_attributes:
        failures.append("requested imagery focus is missing")
    for term in excluded:
        if _contains_term(visible, term):
            failures.append(f"excluded content is present: {term}")
    if any(term.casefold() in {"image", "images", "photo", "photography"} for term in excluded):
        if "<img " in document.casefold():
            failures.append("excluded imagery is present")
    return failures


def _remove_excluded_text(value: object, excluded: list[str]) -> object:
    if isinstance(value, str):
        cleaned = value
        for term in excluded:
            cleaned = re.sub(
                rf"(?<!\w){re.escape(term)}(?!\w)",
                "",
                cleaned,
                flags=re.IGNORECASE,
            )
        return re.sub(r"\s+", " ", cleaned).strip()
    if isinstance(value, list):
        return [
            cleaned
            for item in value
            if isinstance((cleaned := _remove_excluded_text(item, excluded)), str)
            and cleaned
        ]
    return value


def build_website(parameters: dict, **_context) -> str:
    if not isinstance(parameters, dict):
        return outcome.failed("build_website", "website specifications are missing")
    name = parameters.get("project_name")
    if not isinstance(name, str) or not name.strip():
        return outcome.failed("build_website", "project_name is required")
    try:
        header = _enforcement_header(parameters)
        excluded = _excluded_terms(parameters)
        theme_request = parameters.get("theme")
        if theme_request is not None and (
            not isinstance(theme_request, str) or not theme_request.strip()
        ):
            raise ValueError("theme must be a non-empty string when provided.")
        style_request = theme_request if theme_request is not None else parameters.get("style")
        if style_request:
            if not isinstance(style_request, str):
                raise ValueError("style must be a string.")
            theme_name, _ = resolve_theme(style_request)
            if theme_name == "light" and not any(
                cue in style_request.casefold()
                for cue in ("light", "white", "bright")
            ):
                raise ValueError(
                    "theme/style must describe dark, neon, minimalist, clinical, or light."
                )
        layout = parameters.get("layout_style")
        if layout is not None and layout not in LAYOUT_STYLES:
            raise ValueError(
                f"layout_style must be one of: {', '.join(LAYOUT_STYLES)}."
            )
        imagery_focus = parameters.get("imagery_focus", "")
        if not isinstance(imagery_focus, str):
            raise ValueError("imagery_focus must be a string.")
        custom_instructions = parameters.get("custom_instructions", "")
        if not isinstance(custom_instructions, str):
            raise ValueError("custom_instructions must be a string.")
        design_context = parameters.get("design_context", "")
        if not isinstance(design_context, str):
            design_context = ""
        context = " ".join(
            part for part in (
                design_context,
                custom_instructions,
                parameters.get("headline", ""),
                parameters.get("subheadline", ""),
                imagery_focus,
                header,
            ) if isinstance(part, str) and part
        )
        domain_request = parameters.get("domain")
        domain = resolve_domain(
            domain_request,
            " ".join((context, imagery_focus, name)),
        )
        if theme_request is None and parameters.get("style") is None and domain == "medical":
            theme_request = "clinical"
        render_parameters = {
            "project_name": name,
            "description": parameters.get("subheadline", ""),
            "headline": parameters.get("headline"),
            "page_type": parameters.get("page_type"),
            "style": style_request,
            "context": context,
            "features": parameters.get("features"),
            "values": parameters.get("values"),
            "team": parameters.get("team"),
            "milestones": parameters.get("milestones"),
            "plans": parameters.get("plans"),
            "metrics": parameters.get("metrics"),
            "image_url": parameters.get("image_url"),
            "cta_text": parameters.get("cta_text"),
            "cta_url": parameters.get("cta_url"),
            "layout_style": layout,
            "imagery_focus": imagery_focus,
            "include_images": not any(
                term.casefold() in {"image", "images", "photo", "photography"}
                for term in excluded
            ),
            "excluded_elements": excluded,
            "domain": domain,
        }
        document, page_type, theme = render_page_document(**render_parameters)
        expected_image = None
        if render_parameters["include_images"]:
            expected_image = (
                render_parameters["image_url"]
                if isinstance(render_parameters["image_url"], str)
                and render_parameters["image_url"].strip()
                else curated_image_url(
                    page_type,
                    context,
                    imagery_focus=imagery_focus,
                    excluded_elements=excluded,
                    domain=domain,
                )
            )
        failures = _validate_document(
            document, theme, layout or "balanced", excluded, expected_image
        )
        if failures:
            corrected = dict(render_parameters)
            for key in (
                "project_name", "description", "headline", "features", "values",
                "team", "milestones", "plans", "metrics", "cta_text",
                "custom_instructions",
            ):
                if key in corrected:
                    corrected[key] = _remove_excluded_text(corrected[key], excluded)
            corrected["context"] = _remove_excluded_text(context, excluded)
            corrected["image_url"] = None
            document, page_type, theme = render_page_document(**corrected)
            corrected_expected_image = (
                curated_image_url(
                    page_type,
                    corrected["context"],
                    imagery_focus=imagery_focus,
                    excluded_elements=excluded,
                    domain=domain,
                )
                if corrected["include_images"] else None
            )
            failures = _validate_document(
                document,
                theme,
                layout or "balanced",
                excluded,
                corrected_expected_image,
            )
        if failures:
            return outcome.failed(
                "build_website",
                "generated page did not satisfy its explicit constraints",
                project=name,
                reason=failures[0],
            )
        output_name = name if page_type == "landing" else f"{name}-{page_type}"
        output_path = generate_and_preview_website(output_name, document)
    except Exception as exc:
        return outcome.failed(
            "build_website",
            f"website could not be generated or previewed ({type(exc).__name__})",
            project=name,
        )
    return outcome.done(
        "build_website",
        project=name,
        page_type=page_type,
        theme=theme,
        path=output_path,
        preview_opened=True,
    )


TOOL = {
    "name": "build_website",
    "description": (
        "Build and preview a distinct single-file website page. Infer the "
        "requested page type (landing, about, pricing, contact, dashboard) "
        "from the user's request, or set page_type explicitly. Infer or set "
        "domain to medical, fitness, or general for domain-specific sections "
        "and imagery. Set theme, "
        "layout_style, excluded_elements, imagery_focus, and "
        "custom_instructions explicitly when supplied by the user; these "
        "constraints are validated before the file is saved. "
        "Provide page-specific values/team/milestones/plans/metrics as "
        "appropriate instead of filling every page with landing-page features. "
        "A context-matched curated Unsplash image is included unless imagery "
        "is excluded; image_url may override it only from images.unsplash.com or "
        "images.pexels.com. Generated output goes into the external workspace "
        "and opens in the default browser. Do not separately make file or "
        "browser-control calls."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "project_name": {
                "type": "STRING",
                "description": "Short project or brand name.",
            },
            "page_type": {
                "type": "STRING",
                "enum": list(PAGE_TYPES),
                "description": "Distinct page layout matching the requested purpose.",
            },
            "domain": {
                "type": "STRING",
                "enum": ["medical", "fitness", "general"],
                "description": "Industry/domain. Medical and fitness pages use distinct sections and curated imagery.",
            },
            "design_context": {
                "type": "STRING",
                "description": "The user's product, audience, and design brief. Preserve exact style requests here.",
            },
            "style": {
                "type": "STRING",
                "description": "Explicit aesthetic such as dark futuristic, neon, minimalist, or light.",
            },
            "theme": {
                "type": "STRING",
                "description": "Explicit theme; takes precedence over style.",
            },
            "layout_style": {
                "type": "STRING",
                "enum": list(LAYOUT_STYLES),
                "description": "Required layout variation: balanced, centered, editorial, or wide.",
            },
            "excluded_elements": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Terms or visual elements that must not appear in the rendered page.",
            },
            "imagery_focus": {
                "type": "STRING",
                "description": "Subject for curated imagery, such as people, architecture, nature, or product.",
            },
            "custom_instructions": {
                "type": "STRING",
                "description": "Additional exact user design requirements and constraints.",
            },
            "subheadline": {
                "type": "STRING",
                "description": "Page-specific purpose, mission, offer, or short introduction.",
            },
            "headline": {
                "type": "STRING",
                "description": "Page-specific heading; do not reuse landing-page copy for About or dashboard pages.",
            },
            "features": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Landing page feature highlights.",
            },
            "values": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "About page core values.",
            },
            "team": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "About page team members formatted as Name — Role.",
            },
            "milestones": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "About page timeline milestones.",
            },
            "plans": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Pricing tiers formatted as Name — Price — Summary.",
            },
            "metrics": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Dashboard metrics formatted as Name — Value — Context.",
            },
            "image_url": {
                "type": "STRING",
                "description": "Optional HTTPS image URL hosted on images.unsplash.com or images.pexels.com.",
            },
            "cta_text": {
                "type": "STRING",
                "description": "Landing page call-to-action label.",
            },
            "cta_url": {
                "type": "STRING",
                "description": "Optional HTTP(S) or same-page fragment for the landing page call-to-action.",
            },
        },
        "required": ["project_name"],
    },
    "handler": build_website,
}
