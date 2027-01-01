"""Semantic page layouts, controlled themes, and curated visual assets."""

from __future__ import annotations

import html

from urllib.parse import urlparse


PAGE_TYPES = ("landing", "about", "pricing", "contact", "dashboard")

_THEMES = {
    "dark_futuristic": {
        "body": "bg-slate-950 text-white",
        "muted": "text-slate-300",
        "subtle": "text-slate-400",
        "accent": "text-cyan-300",
        "button": "bg-cyan-300 text-slate-950 hover:bg-cyan-200",
        "panel": "border border-white/10 bg-white/5",
        "card": "border border-white/10 bg-slate-900/80",
        "header": "border-b border-white/10",
        "footer": "border-t border-white/10",
        "image_overlay": "from-slate-950/10 via-slate-950/20 to-slate-950",
    },
    "minimalist": {
        "body": "bg-white text-slate-900",
        "muted": "text-slate-600",
        "subtle": "text-slate-500",
        "accent": "text-slate-700",
        "button": "bg-slate-900 text-white hover:bg-slate-700",
        "panel": "border border-slate-200 bg-slate-50",
        "card": "border border-slate-200 bg-white",
        "header": "border-b border-slate-200",
        "footer": "border-t border-slate-200",
        "image_overlay": "from-slate-950/0 to-slate-950/50",
    },
    "neon": {
        "body": "bg-zinc-950 text-white",
        "muted": "text-zinc-300",
        "subtle": "text-zinc-400",
        "accent": "text-fuchsia-300",
        "button": "bg-fuchsia-300 text-zinc-950 hover:bg-fuchsia-200",
        "panel": "border border-fuchsia-300/20 bg-fuchsia-300/5",
        "card": "border border-cyan-300/20 bg-zinc-900",
        "header": "border-b border-cyan-300/20",
        "footer": "border-t border-cyan-300/20",
        "image_overlay": "from-zinc-950/10 via-fuchsia-950/20 to-zinc-950",
    },
    "light": {
        "body": "bg-slate-50 text-slate-900",
        "muted": "text-slate-600",
        "subtle": "text-slate-500",
        "accent": "text-indigo-700",
        "button": "bg-indigo-600 text-white hover:bg-indigo-500",
        "panel": "border border-slate-200 bg-white",
        "card": "border border-slate-200 bg-white",
        "header": "border-b border-slate-200",
        "footer": "border-t border-slate-200",
        "image_overlay": "from-slate-950/0 to-slate-950/50",
    },
    "clinical": {
        "body": "bg-sky-50 text-slate-900",
        "muted": "text-slate-600",
        "subtle": "text-slate-500",
        "accent": "text-teal-700",
        "button": "bg-teal-700 text-white hover:bg-teal-800",
        "panel": "border border-sky-200 bg-white",
        "card": "border border-sky-100 bg-white",
        "header": "border-b border-sky-200",
        "footer": "border-t border-sky-200",
        "image_overlay": "from-sky-950/0 to-sky-950/40",
    },
}

LAYOUT_STYLES = ("balanced", "centered", "editorial", "wide")

_ASSETS = {
    "landing": (
        "https://images.unsplash.com/photo-1519389950473-47ba0277781c"
        "?auto=format&fit=crop&w=1400&q=85",
    ),
    "about": (
        "https://images.unsplash.com/photo-1551836022-d5d88e9218df"
        "?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1534528741775-53994a69daeb"
        "?auto=format&fit=crop&w=500&q=85",
        "https://images.unsplash.com/photo-1500648767791-00dcc994a43e"
        "?auto=format&fit=crop&w=500&q=85",
        "https://images.unsplash.com/photo-1531123897727-8f129e1688ce"
        "?auto=format&fit=crop&w=500&q=85",
    ),
    "pricing": (
        "https://images.unsplash.com/photo-1553877522-43269d4ea984"
        "?auto=format&fit=crop&w=1400&q=85",
    ),
    "contact": (
        "https://images.unsplash.com/photo-1497366754035-f200968a6e72"
        "?auto=format&fit=crop&w=1400&q=85",
    ),
    "dashboard": (
        "https://images.unsplash.com/photo-1460925895917-afdab827c52f"
        "?auto=format&fit=crop&w=1400&q=85",
    ),
}

_DEFAULT_FEATURES = [
    "A clear, focused experience built around what matters.",
    "Thoughtful details that make everyday work feel easier.",
    "A flexible foundation that can grow with your goals.",
]


