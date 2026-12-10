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


def _view_name(value: str, *, name: str) -> str:
    view = value.strip().lower() or "full"
    if view not in {"full", "card"}:
        raise HTTPException(status_code=400, detail=f"{name} must be full or card")
    return view


def _role_fields(user: UserProfile | None, core: CoreProfile | None) -> tuple[str | None, str | None, str | None]:
    normalized = as_dict(as_dict(user.hibob).get("normalized")) if user else {}
    title = (core.title if core and core.title else None) or normalized.get("title")
    department = (core.department if core and core.department else None) or normalized.get("department")
    site = (core.site if core and core.site else None) or normalized.get("site")
    return title or None, department or None, site or None


def _person_card(user: UserProfile | None, core: CoreProfile | None) -> dict[str, Any]:
    """Roster fields only. Title, department, and site come from HiBob."""
    title, department, site = _role_fields(user, core)
    if user:
        return {
            "user_id": user.user_id,
            "email": user.email,
            "display_name": user.display_name,
            "picture_url": user.picture_url,
            "title": title,
            "department": department,
            "site": site,
        }
    if not core:
        raise HTTPException(status_code=404, detail="Person not found")
    return {
        "user_id": None,
        "email": core.email,
        "display_name": core.display_name,
        "picture_url": None,
        "title": title,
        "department": department,
        "site": site,
    }


def _agency_card(agency: AgencyProfile) -> dict[str, Any]:
    return {
        "agency_id": agency.agency_id,
        "domain": agency.domain,
        "display_name": agency.display_name,
        "member_count": agency.member_count,
    }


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
def list_external_users(
    q: str = Query(default=""),
    view: str = Query(default="full", description="full returns the generated profile. card returns the roster fields."),
):
    chosen = _view_name(view, name="view")
    users = _filter_people(get_store().list_users(), q=q)
    if chosen == "card":
        store = get_store()
        return {"users": [_person_card(user, store.get_core_profile_by_email(user.email)) for user in users]}
    return {"users": [_dump_user(user) for user in users]}


@external_router.get("/users/{user_id}")
def get_external_user(
    user_id: str,
    view: str = Query(default="full", description="full returns the generated profile. card returns the roster fields."),
):
    chosen = _view_name(view, name="view")
    user = get_store().get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if chosen == "card":
        return {"user": _person_card(user, get_store().get_core_profile_by_email(user.email))}
    agency = get_store().get_agency(user.agency_id) if user.agency_id else None
    return {
        "user": _dump_user(user),
        "agency": _dump_agency(agency) if agency else None,
    }


@external_router.get("/people")
def list_people(
    q: str = Query(default="", description="Match email, name, domain, or user id"),
    agency_id: str = Query(default="", description="Limit to one agency id (email domain)"),
    view: str = Query(default="full", description="full returns the merged person. card returns the roster fields."),
):
    """List generated people. card skips enrichment, summaries, and the nested agency."""
    chosen = _view_name(view, name="view")
    store = get_store()
    matched = _filter_people(store.list_users(), q=q, agency_id=agency_id)
    if chosen == "card":
        people = [_person_card(user, store.get_core_profile_by_email(user.email)) for user in matched]
        return {"people": people, "count": len(people), "view": "card"}
    cores = {profile.email.lower(): profile for profile in store.list_core_profiles()}
    agencies = {agency.agency_id.lower(): agency for agency in store.list_agencies()}
    people = [
        _merged_person(
            user,
            cores.get(user.email.lower()),
            _agency_from_index(agencies, user, cores.get(user.email.lower())),
        )
        for user in matched
    ]
    return {"people": people, "count": len(people), "view": "full"}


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
    view: str = Query(default="full", description="full returns the merged person. card returns the roster fields."),
):
    """Find people by email or display name. 404 when nothing matches."""
    chosen = _view_name(view, name="view")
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
        person = _person_card(user, core) if chosen == "card" else _merged_person(user, core, agency)
        return {"people": [person], "count": 1, "view": chosen}

    cores = {profile.email.lower(): profile for profile in store.list_core_profiles()}
    agencies = {agency.agency_id.lower(): agency for agency in store.list_agencies()}
    people: list[dict[str, Any]] = []
    seen: set[str] = set()
    for user in store.list_users():
        if name_norm not in (user.display_name or "").lower():
            continue
        core = cores.get(user.email.lower())
        if chosen == "card":
            people.append(_person_card(user, core))
        else:
            people.append(_merged_person(user, core, _agency_from_index(agencies, user, core)))
        seen.add(user.email.lower())
    for core in cores.values():
        if core.email.lower() in seen:
            continue
        if name_norm not in (core.display_name or "").lower():
            continue
        if chosen == "card":
            people.append(_person_card(None, core))
        else:
            people.append(
                _merged_person(None, core, _agency_from_index(agencies, None, core))
            )
    if not people:
        raise HTTPException(status_code=404, detail="Person not found")
    return {"people": people, "count": len(people), "view": chosen}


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
def get_person(
    user_id: str,
    view: str = Query(default="full", description="full returns the merged person. card returns the roster fields."),
):
    """Return one generated person, with core profile and agency merged in."""
    chosen = _view_name(view, name="view")
    user = get_store().get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Person not found")
    if chosen == "card":
        return {
            "person": _person_card(user, get_store().get_core_profile_by_email(user.email)),
            "view": "card",
        }
    return {"person": _merged_for_user(user), "view": "full"}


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
def list_agencies(
    q: str = Query(default="", description="Match agency id, domain, or display name"),
    view: str = Query(default="full", description="full returns the agency profile. card returns id, domain, name, and member count."),
):
    """List every stored agency profile."""
    chosen = _view_name(view, name="view")
    needle = q.strip().lower()
    agencies = get_store().list_agencies()
    if needle:
        agencies = [agency for agency in agencies if needle in _agency_haystack(agency)]
    rows = [_agency_card(agency) if chosen == "card" else _dump_agency(agency) for agency in agencies]
    return {"agencies": rows, "count": len(rows), "view": chosen}


