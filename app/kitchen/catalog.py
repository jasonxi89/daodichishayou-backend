"""One publication policy for lookup, ingredient matching, stale caches and old clients."""

from sqlalchemy import select, or_
from sqlalchemy.orm import Session

from app.kitchen.quality import PUBLIC, REVIEWED, normalize, parse
from app.models import Recipe, RecipeAlias, RecipeRevision


class Catalog:
    def __init__(self, db: Session):
        # A name stays retired only when the row that gave it up had published it itself:
        # as a reviewed dish, or as the builtin entry. Unreviewed duplicates own no name,
        # and an alias taken off a live dish is free again.
        retired: dict[str, str] = {}
        published: dict[int, str] = {}

        def retire(value):
            if isinstance(value, str) and normalize(value):
                retired[normalize(value)] = value

        for item_id, payload, present in db.execute(
            select(RecipeRevision.recipe_id, RecipeRevision.payload, Recipe.name)
            .join(Recipe, Recipe.id == RecipeRevision.recipe_id)
            .where(RecipeRevision.action.in_(("approve", "feature", "restore", "baseline")))
            .order_by(RecipeRevision.recipe_id, RecipeRevision.revision)
        ):
            version = parse(payload, {})
            state = version.get("state") if isinstance(version, dict) else None
            if state not in PUBLIC:
                continue
            published[item_id] = state
            old = version.get("document")
            if state in REVIEWED and isinstance(old, dict):
                if normalize(old.get("name")) != normalize(present):
                    retire(old.get("name"))

        self.active: dict[str, int] = {}
        current: set[str] = set()
        registered = set()
        rows = db.execute(
            select(Recipe.id, Recipe.name, Recipe.catalog_state, Recipe.source_url, Recipe.details_json)
            .where(
                or_(
                    Recipe.catalog_state.in_((*REVIEWED, "hidden")),
                    Recipe.list_source == "builtin",
                    Recipe.revision > 0,
                )
            )
            .order_by(Recipe.id)
        )
        for item_id, name, state, url, raw in rows:
            if state == "draft" or not name:
                continue
            key = normalize(name)
            if url and url.startswith("builtin:") and key != normalize(url[8:]):
                retire(url[8:])
            meta = parse(raw, {})
            aliases = meta.get("aliases") if isinstance(meta, dict) else None
            aliases = [n for n in aliases if isinstance(n, str)] if isinstance(aliases, list) else []
            if state == "hidden":
                was_reviewed = published.get(item_id) in REVIEWED
                is_builtin = (url or "").startswith("builtin:")
                given_up = [name, *aliases] if was_reviewed else [name] if is_builtin else []
                for label in given_up:
                    retire(label)
            elif state in REVIEWED:
                registered.add(item_id)
                for label in (name, *aliases):
                    self.active[normalize(label)] = item_id
                    current.add(normalize(label))
            elif state == "standard":
                if (url or "").startswith("builtin:"):
                    self.active.setdefault(key, item_id)

        for name, item_id in db.execute(select(RecipeAlias.name, RecipeAlias.recipe_id)):
            if item_id in registered:
                self.active[normalize(name)] = item_id
                current.add(normalize(name))
        self.reviewed = current
        self.muted = {k: v for k, v in retired.items() if k not in current}
        for key in self.muted:
            self.active.pop(key, None)
        self.managed = set(self.active) | set(self.muted)

    def visible(self, row: Recipe) -> bool:
        key = normalize(row.name)
        return bool(
            key
            and row.catalog_state in PUBLIC
            and key not in self.muted
            and self.active.get(key, row.id) == row.id
        )

    def legacy_filter(self, db: Session):
        """Keep archive counts, but suppress retired names and outdated replacements."""
        if not self.muted and not self.reviewed:
            return Recipe.name.is_not(None)
        hidden = []
        for item_id, name in db.execute(
            select(Recipe.id, Recipe.name).where(Recipe.catalog_state.in_(PUBLIC))
        ):
            key = normalize(name)
            if (
                not key
                or key in self.muted
                or (key in self.reviewed and self.active.get(key) != item_id)
            ):
                hidden.append(item_id)
        return Recipe.id.notin_(hidden)
