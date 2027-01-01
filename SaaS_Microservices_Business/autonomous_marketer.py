"""Lead research and consent-gated campaign drafting/delivery."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path


class MarketingError(RuntimeError):
    """Raised when campaign data is unsafe or incomplete."""


class AutonomousMarketer:
    def __init__(self, root: str | Path | None = None) -> None:
        package_root = Path(root) if root else Path(__file__).resolve().parent
        self.campaign_dir = (package_root / "marketing_campaigns").resolve()
        self.campaign_dir.mkdir(parents=True, exist_ok=True)

    def research_and_stage(
        self,
        product_name: str,
        problem_solved: str,
        research_provider,
        *,
        limit: int = 25,
    ) -> Path:
        if not callable(research_provider):
            raise MarketingError("A configured, compliant research provider is required.")
        if not 1 <= int(limit) <= 50:
            raise MarketingError("Research limit must be between 1 and 50 organizations.")
        leads = research_provider(product_name, problem_solved, int(limit))
        if not isinstance(leads, list):
            raise MarketingError("Research provider must return an organization list.")
        staged = []
        for lead in leads[:limit]:
            if not isinstance(lead, dict):
                continue
            organization = str(lead.get("organization") or "").strip()[:160]
            need = str(lead.get("business_need") or "").strip()[:500]
            if not organization or not need:
                continue
            staged.append(
                {
                    "organization": organization,
                    "business_need": need,
                    "source": str(lead.get("source") or "")[:300],
                    "contact": None,
                    "draft": (
                        f"Hi {organization} team — I noticed your work may involve "
                        f"{need}. {product_name} is designed to help with "
                        f"{problem_solved}. Would a short, no-obligation demo be useful?"
                    ),
                    "demo_outline": [
                        f"Show the workflow related to: {need}",
                        f"Demonstrate how {product_name} addresses {problem_solved}",
                        "Invite feedback; make no unsupported performance claims",
                    ],
                    "status": "draft",
                }
            )
        campaign_id = re.sub(
            r"[^a-z0-9-]+",
            "-",
            f"{product_name}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}".lower(),
        ).strip("-")
        path = self.campaign_dir / f"{campaign_id}.json"
        path.write_text(
            json.dumps(
                {
                    "id": campaign_id,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "product": str(product_name)[:120],
                    "problem_solved": str(problem_solved)[:500],
                    "leads": staged,
                    "delivery": "draft_only",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return path

    def deliver(
        self,
        campaign_id: str,
        outbound_dispatch,
        *,
        gateway=None,
    ):
        if not callable(outbound_dispatch):
            raise MarketingError(
                "No approved outbound delivery adapter is registered; campaign remains staged."
            )
        campaign = self._load_campaign(campaign_id)
        gateway = gateway or self._action_gateway()
        return gateway.request_confirmed_external(
            "send marketing campaign",
            f"Send {len(campaign['leads'])} individually staged product-demo drafts.",
            lambda: outbound_dispatch(campaign),
        )

    def _load_campaign(self, campaign_id: str) -> dict:
        if not re.fullmatch(r"[a-z0-9-]{1,100}", str(campaign_id or "")):
            raise MarketingError("Invalid campaign identifier.")
        path = self.campaign_dir / f"{campaign_id}.json"
        if not path.is_file():
            raise MarketingError(f"Campaign not found: {campaign_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _action_gateway():
        from core.action_gateway import ActionGateway

        return ActionGateway()
