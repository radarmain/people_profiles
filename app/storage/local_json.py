import json
from pathlib import Path

from app.models.domain import AgencyProfile, CoreProfile, UserProfile
from app.storage.base import ROSTER_CORE_KEYS, ROSTER_USER_KEYS, ProfileStore


class LocalJsonStore(ProfileStore):
    def __init__(self, data_dir: str) -> None:
        self.root = Path(data_dir)
        self.users_dir = self.root / "users"
        self.agencies_dir = self.root / "agencies"
        self.core_profiles_dir = self.root / "core_profiles"
        self.users_dir.mkdir(parents=True, exist_ok=True)
        self.agencies_dir.mkdir(parents=True, exist_ok=True)
        self.core_profiles_dir.mkdir(parents=True, exist_ok=True)

    def _core_profile_path(self, core_id: str) -> Path:
        safe = core_id.replace("/", "_")
        return self.core_profiles_dir / f"{safe}.json"

    def get_core_profile(self, core_id: str) -> CoreProfile | None:
        path = self._core_profile_path(core_id)
        if not path.exists():
            return None
        return CoreProfile.model_validate_json(path.read_text())

    def get_core_profile_by_email(self, email: str) -> CoreProfile | None:
        data = self._core_json_by_email(email)
        return CoreProfile.model_validate(data) if data else None

    def get_core_role_by_email(self, email: str) -> CoreProfile | None:
        data = self._core_json_by_email(email)
        if not data:
            return None
        return CoreProfile.model_validate({key: data[key] for key in ROSTER_CORE_KEYS if key in data})

    def _core_json_by_email(self, email: str) -> dict | None:
        normalized = email.strip().lower()
        for path in self.core_profiles_dir.glob("*.json"):
            data = json.loads(path.read_text())
            if str(data.get("email") or "").lower() == normalized:
                return data
        return None

    def save_core_profile(self, profile: CoreProfile) -> CoreProfile:
        profile.touch()
        self._core_profile_path(profile.core_id).write_text(profile.model_dump_json(indent=2))
        return profile

    def list_core_profiles(self, query: str = "") -> list[CoreProfile]:
        needle = query.strip().lower()
        profiles = [
            CoreProfile.model_validate_json(path.read_text())
            for path in self.core_profiles_dir.glob("*.json")
        ]
        if needle:
            profiles = [
                p for p in profiles
                if needle in " ".join(
                    str(v or "")
                    for v in (p.email, p.display_name, p.title, p.department, p.site)
                ).lower()
            ]
        return sorted(profiles, key=lambda p: (p.display_name or p.email).lower())

    def _user_path(self, user_id: str) -> Path:
        safe = user_id.replace("/", "_")
        return self.users_dir / f"{safe}.json"

    def _agency_path(self, agency_id: str) -> Path:
        safe = agency_id.replace("/", "_")
        return self.agencies_dir / f"{safe}.json"

    def _read_user_json(
        self,
        user_id: str,
        seen: set[str] | None = None,
        keep: tuple[str, ...] | None = None,
    ) -> dict | None:
        if user_id in (seen or set()):
            return None
        path = self._user_path(user_id)
        if not path.exists():
            return None
        data = json.loads(path.read_text())
        alias = data.get("alias_of")
        if alias:
            return self._read_user_json(str(alias), (seen or set()) | {user_id}, keep)
        if keep:
            return {key: data[key] for key in keep if key in data}
        return data

    def get_user(self, user_id: str) -> UserProfile | None:
        data = self._read_user_json(user_id)
        if not data:
            return None
        return UserProfile.model_validate(data)

    def get_roster_user(self, user_id: str) -> UserProfile | None:
        data = self._read_user_json(user_id, keep=ROSTER_USER_KEYS)
        if not data or data.get("alias_of"):
            return None
        return UserProfile.model_validate(data)

    def list_users_by_email(self, email: str) -> list[UserProfile]:
        normalized = email.strip().lower()
        matches: list[UserProfile] = []
        for path in self.users_dir.glob("*.json"):
            data = json.loads(path.read_text())
            if data.get("alias_of"):
                continue
            if str(data.get("email") or "").lower() != normalized:
                continue
            matches.append(UserProfile.model_validate(data))
        return sorted(matches, key=lambda user: user.created_at)

    def get_user_by_email(self, email: str) -> UserProfile | None:
        matches = self.list_users_by_email(email)
        members = [user for user in matches if not user.is_provisional]
        chosen = members or matches
        return chosen[0] if chosen else None

    def save_user(self, user: UserProfile) -> UserProfile:
        user.touch()
        self._user_path(user.user_id).write_text(user.model_dump_json(indent=2))
        return user

    def put_user_alias(self, alias_user_id: str, canonical_user_id: str, email: str) -> None:
        payload = {
            "user_id": alias_user_id,
            "alias_of": canonical_user_id,
            "email": email.strip().lower(),
        }
        self._user_path(alias_user_id).write_text(json.dumps(payload, indent=2))

    def get_agency(self, agency_id: str) -> AgencyProfile | None:
        path = self._agency_path(agency_id)
        if not path.exists():
            return None
        return AgencyProfile.model_validate_json(path.read_text())

    def save_agency(self, agency: AgencyProfile) -> AgencyProfile:
        agency.touch()
        self._agency_path(agency.agency_id).write_text(agency.model_dump_json(indent=2))
        return agency

    def list_users(self) -> list[UserProfile]:
        users: list[UserProfile] = []
        for path in self.users_dir.glob("*.json"):
            data = json.loads(path.read_text())
            if data.get("alias_of"):
                continue
            users.append(UserProfile.model_validate(data))
        return sorted(users, key=lambda u: (u.email or "").lower())

    def list_agencies(self) -> list[AgencyProfile]:
        agencies: list[AgencyProfile] = []
        for path in self.agencies_dir.glob("*.json"):
            agencies.append(AgencyProfile.model_validate_json(path.read_text()))
        return sorted(agencies, key=lambda a: (a.domain or "").lower())

    def delete_user(self, user_id: str) -> None:
        path = self._user_path(user_id)
        if path.exists():
            path.unlink()
