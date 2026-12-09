"""Read HubSpot CRM contacts and their company by email. Never writes to HubSpot."""

from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings

CONTACT_PROPERTIES = [
    "email",
    "firstname",
    "lastname",
    "jobtitle",
    "company",
    "phone",
    "mobilephone",
    "city",
    "state",
    "country",
    "website",
    "lifecyclestage",
    "hs_lead_status",
    "hs_linkedin_url",
    "linkedin_url",
    "associatedcompanyid",
    "hubspot_owner_id",
    "notes_last_contacted",
]

COMPANY_PROPERTIES = [
    "name",
    "domain",
    "industry",
    "description",
    "numberofemployees",
    "city",
    "state",
    "country",
    "website",
    "type",
    "lifecyclestage",
]


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_contact(
    contact: dict[str, Any],
    *,
    company: dict[str, Any] | None = None,
) -> dict[str, Any]:
    props = contact.get("properties") if isinstance(contact.get("properties"), dict) else {}
    first = _clean(props.get("firstname"))
    last = _clean(props.get("lastname"))
    name = " ".join(part for part in (first, last) if part) or None
    company_props = company.get("properties") if isinstance(company, dict) else {}
    company_props = company_props if isinstance(company_props, dict) else {}
    return {
        "status": "ok",
        "contact_id": _clean(contact.get("id")),
        "email": _clean(props.get("email")),
        "first_name": first,
        "last_name": last,
        "name": name,
        "title": _clean(props.get("jobtitle")),
        "company_name": _clean(company_props.get("name")) or _clean(props.get("company")),
        "phone": _clean(props.get("phone")) or _clean(props.get("mobilephone")),
        "city": _clean(props.get("city")),
        "state": _clean(props.get("state")),
        "country": _clean(props.get("country")),
        "website": _clean(props.get("website")),
        "lifecycle_stage": _clean(props.get("lifecyclestage")),
        "lead_status": _clean(props.get("hs_lead_status")),
        "linkedin_url": _clean(props.get("hs_linkedin_url")) or _clean(props.get("linkedin_url")),
        "owner_id": _clean(props.get("hubspot_owner_id")),
        "last_contacted": _clean(props.get("notes_last_contacted")),
        "company": {
            "company_id": _clean(company.get("id")) if isinstance(company, dict) else None,
            "name": _clean(company_props.get("name")),
            "domain": _clean(company_props.get("domain")),
            "industry": _clean(company_props.get("industry")),
            "description": _clean(company_props.get("description")),
            "employee_count": _clean(company_props.get("numberofemployees")),
            "city": _clean(company_props.get("city")),
            "state": _clean(company_props.get("state")),
            "country": _clean(company_props.get("country")),
            "website": _clean(company_props.get("website")),
            "type": _clean(company_props.get("type")),
            "lifecycle_stage": _clean(company_props.get("lifecyclestage")),
        }
        if company
        else None,
    }


class HubSpotClient:
    def __init__(self, settings: Settings) -> None:
        self.token = settings.hubspot_api_key.strip()
        self.base = "https://api.hubapi.com"

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    async def find_by_email(self, email: str) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "not_configured"}
        normalized = email.strip().lower()
        async with httpx.AsyncClient(timeout=20.0) as client:
            contact = await self._search_contact(client, normalized)
            if contact is None:
                return {"status": "not_found", "email": normalized}
            if "status" in contact and contact.get("id") is None:
                return contact
            company = await self._primary_company(client, str(contact.get("id")))
        payload = normalize_contact(contact, company=company)
        payload["email"] = payload.get("email") or normalized
        return payload

    async def _search_contact(self, client: httpx.AsyncClient, email: str) -> dict[str, Any] | None:
        response = await client.post(
            f"{self.base}/crm/v3/objects/contacts/search",
            headers=self._headers(),
            json={
                "filterGroups": [
                    {
                        "filters": [
                            {"propertyName": "email", "operator": "EQ", "value": email},
                        ]
                    },
                    {
                        "filters": [
                            {
                                "propertyName": "hs_additional_emails",
                                "operator": "CONTAINS_TOKEN",
                                "value": email,
                            }
                        ]
                    },
                ],
                "properties": CONTACT_PROPERTIES,
                "limit": 5,
            },
        )
        if response.status_code in (401, 403):
            return {"status": "error", "message": f"HubSpot unauthorized ({response.status_code})"}
        if response.status_code >= 400:
            return {"status": "error", "message": response.text[:300]}
        results = response.json().get("results") or []
        if not results:
            return None
        exact = [
            row
            for row in results
            if str((row.get("properties") or {}).get("email") or "").strip().lower() == email
        ]
        return exact[0] if exact else results[0]

    async def _primary_company(self, client: httpx.AsyncClient, contact_id: str) -> dict[str, Any] | None:
        response = await client.get(
            f"{self.base}/crm/v4/objects/contacts/{contact_id}/associations/companies",
            headers=self._headers(),
        )
        if response.status_code >= 400:
            return None
        rows = response.json().get("results") or []
        if not rows:
            return None
        company_id = str(rows[0].get("toObjectId") or "")
        if not company_id:
            return None
        company = await client.get(
            f"{self.base}/crm/v3/objects/companies/{company_id}",
            headers=self._headers(),
            params={"properties": ",".join(COMPANY_PROPERTIES)},
        )
        if company.status_code >= 400:
            return None
        return company.json()
