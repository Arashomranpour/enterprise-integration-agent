"""HubSpot CRM adapter: a drop-in replacement for the mock CRM.

Set CRM_ADAPTER=hubspot and HUBSPOT_ACCESS_TOKEN (a private-app token with crm.objects.contacts.read/write).
It maps HubSpot contacts onto the neutral `Customer` model; the agent never sees HubSpot field names.
Tier and lifetime value come from contact properties you choose (see PROPERTY_MAP).
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from app.adapters.base import (
    Customer,
    IntegrationError,
    InteractionReceipt,
    NotFoundError,
    TransientError,
    ValidationFailed,
)

PROPERTY_MAP = {
    "first_name": "firstname",
    "last_name": "lastname",
    "email": "email",
    "tier": "customer_tier",  # custom property: standard | gold | platinum
    "lifetime_value": "total_revenue",
    "created": "createdate",
}
NOTE_TO_CONTACT_ASSOCIATION = 202  # HubSpot-defined association type: note -> contact


class HubSpotCRMAdapter:
    system = "crm"

    def __init__(
        self,
        access_token: str,
        base_url: str = "https://api.hubapi.com",
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._client_kwargs = dict(
            base_url=base_url,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            async with httpx.AsyncClient(**self._client_kwargs) as client:
                resp = await client.request(method, path, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise TransientError(self.system, f"HubSpot unreachable: {type(exc).__name__}") from exc
        if resp.status_code == 404:
            raise NotFoundError(self.system, f"HubSpot {path} not found")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(self.system, f"HubSpot returned {resp.status_code}")
        if resp.status_code in (400, 409, 422):
            raise ValidationFailed(self.system, f"HubSpot rejected the request ({resp.status_code})")
        if resp.status_code >= 400:
            raise IntegrationError(self.system, f"HubSpot returned {resp.status_code}")
        return resp.json() if resp.content else {}

    @staticmethod
    def _to_customer(obj: dict) -> Customer:
        p = obj.get("properties", {})
        name = " ".join(x for x in (p.get(PROPERTY_MAP["first_name"]), p.get(PROPERTY_MAP["last_name"])) if x)
        tier = (p.get(PROPERTY_MAP["tier"]) or "standard").lower()
        created = p.get(PROPERTY_MAP["created"])
        return Customer(
            id=str(obj["id"]),
            name=name or p.get("email", "Unknown"),
            email=p.get("email", ""),
            tier=tier if tier in ("standard", "gold", "platinum") else "standard",
            lifetime_value=float(p.get(PROPERTY_MAP["lifetime_value"]) or 0),
            customer_since=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
        )

    def _properties(self) -> list[str]:
        return [PROPERTY_MAP[k] for k in ("first_name", "last_name", "email", "tier", "lifetime_value", "created")]

    async def get_customer(self, customer_id: str) -> Customer:
        data = await self._request(
            "GET", f"/crm/v3/objects/contacts/{customer_id}", params={"properties": ",".join(self._properties())}
        )
        return self._to_customer(data)

    async def find_customer_by_email(self, email: str) -> Customer:
        body = {
            "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email.strip()}]}],
            "properties": self._properties(),
            "limit": 1,
        }
        data = await self._request("POST", "/crm/v3/objects/contacts/search", json=body)
        results = data.get("results", [])
        if not results:
            raise NotFoundError(self.system, f"no HubSpot contact with email {email}")
        return self._to_customer(results[0])

    async def log_interaction(self, customer_id: str, summary: str) -> InteractionReceipt:
        body = {
            "properties": {"hs_timestamp": datetime.now(UTC).isoformat(), "hs_note_body": summary},
            "associations": [
                {
                    "to": {"id": customer_id},
                    "types": [
                        {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": NOTE_TO_CONTACT_ASSOCIATION}
                    ],
                }
            ],
        }
        data = await self._request("POST", "/crm/v3/objects/notes", json=body)
        return InteractionReceipt(interaction_id=str(data.get("id")), customer_id=customer_id)
