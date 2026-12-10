"""Collapse profiles that share an email into one user.

A Google Workspace migration issues a new subject id for the same person.
The stored profile stays keyed by the surviving user id. The other id remains
as an alias so existing sessions and links still resolve.
"""

from __future__ import annotations

import logging
from typing import Any

from app.models.domain import AgencyProfile, UserProfile, utc_now
from app.services.agency import domain_from_email, ensure_user_agency
from app.services.provisional_user import merge_provisional_into_member, provisional_user_id_for_email
from app.services.safe_dict import as_dict
from app.storage.base import ProfileStore

logger = logging.getLogger(__name__)

_ID_KEYS = {"other_user_id", "mtp_user_id", "discovered_by_user_id"}
_STATUS_RANK = {"ok": 3, "low_confidence": 2, "forbidden": 1, "error": 1, "partial": 1}


def _status_rank(blob: dict[str, Any]) -> int:
    return _STATUS_RANK.get(str(blob.get("status") or ""), 0)


def _rewrite_ids(value: Any, old_id: str, new_id: str) -> Any:
    if isinstance(value, dict):
        rewritten: dict[str, Any] = {}
        for key, item in value.items():
            if key in _ID_KEYS and item == old_id:
                rewritten[key] = new_id
            else:
                rewritten[key] = _rewrite_ids(item, old_id, new_id)
        return rewritten
    if isinstance(value, list):
        return [_rewrite_ids(item, old_id, new_id) for item in value]
    return value


def _richness(user: UserProfile) -> tuple[int, float]:
    google = as_dict(user.google)
    calendar = as_dict(google.get("calendar"))
    slack = as_dict(as_dict(user.slack).get("enriched"))
    edges = as_dict(user.network_associations).get("edges") or []
    edge_count = len(edges) if isinstance(edges, list) else 0
    score = 0
    if user.account_kind == "member":
        score += 100
    if user.slack_connected or slack:
        score += 50
    if calendar.get("status") == "ok":
        score += 40
    score += min(edge_count, 40)
    if as_dict(user.hibob).get("status") == "ok":
        score += 15
    if as_dict(user.linkedin).get("status") == "ok":
        score += 10
    if user.llm_summary and "Generated without Bedrock" not in user.llm_summary:
        score += 5
    created = user.created_at.timestamp() if user.created_at else 0
    return (score, -created)


def _subject_ids(*blobs: dict[str, Any], user_ids: list[str]) -> list[str]:
    found: list[str] = []
    for blob in blobs:
        for subject in blob.get("subject_ids") or []:
            text = str(subject)
            if text and text not in found:
                found.append(text)
        subject = as_dict(blob.get("openid")).get("sub")
        if subject and str(subject) not in found:
            found.append(str(subject))
    for user_id in user_ids:
        if user_id and not user_id.startswith("prov_") and user_id not in found:
            found.append(user_id)
    return found


def _merge_google(primary: UserProfile, secondary: UserProfile) -> dict[str, Any]:
    base = as_dict(primary.google)
    extra = as_dict(secondary.google)
    merged = dict(base)
    for key in ("people", "calendar"):
        if _status_rank(as_dict(extra.get(key))) > _status_rank(as_dict(merged.get(key))):
            merged[key] = extra[key]
    primary_oauth = as_dict(base.get("_oauth"))
    secondary_oauth = as_dict(extra.get("_oauth"))
    chosen = dict(primary_oauth)
    secondary_is_newer = secondary.updated_at >= primary.updated_at
    if secondary_is_newer and (secondary_oauth.get("access_token") or secondary_oauth.get("refresh_token")):
        chosen = dict(secondary_oauth)
        if not chosen.get("refresh_token") and primary_oauth.get("refresh_token"):
            chosen["refresh_token"] = primary_oauth["refresh_token"]
    elif not chosen.get("refresh_token") and secondary_oauth.get("refresh_token"):
        chosen["refresh_token"] = secondary_oauth["refresh_token"]
    if chosen:
        merged["_oauth"] = chosen
    if secondary_is_newer and extra.get("openid"):
        merged["openid"] = extra["openid"]
    merged["subject_ids"] = _subject_ids(base, extra, merged, user_ids=[primary.user_id, secondary.user_id])
    merged_from = [str(item) for item in (base.get("merged_from") or [])]
    for user_id in list(extra.get("merged_from") or []) + [secondary.user_id]:
        if user_id and str(user_id) not in merged_from:
            merged_from.append(str(user_id))
    merged["merged_from"] = merged_from
    for key, value in extra.items():
        if key.startswith("discovered_") and key not in merged:
            merged[key] = value
    return merged


