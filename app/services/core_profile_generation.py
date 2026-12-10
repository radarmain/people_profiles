"""Turn HiBob core profiles into generated people and run their profile jobs."""

from __future__ import annotations

import asyncio
import logging

from app.models.domain import CoreProfile, UserProfile
from app.services.identity_merge import ensure_user_for_email
from app.services.job_runner import run_summarize_job
from app.services.safe_dict import as_dict
from app.storage.base import ProfileStore

logger = logging.getLogger(__name__)

_running: set[str] = set()
_guard = asyncio.Lock()


def missing_core_profiles(store: ProfileStore, *, domain: str | None = None) -> list[CoreProfile]:
    """Core records that do not yet have a generated person."""

    wanted = (domain or "").strip().lower()
    existing = {user.email.strip().lower() for user in store.list_users() if user.email}
    missing: list[CoreProfile] = []
    for profile in store.list_core_profiles():
        email = (profile.email or "").strip().lower()
        if not email or email in existing:
            continue
        if wanted and (profile.email_domain or "").strip().lower() != wanted:
            continue
        missing.append(profile)
    return missing


def create_people_from_core(store: ProfileStore, profiles: list[CoreProfile]) -> list[UserProfile]:
    """Create a generated person for each core profile that does not already have one."""

    created: list[UserProfile] = []
    for profile in profiles:
        user, was_created = ensure_user_for_email(
            store,
            profile.email,
            display_name=profile.display_name,
        )
        if was_created:
            created.append(user)
    return created


def user_ids_missing_work_profile(users: list[UserProfile]) -> list[str]:
    """People the admin list would mark as having no work profile."""

    missing: list[str] = []
    for user in users:
        work = as_dict(user.work_profile)
        if not work.get("status") and not work.get("primary_role_label"):
            missing.append(user.user_id)
    return missing


async def summarize_people(user_ids: list[str]) -> None:
    """Run the full profile job for each id, one at a time."""

    for user_id in user_ids:
        async with _guard:
            if user_id in _running:
                continue
            _running.add(user_id)
        try:
            await run_summarize_job(user_id)
        except Exception:
            logger.exception("Generated profile job failed for %s", user_id)
        finally:
            _running.discard(user_id)