@external_router.get("/agencies/{agency_id}")
def get_agency(
    agency_id: str,
    include_members: bool = Query(
        default=True,
        description="Embed redacted generated profiles for member_user_ids",
    ),
    members_limit: int | None = Query(
        default=None,
        ge=1,
        le=100,
        description="When set, return only this many members",
    ),
    members_offset: int = Query(default=0, ge=0, description="Members to skip before members_limit"),
    members_q: str = Query(
        default="",
        description="Keep members whose email or display name contains this text",
    ),
    members_view: str = Query(
        default="full",
        description="full embeds the merged person. card returns user_id, email, display_name, picture_url, title, department, and site.",
    ),
):
    """Return one agency. Members are the generated people linked to that agency."""
    chosen_members = _view_name(members_view, name="members_view")
    store = get_store()
    agency = store.get_agency(agency_id)
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    payload: dict[str, Any] = {"agency": _dump_agency(agency)}
    if include_members:
        paging = members_limit is not None or members_offset > 0 or bool(members_q.strip())
        if chosen_members == "card" or paging:
            members, total = _member_page(
                store,
                agency,
                limit=members_limit,
                offset=members_offset,
                query=members_q,
                view=chosen_members,
            )
        else:
            cores = {profile.email.lower(): profile for profile in store.list_core_profiles()}
            members = []
            for user_id in agency.member_user_ids:
                user = store.get_user(user_id)
                if not user:
                    continue
                core = cores.get(user.email.lower())
                members.append(_merged_person(user, core, agency))
            total = len(members)
        payload["members"] = members
        payload["members_view"] = chosen_members
        payload["member_count_resolved"] = len(members)
        payload["member_total"] = total
        payload["members_offset"] = members_offset
    return payload


def _member_page(
    store,
    agency: AgencyProfile,
    *,
    limit: int | None,
    offset: int,
    query: str,
    view: str = "full",
):
    """Merge one slice of an agency's members. The total is the filtered id count."""
    needle = query.strip().lower()
    ids: list[str] = []
    loaded: dict[str, UserProfile] = {}
    for user_id in agency.member_user_ids:
        if not needle:
            ids.append(user_id)
            continue
        user = store.get_roster_user(user_id) if view == "card" else store.get_user(user_id)
        if not user:
            continue
        if view == "card":
            haystack = f"{user.email} {user.display_name or ''}".lower()
        else:
            work = user.work_profile if isinstance(user.work_profile, dict) else {}
            role = str(work.get("primary_role_label") or "")
            haystack = f"{user.email} {user.display_name or ''} {role}".lower()
        if needle in haystack:
            ids.append(user_id)
            loaded[user_id] = user
    total = len(ids)
    window = ids[offset:] if limit is None else ids[offset : offset + limit]
    members = []
    for user_id in window:
        user = loaded.get(user_id)
        if user is None:
            user = store.get_roster_user(user_id) if view == "card" else store.get_user(user_id)
        if not user:
            continue
        if view == "card":
            core = store.get_core_role_by_email(user.email)
            members.append(_person_card(user, core))
        else:
            core = store.get_core_profile_by_email(user.email)
            members.append(_merged_person(user, core, agency))
    return members, total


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
