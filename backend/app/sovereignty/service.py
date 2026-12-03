"""Where data came from and how sensitive it is.

A source's level comes from, highest first: the organisation's rule for that kind of source (`sovereignty.sources`), and
the `sensitivity` the person set on the connection. Without either, a source is `internal`. A kind of source is
checked as a whole (any restricted connection of that kind makes the kind restricted): the safe direction when a tool call
doesn't say which connection it will touch.
"""

from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.connections.catalog import TYPES
from app.sovereignty.levels import INTERNAL, higher, parse_level
from app.sovereignty.masking import DEFAULT_DETECTORS

KIND = "connection"
_CATEGORY_SCOPES = {"documents": ("documents", "cloud"), "databases": ("database", "database_write"), "erp": ("erp",), "apis": ("api", "api_write")}
SCOPE_OF = {s: cat for cat, scopes in _CATEGORY_SCOPES.items() for s in scopes}
CATEGORY_OF_TYPE = {t.id: t.category for t in TYPES}
# Tools that read from more than one kind of source: as sensitive as the most sensitive of them.
COMPOSITE_SCOPES = {"finance": ("database", "documents")}


class SovereigntyService:
    def __init__(self, vault: Any, sessionmaker: async_sessionmaker):
        self._vault, self._sm = vault, sessionmaker

    async def connection_levels(self, user_id: str) -> dict[str, str]:
        """Highest connection sensitivity per category (documents, databases, erp) for this person."""
        async with self._sm() as db:
            infos = await self._vault.info(db, user_id, KIND)
        out: dict[str, str] = {}
        for i in infos:
            cat = CATEGORY_OF_TYPE.get(i.name.partition(":")[0])
            if cat:
                out[cat] = higher(out.get(cat, "public"), parse_level((i.meta.get("values") or {}).get("sensitivity"), INTERNAL))
        return out

    async def source_level(self, user_id: str, scope: str, policy: Any) -> str:
        if scope in COMPOSITE_SCOPES:
            level = parse_level(policy.sources.get(scope), INTERNAL) if scope in policy.sources else INTERNAL
            for part in COMPOSITE_SCOPES[scope]:
                level = higher(level, await self.source_level(user_id, part, policy))
            return level
        level = parse_level(policy.sources.get(scope), INTERNAL) if scope in policy.sources else INTERNAL
        cat = SCOPE_OF.get(scope)
        if cat:
            conn = (await self.connection_levels(user_id)).get(cat)
            if conn is not None:
                level = higher(level, conn)
        return level

    @staticmethod
    def skill_level(skill: Any, policy: Any) -> str:
        if skill is None:
            return INTERNAL
        override = policy.skills.get(skill.id, {}).get("sensitivity")
        return parse_level(override or skill.sensitivity, INTERNAL)

    @staticmethod
    def masking_config(policy: Any, skill: Any) -> tuple[list[str], list[dict[str, str]]] | None:
        """(detectors, custom patterns) to mask with, or None when masking is off for this conversation."""
        org = policy.masking or {}
        by_skill = list(getattr(skill, "masking", ()) or ())
        if not org.get("enabled") and not by_skill:
            return None
        detectors = list(org.get("detectors") or (DEFAULT_DETECTORS if org.get("enabled") else []))
        for d in by_skill:
            if d not in detectors:
                detectors.append(d)
        return detectors, list(org.get("patterns") or [])
