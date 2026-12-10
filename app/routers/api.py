from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.dependencies import require_api_key, require_user
from app.models.domain import AgencyProfile, CoreProfile, UserProfile
from app.services.agency import ensure_agency
from app.services.identity_merge import ensure_user_for_email
from app.services.job_runner import run_agency_profile_job, run_summarize_job
from app.services.metadata import merge_metadata
from app.services.safe_dict import as_dict
from app.services.redact import redact_user_payload
from app.storage.factory import get_store

router = APIRouter(prefix="/api", tags=["api"])
external_router = APIRouter(
    prefix="/api/v1",
    tags=["external-api"],
    dependencies=[Depends(require_api_key)],
)


@router.get("/me")
def me(user: UserProfile = Depends(require_user)):
    store = get_store()
    agency = store.get_agency(user.agency_id) if user.agency_id else None
    return {
        "user": redact_user_payload(user.model_dump(mode="json")),
        "agency": agency.model_dump(mode="json") if agency else None,
    }


def _dump_user(user: UserProfile) -> dict:
    return redact_user_payload(user.model_dump(mode="json"))


def _dump_agency(agency: AgencyProfile) -> dict:
    return agency.model_dump(mode="json")


def _dump_core_profile(profile: CoreProfile) -> dict:
    return profile.model_dump(mode="json")


def _person_haystack(user: UserProfile) -> str:
    return f"{user.email} {user.display_name or ''} {user.email_domain} {user.user_id}".lower()


def _filter_people(
    users: list[UserProfile],
    *,
    q: str = "",
    agency_id: str = "",
) -> list[UserProfile]:
    needle = q.strip().lower()
    wanted_agency = agency_id.strip().lower()
    matched: list[UserProfile] = []
    for user in users:
        if wanted_agency and (user.agency_id or "").lower() != wanted_agency:
            continue
        if needle and needle not in _person_haystack(user):
            continue
        matched.append(user)
    return matched


def _agency_haystack(agency: AgencyProfile) -> str:
    return f"{agency.agency_id} {agency.domain} {agency.display_name or ''}".lower()


def _agency_from_index(
    agencies: dict[str, AgencyProfile],
    user: UserProfile | None,
    core: CoreProfile | None,
) -> AgencyProfile | None:
    keys: list[str] = []
    if user and user.agency_id:
        keys.append(user.agency_id.lower())
    if user and user.email_domain:
        keys.append(user.email_domain.lower())
    if core and core.email_domain:
        keys.append(core.email_domain.lower())
    for key in keys:
        agency = agencies.get(key)
        if agency:
            return agency
    return None


def _merged_person(
    user: UserProfile | None,
    core: CoreProfile | None,
    agency: AgencyProfile | None,
) -> dict[str, Any]:
    """One person document: generated profile, HiBob core profile, and agency."""
    if user:
        payload = _dump_user(user)
    elif core:
        payload = {
            "user_id": None,
            "email": core.email,
            "email_domain": core.email_domain,
            "display_name": core.display_name,
            "picture_url": None,
            "account_kind": None,
            "google": {},
            "slack": {},
            "hibob": {},
            "internal": {},
            "knowledge_base": {},
            "linkedin": {},
            "hubspot": {},
            "metadata": {},
            "work_profile": {},
            "network_associations": {},
            "slack_connected": False,
            "slack_connect_bypassed": False,
            "agency_id": core.email_domain or None,
            "llm_summary": None,
            "llm_summary_generated_at": None,
            "work_profile_generated_at": None,
            "processing_status": {},
            "created_at": None,
            "updated_at": None,
        }
    else:
        raise HTTPException(status_code=404, detail="Person not found")
    payload["core_profile"] = _dump_core_profile(core) if core else None
    payload["agency"] = _dump_agency(agency) if agency else None
    return payload


def _merged_for_user(user: UserProfile) -> dict[str, Any]:
    store = get_store()
    core = store.get_core_profile_by_email(user.email)
    agency = store.get_agency(user.agency_id) if user.agency_id else None
    if agency is None and user.email_domain:
        agency = store.get_agency(user.email_domain)
    return _merged_person(user, core, agency)


@external_router.get("/users")
def list_external_users(q: str = Query(default="")):
    users = _filter_people(get_store().list_users(), q=q)
    return {"users": [_dump_user(user) for user in users]}


@external_router.get("/users/{user_id}")
def get_external_user(user_id: str):
    user = get_store().get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    agency = get_store().get_agency(user.agency_id) if user.agency_id else None
    return {
        "user": _dump_user(user),
        "agency": _dump_agency(agency) if agency else None,
    }


