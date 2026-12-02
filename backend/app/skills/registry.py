"""Finding, loading, reloading and publishing role packs.

Built-in packs ship with the app (`skills/builtin/<id>/`). An organisation's own packs live under
`DATA_DIR/skills/<org_id>/<id>/`; an organisation pack can't reuse a built-in id, so it can't impersonate one. Directories
are re-read when their files change, so editing a pack on disk (or publishing from the Studio) takes effect for the next
conversation without a restart. A pack that fails validation is skipped and reported, never half-loaded.
"""

import logging
import shutil
import time
from pathlib import Path

from app.skills.manifest import ID_RE, Skill, SkillError, parse_pack

log = logging.getLogger(__name__)
BUILTIN_DIR = Path(__file__).parent / "builtin"
DEFAULT_SKILL = "general"
CHECK_EVERY_S = 2.0


def _read_pack(d: Path) -> tuple[str, str]:
    md = (d / "SKILL.md").read_text(encoding="utf-8")
    pol = (d / "policy.yaml").read_text(encoding="utf-8") if (d / "policy.yaml").exists() else ""
    return md, pol


def _signature(root: Path) -> tuple:
    if not root.exists():
        return ()
    return tuple(sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*") if p.is_file() and "history" not in p.parts))


class SkillRegistry:
    def __init__(self, data_dir: Path, known_tools: frozenset[str] | None = None, known_scopes: frozenset[str] | None = None,
                 builtin_dir: Path = BUILTIN_DIR):
        self.org_root = Path(data_dir) / "skills"
        self.builtin_dir = builtin_dir
        self.known_tools, self.known_scopes = known_tools, known_scopes
        self._builtin: dict[str, Skill] = {}
        self._org: dict[str, dict[str, Skill]] = {}
        self._sigs: dict[str, tuple] = {}
        self._builtin_sig: tuple = _signature(builtin_dir)
        self._checked: dict[str, float] = {}
        self.errors: list[dict[str, str]] = []
        self._load_builtin()

    # ---------------------------------------------------------------- loading

    def _load_dir(self, root: Path, source: str, reserved: set[str] | None = None) -> dict[str, Skill]:
        out: dict[str, Skill] = {}
        if not root.exists():
            return out
        for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name != "history"):
            try:
                md, pol = _read_pack(d)
                skill = parse_pack(md, pol, source=source, known_tools=self.known_tools, known_scopes=self.known_scopes)
                if skill.id != d.name:
                    raise SkillError(f"the folder is named '{d.name}' but the id is '{skill.id}'")
                if reserved and skill.id in reserved:
                    raise SkillError(f"'{skill.id}' is a built-in role; choose another id")
                out[skill.id] = skill
            except (SkillError, OSError, UnicodeDecodeError) as exc:
                log.warning("Skipping %s pack %s: %s", source, d.name, exc)
                self.errors.append({"pack": d.name, "source": source, "error": str(exc)})
        return out

    def _load_builtin(self) -> None:
        self.errors = [e for e in self.errors if e["source"] != "builtin"]
        self._builtin = self._load_dir(self.builtin_dir, "builtin")

    def _refresh(self, org_id: str) -> None:
        now = time.monotonic()
        if now - self._checked.get(org_id, -1e9) < CHECK_EVERY_S and org_id in self._org:
            return
        self._checked[org_id] = now
        root = self.org_root / org_id
        builtin_sig = _signature(self.builtin_dir)
        if builtin_sig != self._builtin_sig:
            self._builtin_sig = builtin_sig
            self._load_builtin()
            self._sigs.clear()
        sig = _signature(root)
        if self._sigs.get(org_id) == sig and org_id in self._org:
            return
        self.errors = [e for e in self.errors if e.get("org") != org_id]
        n = len(self.errors)
        self._org[org_id] = self._load_dir(root, "org", reserved=set(self._builtin))
        for e in self.errors[n:]:
            e["org"] = org_id
        self._sigs[org_id] = sig

    # ---------------------------------------------------------------- reading

    def all(self, org_id: str) -> dict[str, Skill]:
        self._refresh(org_id)
        return {**self._builtin, **self._org.get(org_id, {})}

    def get(self, org_id: str, skill_id: str) -> Skill | None:
        return self.all(org_id).get(skill_id)

    def default(self, org_id: str) -> Skill:
        skills = self.all(org_id)
        return skills.get(DEFAULT_SKILL) or next(iter(skills.values()))

    def problems(self, org_id: str) -> list[dict[str, str]]:
        self._refresh(org_id)
        return [e for e in self.errors if e["source"] == "builtin" or e.get("org") == org_id]

    # ---------------------------------------------------------------- publishing (Studio)

    def validate(self, skill_md: str, policy_yaml: str, org_id: str) -> Skill:
        skill = parse_pack(skill_md, policy_yaml, source="org", known_tools=self.known_tools, known_scopes=self.known_scopes)
        if skill.id in self._builtin:
            raise SkillError(f"'{skill.id}' is a built-in role; choose another id")
        return skill

    def publish(self, org_id: str, skill_md: str, policy_yaml: str) -> Skill:
        skill = self.validate(skill_md, policy_yaml, org_id)
        dest = self.org_root / org_id / skill.id
        previous = self._org.get(org_id, {}).get(skill.id)
        if previous and skill.version <= previous.version:
            raise SkillError(f"version must be higher than the published version ({previous.version}) so changes are traceable")
        staging = dest.with_name(f".{skill.id}.new")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        (staging / "SKILL.md").write_text(skill_md, encoding="utf-8")
        (staging / "policy.yaml").write_text(policy_yaml, encoding="utf-8")
        if dest.exists():  # keep what it replaces
            hist = self.org_root / org_id / "history" / skill.id / str(previous.version if previous else "old")
            hist.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(hist, ignore_errors=True)
            shutil.move(str(dest), hist)
        staging.rename(dest)
        (self.org_root / org_id / "history").mkdir(exist_ok=True)
        self._checked.pop(org_id, None)
        self._sigs.pop(org_id, None)
        self._org.pop(org_id, None)
        return skill

    def remove(self, org_id: str, skill_id: str) -> bool:
        if not ID_RE.match(skill_id) or skill_id in self._builtin:
            return False
        dest = self.org_root / org_id / skill_id
        if not dest.is_dir():
            return False
        hist = self.org_root / org_id / "history" / skill_id / "removed"
        hist.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(hist, ignore_errors=True)
        shutil.move(str(dest), hist)
        self._org.pop(org_id, None)
        self._sigs.pop(org_id, None)
        return True

    def history(self, org_id: str, skill_id: str) -> list[str]:
        d = self.org_root / org_id / "history" / skill_id
        return sorted(p.name for p in d.iterdir()) if d.exists() and ID_RE.match(skill_id) else []