def _clean(value: object, default: str, limit: int = 500) -> str:
    if not isinstance(value, str) or not value.strip():
        value = default
    return html.escape(value.strip()[:limit], quote=True)


def _text_list(value: object, defaults: list[str], limit: int = 6) -> list[str]:
    if not isinstance(value, list):
        value = []
    cleaned = [
        _clean(item, "", 240)
        for item in value[:limit]
        if isinstance(item, str) and item.strip()
    ]
    return cleaned or [_clean(item, "", 240) for item in defaults]


def resolve_page_type(page_type: object = None, context: str = "") -> str:
    if page_type is not None:
        if not isinstance(page_type, str) or page_type.strip().lower() not in PAGE_TYPES:
            raise ValueError(f"page_type must be one of: {', '.join(PAGE_TYPES)}.")
        return page_type.strip().lower()
    text = context.casefold()
    rules = (
        ("pricing", ("pricing", "price comparison", "plans and prices", "subscription plans")),
        ("contact", ("contact page", "contact us", "get in touch", "contact form")),
        ("dashboard", (
            "dashboard", "admin panel", "analytics panel", "control panel",
            "task tracker", "project management", "to-do app", "todo app",
        )),
        ("about", ("about page", "about us", "our story", "company story", "team page")),
    )
    for candidate, terms in rules:
        if any(term in text for term in terms):
            return candidate
    return "landing"


def resolve_theme(style: object = None, context: str = "") -> tuple[str, dict[str, str]]:
    source = style.strip().casefold() if isinstance(style, str) else ""
    if not source:
        source = context.casefold()
    if any(term in source for term in ("minimalist", "minimal", "clean and simple")):
        name = "minimalist"
    elif any(term in source for term in ("neon", "cyberpunk", "vaporwave")):
        name = "neon"
    elif any(term in source for term in ("dark", "futuristic", "sci-fi", "sci fi")):
        name = "dark_futuristic"
    elif any(term in source for term in ("clinical", "medical", "healthcare", "health care")):
        name = "clinical"
    elif any(term in source for term in ("light", "white background", "bright theme")):
        name = "light"
    else:
        name = "light"
    return name, _THEMES[name]


def resolve_domain(domain: object = None, context: str = "") -> str:
    aliases = {
        "medical": "medical",
        "healthcare": "medical",
        "health care": "medical",
        "clinic": "medical",
        "fitness": "fitness",
        "gym": "fitness",
        "general": "general",
    }
    if domain is not None:
        if not isinstance(domain, str) or domain.strip().casefold() not in aliases:
            raise ValueError("domain must be medical, fitness, or general.")
        return aliases[domain.strip().casefold()]
    source = context.casefold()
    if any(term in source for term in (
        "medical", "healthcare", "health care", "clinic", "doctor",
        "physician", "patient", "dentist", "hospital",
    )):
        return "medical"
    if any(term in source for term in (
        "fitness", "gym", "workout", "personal training", "fitness studio",
        "strength training",
    )):
        return "fitness"
    return "general"


def curated_image_url(
    page_type: str,
    context: str = "",
    index: int = 0,
    imagery_focus: str = "",
    excluded_elements: object = None,
    domain: str = "general",
) -> str:
    focus = imagery_focus.casefold()
    exclusions = [
        item.casefold()
        for item in excluded_elements
        if isinstance(item, str)
    ] if isinstance(excluded_elements, list) else []
    avoid_cosmic = any(
        term in excluded
        for excluded in exclusions
        for term in ("space", "earth", "planet", "galaxy", "universe")
    )
    if domain == "medical" or any(
        term in focus for term in ("medical", "clinical", "healthcare", "health")
    ):
        return (
            "https://images.unsplash.com/photo-1576091160399-112ba8d25d1d"
            "?auto=format&fit=crop&w=1400&q=85"
        )
    if domain == "fitness" or any(
        term in focus for term in ("fitness", "gym", "workout", "training")
    ):
        return (
            "https://images.unsplash.com/photo-1534438327276-14e5300c3a48"
            "?auto=format&fit=crop&w=1400&q=85"
        )
    if any(term in focus for term in ("people", "portrait", "team")):
        return _ASSETS["about"][min(index, len(_ASSETS["about"]) - 1)]
    if any(term in focus for term in ("architecture", "building", "interior")):
        return (
            "https://images.unsplash.com/photo-1497366754035-f200968a6e72"
            "?auto=format&fit=crop&w=1400&q=85"
        )
    if any(term in focus for term in ("nature", "plant", "landscape")):
        return (
            "https://images.unsplash.com/photo-1470770841072-f978cf4d019e"
            "?auto=format&fit=crop&w=1400&q=85"
        )
    if any(term in focus for term in ("product", "interface", "dashboard", "data")):
        return _ASSETS["dashboard"][0]
    if not avoid_cosmic and any(
        term in focus for term in ("technology", "tech", "futuristic", "digital", "abstract")
    ):
        return (
            "https://images.unsplash.com/photo-1451187580459-43490279c0fa"
            "?auto=format&fit=crop&w=1400&q=85"
        )
    assets = _ASSETS[page_type]
    if page_type == "landing" and not avoid_cosmic and any(
        word in context.casefold() for word in ("software", "technology", "tech", "ai")
    ):
        return (
            "https://images.unsplash.com/photo-1451187580459-43490279c0fa"
            "?auto=format&fit=crop&w=1400&q=85"
        )
    return assets[min(index, len(assets) - 1)]