@external_router.get("/people")
def list_people(
    q: str = Query(default="", description="Match email, name, domain, or user id"),
    agency_id: str = Query(default="", description="Limit to one agency id (email domain)"),
):
    """List generated people. Each item includes core profile and agency when stored."""
    store = get_store()
    cores = {profile.email.lower(): profile for profile in store.list_core_profiles()}
    agencies = {agency.agency_id.lower(): agency for agency in store.list_agencies()}
    people = [
        _merged_person(
            user,
            cores.get(user.email.lower()),
            _agency_from_index(agencies, user, cores.get(user.email.lower())),
        )
        for user in _filter_people(store.list_users(), q=q, agency_id=agency_id)
    ]
    return {"people": people, "count": len(people)}


class PrimePersonRequest(BaseModel):
    email: str = Field(description="Work email to find or create, then build the person and agency profiles")
    display_name: str | None = Field(default=None, description="Name to store when the caller already knows it")


@external_router.post("/people")
async def prime_person(body: PrimePersonRequest):
    """Find or create a person by email, then run the full profile job."""

    try:
        user, created = ensure_user_for_email(
            get_store(),
            body.email,
            display_name=body.display_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await run_summarize_job(user.user_id)
    refreshed = get_store().get_user(user.user_id) or user
    return {
        "created": created,
        "job": {
            "type": "summarize",
            "mode": "inline",
            "state": (refreshed.processing_status or {}).get("state"),
        },
        "person": _merged_for_user(refreshed),
    }


class PrimeAgencyRequest(BaseModel):
    domain: str = Field(description="Email domain such as acme.com. An email address is accepted and its domain is used.")
    display_name: str | None = Field(default=None, description="Agency name to store when the caller already knows it")


@external_router.post("/agencies")
async def prime_agency(body: PrimeAgencyRequest):
    """Find or create an agency by domain, then build its profile and brief."""

    try:
        agency, created = ensure_agency(
            get_store(),
            body.domain,
            display_name=body.display_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await run_agency_profile_job(agency.agency_id)
    refreshed = get_store().get_agency(agency.agency_id) or agency
    return {
        "created": created,
        "job": {"type": "agency_profile", "mode": "inline", "state": "completed"},
        "agency": _dump_agency(refreshed),
    }


@external_router.get("/people/lookup")
def lookup_person(
    email: str = Query(default="", description="Exact email address"),
    name: str = Query(default="", description="Case-insensitive substring of display name"),
):
    """Find people by email or display name. 404 when nothing matches."""
    email_norm = email.strip().lower()
    name_norm = name.strip().lower()
    if not email_norm and not name_norm:
        raise HTTPException(status_code=400, detail="Provide email or name")

    store = get_store()
    if email_norm:
        user = store.get_user_by_email(email_norm)
        core = store.get_core_profile_by_email(email_norm)
        if not user and not core:
            raise HTTPException(status_code=404, detail="Person not found")
        display = ""
        if user and user.display_name:
            display = user.display_name
        elif core and core.display_name:
            display = core.display_name
        if name_norm and name_norm not in display.lower():
            raise HTTPException(status_code=404, detail="Person not found")
        agency = store.get_agency(user.agency_id) if user and user.agency_id else None
        domain = (user.email_domain if user else None) or (core.email_domain if core else None)
        if agency is None and domain:
            agency = store.get_agency(domain)
        return {"people": [_merged_person(user, core, agency)], "count": 1}

    cores = {profile.email.lower(): profile for profile in store.list_core_profiles()}
    agencies = {agency.agency_id.lower(): agency for agency in store.list_agencies()}
    people: list[dict[str, Any]] = []
    seen: set[str] = set()
    for user in store.list_users():
        if name_norm not in (user.display_name or "").lower():
            continue
        core = cores.get(user.email.lower())
        people.append(_merged_person(user, core, _agency_from_index(agencies, user, core)))
        seen.add(user.email.lower())
    for core in cores.values():
        if core.email.lower() in seen:
            continue
        if name_norm not in (core.display_name or "").lower():
            continue
        people.append(
            _merged_person(None, core, _agency_from_index(agencies, None, core))
        )
    if not people:
        raise HTTPException(status_code=404, detail="Person not found")
    return {"people": people, "count": len(people)}


def _user_by_ref(user_ref: str) -> UserProfile:
    store = get_store()
    ref = user_ref.strip()
    if "@" in ref:
        user = store.get_user_by_email(ref.lower())
    else:
        user = store.get_user(ref)
    if not user:
        raise HTTPException(status_code=404, detail="Person not found")
    return user


def _metadata_response(owner: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    return {**owner, "metadata": metadata}


@external_router.get("/people/{user_id}")
def get_person(user_id: str):
    """Return one generated person, with core profile and agency merged in."""
    user = get_store().get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Person not found")
    return {"person": _merged_for_user(user)}


@external_router.get("/people/{user_ref}/metadata")
def get_person_metadata(user_ref: str):
    """Return caller-supplied metadata for a person. user_ref is a user id or email."""
    user = _user_by_ref(user_ref)
    return _metadata_response(
        {"user_id": user.user_id, "email": user.email},
        as_dict(user.metadata),
    )


@external_router.put("/people/{user_ref}/metadata")
def put_person_metadata(
    user_ref: str,
    body: dict[str, Any],
    replace: bool = Query(default=False, description="Replace the stored object instead of merging keys"),
):
    """Merge JSON into a person's metadata. A null value removes that key."""
    user = _user_by_ref(user_ref)
    try:
        user.metadata = merge_metadata(as_dict(user.metadata), body, replace=replace)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    user.touch()
    get_store().save_user(user)
    return _metadata_response(
        {"user_id": user.user_id, "email": user.email},
        as_dict(user.metadata),
    )


@external_router.get("/agencies")
def list_agencies(q: str = Query(default="", description="Match agency id, domain, or display name")):
    """List every stored agency profile."""
    needle = q.strip().lower()
    agencies = get_store().list_agencies()
    if needle:
        agencies = [agency for agency in agencies if needle in _agency_haystack(agency)]
    return {"agencies": [_dump_agency(agency) for agency in agencies], "count": len(agencies)}


@external_router.get("/agencies/{agency_id}")
def get_agency(
    agency_id: str,
    include_members: bool = Query(
        default=True,
        description="Embed redacted generated profiles for member_user_ids",
    ),
):
    """Return one agency. Members are the generated people linked to that agency."""
    store = get_store()
    agency = store.get_agency(agency_id)
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    payload: dict[str, Any] = {"agency": _dump_agency(agency)}
    if include_members:
        cores = {profile.email.lower(): profile for profile in store.list_core_profiles()}
        members = []
        for user_id in agency.member_user_ids:
            user = store.get_user(user_id)
            if not user:
                continue
            core = cores.get(user.email.lower())
            members.append(_merged_person(user, core, agency))
        payload["members"] = members
        payload["member_count_resolved"] = len(members)
    return payload


@external_router.get("/agencies/{agency_id}/metadata")
def get_agency_metadata(agency_id: str):
    """Return caller-supplied metadata for an agency."""
    agency = get_store().get_agency(agency_id.strip().lower())
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    return _metadata_response({"agency_id": agency.agency_id}, as_dict(agency.metadata))


@external_router.put("/agencies/{agency_id}/metadata")
def put_agency_metadata(
    agency_id: str,
    body: dict[str, Any],
    replace: bool = Query(default=False, description="Replace the stored object instead of merging keys"),
):
    """Merge JSON into an agency's metadata. A null value removes that key."""
    store = get_store()
    agency = store.get_agency(agency_id.strip().lower())
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    try:
        agency.metadata = merge_metadata(as_dict(agency.metadata), body, replace=replace)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    agency.touch()
    store.save_agency(agency)
    return _metadata_response({"agency_id": agency.agency_id}, as_dict(agency.metadata))


@external_router.get("/core-profiles")
def list_external_core_profiles(
    q: str = Query(default=""),
    agency_id: str = Query(
        default="",
        description="Limit to core profiles whose email domain matches this agency id",
    ),
):
    profiles = get_store().list_core_profiles(q)
    wanted = agency_id.strip().lower()
    if wanted:
        profiles = [profile for profile in profiles if profile.email_domain.lower() == wanted]
    return {"core_profiles": [_dump_core_profile(profile) for profile in profiles]}


@external_router.get("/core-profiles/{core_id}")
def get_external_core_profile(core_id: str):
    """Return one HiBob core profile and the generated person with the same email, if any."""
    store = get_store()
    profile = store.get_core_profile(core_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Core profile not found")
    generated = store.get_user_by_email(profile.email)
    agency = store.get_agency(generated.agency_id) if generated and generated.agency_id else None
    if agency is None and profile.email_domain:
        agency = store.get_agency(profile.email_domain)
    return {"person": _merged_person(generated, profile, agency)}