def _prefer_blob(primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
    if _status_rank(secondary) > _status_rank(primary):
        return secondary
    if not primary and secondary:
        return secondary
    return primary


def _confidence(user: UserProfile) -> float:
    try:
        return float(as_dict(user.work_profile).get("confidence") or -1)
    except (TypeError, ValueError):
        return -1


def _union_edges(primary: UserProfile, secondary: UserProfile, drop_ids: set[str]) -> dict[str, Any]:
    combined = as_dict(primary.network_associations)
    edges: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in (primary.network_associations, secondary.network_associations):
        raw = as_dict(source).get("edges") or []
        if not isinstance(raw, list):
            continue
        for edge in raw:
            if not isinstance(edge, dict):
                continue
            other_id = str(edge.get("other_user_id") or "")
            if not other_id or other_id in drop_ids or other_id in seen:
                continue
            seen.add(other_id)
            edges.append(dict(edge))
    if not edges and not combined:
        return as_dict(primary.network_associations)
    combined["edges"] = edges
    return combined


def _dedupe_edges(associations: dict[str, Any]) -> dict[str, Any]:
    raw = associations.get("edges") or []
    if not isinstance(raw, list):
        return associations
    best: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for edge in raw:
        if not isinstance(edge, dict):
            continue
        other_id = str(edge.get("other_user_id") or "")
        if not other_id:
            continue
        current = best.get(other_id)
        if current is None:
            best[other_id] = dict(edge)
            order.append(other_id)
            continue
        if int(edge.get("closeness_score") or 0) > int(current.get("closeness_score") or 0):
            best[other_id] = dict(edge)
    associations = dict(associations)
    associations["edges"] = [best[other_id] for other_id in order]
    return associations


def _rewrite_user_refs(user: UserProfile, old_id: str, new_id: str) -> bool:
    changed = False
    for field in (
        "google",
        "slack",
        "hibob",
        "internal",
        "knowledge_base",
        "linkedin",
        "hubspot",
        "metadata",
        "work_profile",
        "network_associations",
        "processing_status",
    ):
        current = getattr(user, field)
        rewritten = _rewrite_ids(current, old_id, new_id)
        if field == "network_associations" and isinstance(rewritten, dict):
            rewritten = _dedupe_edges(rewritten)
        if rewritten != current:
            setattr(user, field, rewritten)
            changed = True
    return changed


def _rewrite_agency_members(agency: AgencyProfile, old_id: str, new_id: str) -> bool:
    if old_id not in agency.member_user_ids and new_id in agency.member_user_ids:
        return False
    updated: list[str] = []
    for user_id in agency.member_user_ids:
        replacement = new_id if user_id == old_id else user_id
        if replacement not in updated:
            updated.append(replacement)
    if updated == agency.member_user_ids:
        return False
    agency.member_user_ids = updated
    agency.member_count = len(updated)
    return True


def fold_user_into(store: ProfileStore, survivor: UserProfile, other: UserProfile) -> UserProfile:
    """Copy other's useful data onto survivor, then point other's id at survivor."""

    if survivor.user_id == other.user_id:
        return survivor

    survivor.google = _merge_google(survivor, other)
    if other.slack_connected and not survivor.slack_connected:
        survivor.slack = as_dict(other.slack)
        survivor.slack_connected = True
    survivor.slack_connect_bypassed = survivor.slack_connect_bypassed or other.slack_connect_bypassed
    survivor.hibob = _prefer_blob(as_dict(survivor.hibob), as_dict(other.hibob))
    survivor.internal = _prefer_blob(as_dict(survivor.internal), as_dict(other.internal))
    survivor.knowledge_base = _prefer_blob(as_dict(survivor.knowledge_base), as_dict(other.knowledge_base))
    survivor.linkedin = _prefer_blob(as_dict(survivor.linkedin), as_dict(other.linkedin))
    survivor.hubspot = _prefer_blob(as_dict(survivor.hubspot), as_dict(other.hubspot))
    survivor.metadata = {**as_dict(other.metadata), **as_dict(survivor.metadata)}
    if _confidence(other) > _confidence(survivor):
        survivor.work_profile = as_dict(other.work_profile)
        survivor.work_profile_generated_at = other.work_profile_generated_at
    if not survivor.llm_summary and other.llm_summary:
        survivor.llm_summary = other.llm_summary
        survivor.llm_summary_generated_at = other.llm_summary_generated_at
    survivor.network_associations = _union_edges(survivor, other, {survivor.user_id, other.user_id})
    if not survivor.display_name and other.display_name:
        survivor.display_name = other.display_name
    if not survivor.picture_url and other.picture_url:
        survivor.picture_url = other.picture_url
    if not survivor.agency_id and other.agency_id:
        survivor.agency_id = other.agency_id
    if other.created_at and survivor.created_at and other.created_at < survivor.created_at:
        survivor.created_at = other.created_at

    for user in store.list_users():
        if user.user_id == other.user_id:
            continue
        target = survivor if user.user_id == survivor.user_id else user
        if _rewrite_user_refs(target, other.user_id, survivor.user_id) and target is not survivor:
            store.save_user(target)

    for agency in store.list_agencies():
        if _rewrite_agency_members(agency, other.user_id, survivor.user_id):
            store.save_agency(agency)

    store.save_user(survivor)
    store.put_user_alias(other.user_id, survivor.user_id, survivor.email)
    logger.info("Merged user %s into %s for %s", other.user_id, survivor.user_id, survivor.email)
    return store.get_user(survivor.user_id) or survivor


def merge_users(store: ProfileStore, users: list[UserProfile]) -> UserProfile:
    unique = {user.user_id: user for user in users}
    ordered = list(unique.values())
    if not ordered:
        raise ValueError("No users to merge")
    survivor = max(ordered, key=_richness)
    for other in ordered:
        if other.user_id == survivor.user_id:
            continue
        survivor = fold_user_into(store, survivor, other)
    ensure_user_agency(store, survivor)
    return store.get_user(survivor.user_id) or survivor


def apply_google_login(
    user: UserProfile,
    *,
    google_sub: str,
    email: str,
    display_name: str | None,
    picture_url: str | None,
    google_bundle: dict[str, Any],
) -> UserProfile:
    google = as_dict(user.google)
    incoming_oauth = as_dict(google_bundle.get("_oauth"))
    oauth = as_dict(google.get("_oauth"))
    if incoming_oauth.get("access_token"):
        oauth["access_token"] = incoming_oauth["access_token"]
    if incoming_oauth.get("refresh_token"):
        oauth["refresh_token"] = incoming_oauth["refresh_token"]
    if incoming_oauth.get("expires_at"):
        oauth["expires_at"] = incoming_oauth["expires_at"]
    google["_oauth"] = oauth
    if google_bundle.get("openid"):
        google["openid"] = google_bundle["openid"]
    google["subject_ids"] = _subject_ids(google, user_ids=[user.user_id, google_sub])
    user.google = google
    user.account_kind = "member"
    user.email = email.strip().lower()
    user.email_domain = domain_from_email(user.email)
    if display_name:
        user.display_name = display_name
    if picture_url:
        user.picture_url = picture_url
    return user


def _apply_display_name(store: ProfileStore, user: UserProfile, display_name: str | None) -> UserProfile:
    name = (display_name or "").strip()
    if not name or user.display_name == name:
        return user
    user.display_name = name
    store.save_user(user)
    return store.get_user(user.user_id) or user


def ensure_user_for_email(
    store: ProfileStore,
    email: str,
    *,
    display_name: str | None = None,
) -> tuple[UserProfile, bool]:
    """Return the profile for this email, creating a provisional record when none exists."""

    normalized = email.strip().lower()
    if "@" not in normalized or normalized.startswith("@") or normalized.endswith("@"):
        raise ValueError("A valid email is required")
    matches = store.list_users_by_email(normalized)
    if len(matches) > 1:
        user = merge_users(store, matches)
        return _apply_display_name(store, user, display_name), False
    if len(matches) == 1:
        return _apply_display_name(store, matches[0], display_name), False

    user_id = provisional_user_id_for_email(normalized)
    existing = store.get_user(user_id)
    if existing:
        return _apply_display_name(store, existing, display_name), False
    user = UserProfile(
        user_id=user_id,
        email=normalized,
        email_domain=domain_from_email(normalized),
        display_name=(display_name or "").strip() or None,
        account_kind="provisional",
        google={
            "discovered_via": "api",
            "discovered_at": utc_now().isoformat(),
        },
    )
    store.save_user(user)
    ensure_user_agency(store, user)
    return store.get_user(user_id) or user, True


def resolve_google_login(
    store: ProfileStore,
    *,
    google_sub: str,
    email: str,
    display_name: str | None,
    picture_url: str | None,
    google_bundle: dict[str, Any],
) -> UserProfile:
    """Return the single profile for this email, recording the Google subject on it."""

    normalized = email.strip().lower()
    matches = store.list_users_by_email(normalized)
    by_sub = store.get_user(google_sub)
    if by_sub and by_sub.user_id not in {user.user_id for user in matches}:
        if by_sub.email.lower() == normalized:
            matches.append(by_sub)

    if not matches:
        user = UserProfile(
            user_id=google_sub,
            email=normalized,
            email_domain=domain_from_email(normalized),
            display_name=display_name,
            picture_url=picture_url,
            account_kind="member",
            google=google_bundle,
        )
        store.save_user(user)
        ensure_user_agency(store, user)
        return store.get_user(google_sub) or user

    if len(matches) == 1 and matches[0].is_provisional and matches[0].user_id != google_sub:
        return merge_provisional_into_member(
            store,
            provisional=matches[0],
            google_sub=google_sub,
            email=normalized,
            display_name=display_name,
            picture_url=picture_url,
            google_bundle=google_bundle,
        )

    user = merge_users(store, matches) if len(matches) > 1 else matches[0]
    user = apply_google_login(
        user,
        google_sub=google_sub,
        email=normalized,
        display_name=display_name,
        picture_url=picture_url,
        google_bundle=google_bundle,
    )
    store.save_user(user)
    ensure_user_agency(store, user)
    return store.get_user(user.user_id) or user