def _safe_custom_image(image_url: object) -> str | None:
    if not isinstance(image_url, str) or not image_url.strip():
        return None
    parsed = urlparse(image_url.strip())
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"images.unsplash.com", "images.pexels.com"}
        or parsed.username
        or parsed.password
    ):
        return None
    return image_url.strip()


def _safe_link(value: object, default: str = "#contact") -> str:
    if not isinstance(value, str) or not value.strip():
        return default
    target = value.strip()
    parsed = urlparse(target)
    if target.startswith("#") or (parsed.scheme in {"http", "https"} and parsed.netloc):
        return html.escape(target, quote=True)
    return default


def _image(url: str, alt: str, classes: str = "") -> str:
    return (
        f'<img src="{html.escape(url, quote=True)}" alt="{alt}" '
        f'loading="lazy" class="{classes}">'
    )


def _resolve_layout(layout_style: object) -> str:
    if layout_style is None or (
        isinstance(layout_style, str) and not layout_style.strip()
    ):
        return "balanced"
    if not isinstance(layout_style, str):
        raise ValueError(f"layout_style must be one of: {', '.join(LAYOUT_STYLES)}.")
    value = layout_style.strip().casefold().replace("-", "_").replace(" ", "_")
    aliases = {"standard": "balanced", "split": "balanced", "full_width": "wide"}
    value = aliases.get(value, value)
    if value not in LAYOUT_STYLES:
        raise ValueError(f"layout_style must be one of: {', '.join(LAYOUT_STYLES)}.")
    return value


def _layout_css(layout: str) -> str:
    if layout == "centered":
        return (
            ".jarvis-layout-centered>section:first-child{text-align:center}"
            ".jarvis-layout-centered>section:first-child>div{margin-inline:auto}"
        )
    if layout == "editorial":
        return (
            ".jarvis-layout-editorial>section{max-width:64rem}"
            ".jarvis-layout-editorial h1,.jarvis-layout-editorial h2,"
            ".jarvis-layout-editorial h3{font-family:Georgia,serif;"
            "letter-spacing:-.03em}"
        )
    if layout == "wide":
        return (
            ".jarvis-layout-wide>section{max-width:none;"
            "padding-inline:clamp(1.5rem,5vw,6rem)}"
        )
    return ""


def _cards(items: list[str], theme: dict[str, str]) -> str:
    return "\n".join(
        f'<article class="rounded-2xl p-6 {theme["card"]}">'
        f'<span class="text-sm font-bold {theme["accent"]}">{index:02d}</span>'
        f'<p class="mt-3 leading-7 {theme["muted"]}">{item}</p></article>'
        for index, item in enumerate(items, 1)
    )


