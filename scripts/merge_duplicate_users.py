#!/usr/bin/env python3
"""Merge stored profiles that share an email address.

Dry-run by default. Pass --apply to keep the richest profile, fold the others
into it, and leave the duplicate ids as aliases.
"""

from __future__ import annotations

import argparse
from collections import defaultdict

from app.services.identity_merge import _richness, merge_users
from app.storage.factory import get_store


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Write merges. Default is a dry run.")
    args = parser.parse_args()

    store = get_store()
    groups: dict[str, list] = defaultdict(list)
    for user in store.list_users():
        groups[user.email.strip().lower()].append(user)

    duplicate_groups = {email: users for email, users in groups.items() if len({u.user_id for u in users}) > 1}
    profile_count = sum(len(users) for users in groups.values())
    print(
        f"profiles={profile_count} emails={len(groups)} duplicate_emails={len(duplicate_groups)}"
    )
    for email, users in sorted(duplicate_groups.items()):
        ranked = sorted(users, key=_richness, reverse=True)
        survivor = ranked[0]
        folded = [user.user_id for user in ranked[1:]]
        print(
            f"{email}: keep {survivor.user_id} score={_richness(survivor)[0]}; fold {', '.join(folded)}"
        )
        if args.apply:
            merge_users(store, ranked)

    if duplicate_groups and not args.apply:
        print("Dry run only. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