def render_page_markup(
    *,
    project_name: str,
    description: str,
    headline: str | None = None,
    page_type: str | None = None,
    style: str | None = None,
    context: str = "",
    features: object = None,
    values: object = None,
    team: object = None,
    milestones: object = None,
    plans: object = None,
    metrics: object = None,
    image_url: object = None,
    cta_text: object = None,
    cta_url: object = None,
    include_api_status: bool = False,
    layout_style: str | None = None,
    imagery_focus: str = "",
    include_images: bool = True,
    excluded_elements: object = None,
    domain: str | None = None,
) -> tuple[str, str, str]:
    """Return unique semantic page markup, inferred page type, and theme name."""
    context = context if isinstance(context, str) else ""
    description_text = description if isinstance(description, str) else ""
    project = _clean(project_name, "New Project", 80)
    summary = _clean(description, "A thoughtful experience, designed around your needs.", 600)
    inference_context = " ".join(
        (context, description_text, project_name, imagery_focus)
    )
    page_type = resolve_page_type(page_type, inference_context)
    domain_name = resolve_domain(domain, inference_context)
    theme_name, theme = resolve_theme(style, context or description_text)
    layout = _resolve_layout(layout_style)
    custom_image = _safe_custom_image(image_url)
    hero_image = custom_image or curated_image_url(
        page_type,
        context or description_text,
        imagery_focus=imagery_focus,
        excluded_elements=excluded_elements,
        domain=domain_name,
    )
    if not include_images:
        hero_image = ""
    def image_panel(url: str, alt: str, image_class: str, panel_class: str) -> str:
        if not include_images or not url:
            return ""
        return (
            f'<div class="{panel_class}">'
            f'{_image(url, alt, image_class)}</div>'
        )
    action_text = _clean(cta_text, "Get started", 80)
    action_url = _safe_link(cta_url)

    heading_and_intro = {
        "landing": ("Make your next move", "A compelling first step toward something better."),
        "about": ("A little about who we are", "The people, purpose, and principles behind our work."),
        "pricing": ("Straightforward plans", "Choose the level of support that fits your next chapter."),
        "contact": ("Let's start a conversation", "Tell us what you are working on and where you want to go."),
        "dashboard": ("Your workspace at a glance", "A clear view of the signals and work that matter today."),
    }
    default_heading, default_intro = heading_and_intro[page_type]
    heading = _clean(headline, default_heading, 140)
    intro = summary if description_text.strip() else _clean(default_intro, default_intro, 500)
    api_badge = (
        '<span class="ml-3 text-xs font-medium opacity-70" id="api-health">'
        'Checking local API…</span>'
        if include_api_status else ""
    )
    header = f"""<header class="mx-auto flex max-w-7xl items-center justify-between px-6 py-6 lg:px-8 {theme["header"]}">
  <a class="text-lg font-extrabold tracking-tight" href="#top">{project}</a>
  <div class="flex items-center">{api_badge}<a href="#page-end" class="ml-4 text-sm font-semibold {theme["accent"]}">Explore</a></div>
</header>"""

    if domain_name == "medical" and page_type == "landing":
        service_items = _text_list(features, [
            "Primary care — Preventive visits and ongoing health support.",
            "Same-week appointments — Timely care when you need it.",
            "Diagnostics — Clear answers with a coordinated care team.",
        ], 6)
        service_markup = "\n".join(
            f'<article class="rounded-2xl p-6 {theme["card"]}">'
            f'<span aria-hidden="true" class="inline-flex h-10 w-10 items-center justify-center rounded-full bg-teal-50 text-teal-700">✚</span>'
            f'<h3 class="mt-4 text-lg font-bold">{item.split(" — ")[0]}</h3>'
            f'<p class="mt-2 leading-7 {theme["muted"]}">{item.split(" — ")[-1]}</p></article>'
            for item in service_items
        )
        sections = f"""<section class="mx-auto grid max-w-7xl items-center gap-10 px-6 py-16 lg:grid-cols-[1.05fr_.95fr] lg:px-8 lg:py-24">
  <div><p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Care that starts with listening</p>
    <h1 class="mt-5 text-5xl font-extrabold tracking-tight sm:text-6xl">{heading}</h1>
    <p class="mt-6 max-w-2xl text-lg leading-8 {theme["muted"]}">{intro}</p>
    <a href="#appointment" class="mt-8 inline-flex rounded-full px-6 py-3 font-semibold {theme["button"]}">Book an appointment</a>
    <p class="mt-4 text-sm {theme["subtle"]}">A welcoming team. Clear next steps. Care centered on you.</p>
  </div>
  {image_panel(hero_image, f"{project} clinical care team", "h-80 w-full object-cover sm:h-[26rem]", "overflow-hidden rounded-[2rem]")}
</section>
<section id="services" class="mx-auto max-w-7xl px-6 py-14 lg:px-8">
  <p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Services</p>
  <h2 class="mt-3 text-3xl font-bold">Care for every step</h2>
  <div class="mt-7 grid gap-4 md:grid-cols-3">{service_markup}</div>
</section>
<section id="appointment" class="mx-auto grid max-w-7xl gap-8 px-6 py-14 lg:grid-cols-[.8fr_1.2fr] lg:px-8">
  <div><p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Your next step</p>
    <h2 class="mt-3 text-3xl font-bold">Request an appointment</h2>
    <p class="mt-4 leading-7 {theme["muted"]}">{summary}</p>
    <p class="mt-5 text-sm {theme["subtle"]}">For emergencies, contact local emergency services.</p>
  </div>
  <form id="appointment-form" class="grid gap-4 rounded-3xl p-7 sm:grid-cols-2 {theme["panel"]}">
    <label class="text-sm font-semibold">Your name<input required name="name" autocomplete="name" class="mt-2 w-full rounded-xl border border-sky-200 bg-transparent px-4 py-3"></label>
    <label class="text-sm font-semibold">Email address<input required type="email" name="email" autocomplete="email" class="mt-2 w-full rounded-xl border border-sky-200 bg-transparent px-4 py-3"></label>
    <label class="text-sm font-semibold">Preferred date<input type="date" name="date" class="mt-2 w-full rounded-xl border border-sky-200 bg-transparent px-4 py-3"></label>
    <label class="text-sm font-semibold">Area of care<select name="service" class="mt-2 w-full rounded-xl border border-sky-200 bg-white px-4 py-3"><option>Primary care</option><option>Diagnostics</option><option>Follow-up</option></select></label>
    <button class="rounded-full px-6 py-3 font-semibold sm:col-span-2 {theme["button"]}" type="submit">Request a visit</button>
    <p id="appointment-status" role="status" class="text-sm {theme["muted"]} sm:col-span-2"></p>
  </form>
</section>"""
    elif domain_name == "fitness" and page_type == "landing":
        class_items = _text_list(features, [
            "Strength — Coaching and progressive training for every level.",
            "Conditioning — Build stamina with focused group sessions.",
            "Mobility — Move confidently with guided recovery work.",
        ], 6)
        class_markup = "\n".join(
            f'<article class="rounded-2xl p-6 {theme["card"]}">'
            f'<span class="text-sm font-bold uppercase tracking-[.15em] {theme["accent"]}">Training</span>'
            f'<h3 class="mt-3 text-lg font-bold">{item.split(" — ")[0]}</h3>'
            f'<p class="mt-2 leading-7 {theme["muted"]}">{item.split(" — ")[-1]}</p></article>'
            for item in class_items
        )
        sections = f"""<section class="mx-auto grid max-w-7xl items-center gap-10 px-6 py-16 lg:grid-cols-[.95fr_1.05fr] lg:px-8 lg:py-24">
  {image_panel(hero_image, f"{project} training floor", "h-80 w-full object-cover sm:h-[28rem]", "order-2 overflow-hidden rounded-[2rem] lg:order-1")}
  <div class="lg:order-2"><p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Train with purpose</p>
    <h1 class="mt-5 text-5xl font-extrabold tracking-tight sm:text-6xl">{heading}</h1>
    <p class="mt-6 text-lg leading-8 {theme["muted"]}">{intro}</p>
    <a href="#membership" class="mt-8 inline-flex rounded-full px-6 py-3 font-semibold {theme["button"]}">Explore membership</a>
    <p class="mt-4 text-sm {theme["subtle"]}">Coaching, community, and a plan that fits your goals.</p>
  </div>
</section>
<section id="training" class="mx-auto max-w-7xl px-6 py-14 lg:px-8">
  <p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Find your session</p>
  <h2 class="mt-3 text-3xl font-bold">Training built around you</h2>
  <div class="mt-7 grid gap-4 md:grid-cols-3">{class_markup}</div>
</section>
<section id="membership" class="mx-6 my-12 rounded-[2rem] p-9 text-center {theme["panel"]}">
  <h2 class="text-3xl font-bold">Ready for your first session?</h2>
  <p class="mx-auto mt-3 max-w-xl {theme["muted"]}">{summary}</p>
  <a href="{action_url}" class="mt-6 inline-flex rounded-full px-6 py-3 font-semibold {theme["button"]}">{action_text}</a>
</section>"""
    elif page_type == "landing":
        feature_items = _text_list(features, _DEFAULT_FEATURES, 6)
        sections = f"""<section class="mx-auto grid max-w-7xl items-center gap-12 px-6 py-20 lg:grid-cols-[1.05fr_.95fr] lg:px-8 lg:py-28">
  <div><p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">{project}</p>
    <h1 class="mt-5 text-5xl font-extrabold tracking-tight sm:text-7xl">{heading}</h1>
    <p class="mt-6 max-w-2xl text-lg leading-8 {theme["muted"]}">{intro}</p>
    <a href="#features" class="mt-9 inline-flex rounded-full px-6 py-3 font-semibold {theme["button"]}">Discover more</a>
  </div>
  {image_panel(hero_image, f"{project} visual", "h-80 w-full object-cover sm:h-[28rem]", f'overflow-hidden rounded-[2rem] {theme["panel"]}')}
</section>
<section id="features" class="mx-auto max-w-7xl px-6 py-16 lg:px-8">
  <p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Why {project}</p>
  <h2 class="mt-3 text-3xl font-bold">A better way to move forward</h2>
  <div class="mt-8 grid gap-4 md:grid-cols-3">{_cards(feature_items, theme)}</div>
</section>
<section id="contact" class="mx-6 my-16 rounded-[2rem] p-10 text-center {theme["panel"]}">
  <h2 class="text-3xl font-bold">Ready when you are</h2><p class="mx-auto mt-3 max-w-xl {theme["muted"]}">{summary}</p>
  <a href="{action_url}" class="mt-6 inline-flex rounded-full px-6 py-3 font-semibold {theme["button"]}">{action_text}</a>
</section>"""
    elif page_type == "about":
        value_items = _text_list(values, [
            "Lead with curiosity and listen before we build.",
            "Make useful things with care and accountability.",
            "Grow through honest collaboration and shared learning.",
        ], 6)
        team_items = _text_list(team, [
            "Alex Morgan — Founder & product",
            "Jordan Lee — Engineering lead",
            "Sam Rivera — Community & operations",
        ], 3)
        milestone_items = _text_list(milestones, [
            "2021 · A small idea became a shared mission.",
            "2023 · Our first community of customers joined.",
            "Today · We keep building with the people we serve.",
        ], 5)
        team_markup = "\n".join(
            f'<article class="overflow-hidden rounded-2xl {theme["card"]}">'
            f'{image_panel(curated_image_url("about", context, index + 1, imagery_focus, excluded_elements, domain_name), item.split(" — ")[0], "h-64 w-full object-cover", "overflow-hidden")}'
            f'<div class="p-5"><h3 class="font-bold">{item.split(" — ")[0]}</h3>'
            f'<p class="mt-1 text-sm {theme["muted"]}">{item.split(" — ")[-1] if " — " in item else "Team member"}</p></div></article>'
            for index, item in enumerate(team_items)
        )
        sections = f"""<section class="mx-auto grid max-w-7xl items-center gap-12 px-6 py-20 lg:grid-cols-2 lg:px-8">
  <div><p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Our story</p>
    <h1 class="mt-5 text-5xl font-extrabold tracking-tight sm:text-6xl">{heading}</h1>
    <p class="mt-6 text-lg leading-8 {theme["muted"]}">{intro}</p>
    <div class="mt-8 rounded-2xl p-6 {theme["panel"]}"><p class="text-xs font-bold uppercase tracking-[.2em] {theme["accent"]}">Our mission</p>
      <p class="mt-3 text-xl font-semibold leading-8">{summary}</p></div>
  </div>{image_panel(hero_image, f"{project} team collaborating", "h-96 w-full object-cover", "overflow-hidden rounded-[2rem]")}
</section>
<section class="mx-auto max-w-7xl px-6 py-14 lg:px-8"><h2 class="text-3xl font-bold">The values we work by</h2>
  <div class="mt-7 grid gap-4 md:grid-cols-3">{_cards(value_items, theme)}</div>
</section>
<section class="mx-auto max-w-7xl px-6 py-14 lg:px-8"><h2 class="text-3xl font-bold">Meet the people</h2>
  <div class="mt-7 grid gap-5 sm:grid-cols-2 lg:grid-cols-3">{team_markup}</div>
</section>
<section class="mx-auto max-w-4xl px-6 py-14 lg:px-8"><h2 class="text-3xl font-bold">Milestones along the way</h2>
  <ol class="mt-7 space-y-4">{''.join(f'<li class="rounded-xl border-l-2 px-5 py-3 {theme["panel"]}">{item}</li>' for item in milestone_items)}</ol>
</section>"""
    elif page_type == "pricing":
        plan_items = _text_list(plans, [
            "Starter — $0 / month — A clear place to begin",
            "Growth — $24 / month — More tools for growing teams",
            "Scale — Let's talk — Flexible support for larger needs",
        ], 3)
        plan_markup = "\n".join(
            f'<article class="rounded-3xl p-7 {theme["card"]}">'
            f'<p class="text-sm font-bold uppercase tracking-wider {theme["accent"]}">{item.split(" — ")[0]}</p>'
            f'<h3 class="mt-5 text-3xl font-extrabold">{item.split(" — ")[1] if " — " in item else "Flexible"}</h3>'
            f'<p class="mt-4 leading-7 {theme["muted"]}">{item.split(" — ")[-1]}</p>'
            f'<a href="#page-end" class="mt-7 inline-flex rounded-full px-5 py-2.5 font-semibold {theme["button"]}">Choose plan</a></article>'
            for item in plan_items
        )
        sections = f"""<section class="mx-auto max-w-7xl px-6 py-16 text-center lg:px-8">
  <p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Plans for every stage</p>
  <h1 class="mt-4 text-5xl font-extrabold tracking-tight sm:text-6xl">{heading}</h1>
  <p class="mx-auto mt-5 max-w-2xl text-lg {theme["muted"]}">{intro}</p>
  {image_panel(hero_image, f"{project} pricing and planning", "h-56 w-full object-cover", "mt-12 overflow-hidden rounded-3xl")}
  <div class="mt-10 grid gap-5 text-left md:grid-cols-3">{plan_markup}</div>
</section>
<section class="mx-auto max-w-4xl px-6 py-14 text-center"><h2 class="text-2xl font-bold">Need a tailored fit?</h2>
  <p class="mt-3 {theme["muted"]}">{summary}</p><a href="#page-end" class="mt-5 inline-flex rounded-full px-6 py-3 font-semibold {theme["button"]}">Talk to our team</a>
</section>"""
    elif page_type == "contact":
        sections = f"""<section class="mx-auto grid max-w-7xl gap-12 px-6 py-20 lg:grid-cols-2 lg:px-8">
  <div><p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Contact</p>
    <h1 class="mt-5 text-5xl font-extrabold tracking-tight sm:text-6xl">{heading}</h1>
    <p class="mt-6 text-lg leading-8 {theme["muted"]}">{intro}</p>
    {image_panel(hero_image, f"{project} welcoming workspace", "h-64 w-full object-cover", "mt-8 overflow-hidden rounded-3xl")}
    <p class="mt-6 {theme["muted"]}">Share a few details and the {project} team will follow up.</p>
  </div>
  <form id="contact-form" class="space-y-5 rounded-3xl p-7 {theme["panel"]}">
    <label class="block text-sm font-semibold">Your name<input required name="name" class="mt-2 w-full rounded-xl border border-slate-400/30 bg-transparent px-4 py-3" placeholder="Name"></label>
    <label class="block text-sm font-semibold">Email address<input required type="email" name="email" class="mt-2 w-full rounded-xl border border-slate-400/30 bg-transparent px-4 py-3" placeholder="you@example.com"></label>
    <label class="block text-sm font-semibold">How can we help?<textarea required name="message" rows="5" class="mt-2 w-full rounded-xl border border-slate-400/30 bg-transparent px-4 py-3" placeholder="Tell us a little about it"></textarea></label>
    <button class="rounded-full px-6 py-3 font-semibold {theme["button"]}" type="submit">Send message</button>
    <p id="form-status" role="status" class="text-sm {theme["muted"]}"></p>
  </form>
</section>"""
    else:
        metric_items = _text_list(metrics, [
            "Active projects — 12 — +8% this month",
            "Tasks completed — 84 — On track",
            "Team capacity — 76% — 4 people active",
            "Upcoming milestones — 3 — Next 7 days",
        ], 4)
        metric_markup = "\n".join(
            f'<article class="rounded-2xl p-6 {theme["card"]}"><p class="text-sm {theme["muted"]}">{item.split(" — ")[0]}</p>'
            f'<p class="mt-3 text-3xl font-extrabold">{item.split(" — ")[1] if " — " in item else "—"}</p>'
            f'<p class="mt-2 text-sm {theme["accent"]}">{item.split(" — ")[-1]}</p></article>'
            for item in metric_items
        )
        sections = f"""<section class="mx-auto max-w-7xl px-6 py-14 lg:px-8">
  <div class="flex flex-wrap items-end justify-between gap-6"><div>
    <p class="text-sm font-bold uppercase tracking-[.2em] {theme["accent"]}">Overview</p>
    <h1 class="mt-3 text-4xl font-extrabold tracking-tight sm:text-5xl">{heading}</h1>
    <p class="mt-4 max-w-2xl {theme["muted"]}">{intro}</p>
  </div><div class="flex items-center gap-3"><span class="h-2.5 w-2.5 rounded-full bg-emerald-400"></span><span class="text-sm {theme["muted"]}">All systems operational</span></div></div>
  {image_panel(hero_image, f"{project} analytics overview", "h-52 w-full object-cover", "mt-9 overflow-hidden rounded-3xl")}
  <div class="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">{metric_markup}</div>
  <section class="mt-10 grid gap-5 lg:grid-cols-[1.4fr_.6fr]">
    <article class="rounded-2xl p-7 {theme["panel"]}"><h2 class="text-xl font-bold">Recent activity</h2>
      <ul class="mt-5 space-y-4 {theme["muted"]}"><li>Product roadmap updated <span class="float-right text-sm">Today</span></li><li>Design review completed <span class="float-right text-sm">Yesterday</span></li><li>New milestone added <span class="float-right text-sm">This week</span></li></ul></article>
    <article class="rounded-2xl p-7 {theme["panel"]}"><h2 class="text-xl font-bold">Next up</h2><p class="mt-4 leading-7 {theme["muted"]}">{summary}</p><a href="#page-end" class="mt-5 inline-flex rounded-full px-5 py-2.5 font-semibold {theme["button"]}">View workspace</a></article>
  </section>
</section>"""

    contact_script = (
        """<script>
document.querySelector("#contact-form")?.addEventListener("submit", event => {
  event.preventDefault();
  document.querySelector("#form-status").textContent =
    "Thanks — this demo form is ready to connect to your contact service.";
});
</script>"""
        if page_type == "contact" else ""
    )
    appointment_script = (
        """<script>
document.querySelector("#appointment-form")?.addEventListener("submit", event => {
  event.preventDefault();
  document.querySelector("#appointment-status").textContent =
    "Request captured for this local demo. Connect the form to a scheduling service to accept bookings.";
});
</script>"""
        if domain_name == "medical" and page_type == "landing" else ""
    )
    api_script = (
        """<script>
fetch("/api/health").then(response => response.json()).then(data => {
  const badge = document.querySelector("#api-health");
  if (badge) badge.textContent = data.ok ? "API connected" : "API unavailable";
}).catch(() => {
  const badge = document.querySelector("#api-health");
  if (badge) badge.textContent = "Local preview";
});
</script>"""
        if include_api_status else ""
    )
    markup = (
        f'<div id="top" class="min-h-screen {theme["body"]}">'
        f'{header}<main class="jarvis-layout-{layout}" data-layout="{layout}" data-domain="{domain_name}">{sections}</main>'
        f'<footer id="page-end" class="px-6 py-8 {theme["footer"]}"><div class="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 text-sm {theme["subtle"]}">'
        f'<span class="font-semibold">{project}</span><span>{page_type.title()} · Built for what matters</span></div></footer>'
        f'{contact_script}{appointment_script}{api_script}</div>'
    )
    return markup, page_type, theme_name


def render_page_document(**kwargs) -> tuple[str, str, str]:
    """Render a complete, responsive HTML document for a selected page."""
    markup, page_type, theme_name = render_page_markup(**kwargs)
    project = _clean(kwargs.get("project_name"), "New Project", 80)
    title = _clean(
        kwargs.get("headline"),
        f"{page_type.title()} | {project}",
        140,
    )
    document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#0f172a">
  <title>{title}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <script src="https://cdn.tailwindcss.com"></script>
  <style>body{{font-family:Inter,ui-sans-serif,system-ui,sans-serif}}{_layout_css(_resolve_layout(kwargs.get("layout_style")))}</style>
</head>
<body class="{_THEMES[theme_name]['body']}">{markup}</body>
</html>"""
    return document, page_type, theme_name
