"""The registry the app reads: file shops first, database shops on top.

A shop added on the admin page is written to the database and shows up here
within a few seconds, with no restart. If the table is empty this behaves
exactly like the file registry the app already used.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry, TenantConfigError

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 5.0


def _carries_no_answer(value: object) -> bool:
    """A value that must not overwrite what the deployment file said."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return not value
    return False


def _merge_mapping(before: dict, after: dict) -> dict:
    merged = dict(before)
    for key, value in after.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = _merge_mapping(current, value)
        elif _carries_no_answer(value):
            continue
        else:
            merged[key] = value
    return merged


def merge_tenant(base: Tenant, row: dict) -> Tenant:
    """One shop's settings, merged field by field from a stored record.

    The stored row wins where it carries a value and leaves the deployment
    file's value alone where it does not. Merging on the row as stored, not on a
    validated Tenant, is deliberate: a validated model cannot tell a field the
    row never mentioned from one it set to false or empty, and replacing a whole
    record let a partial row erase an OpenAI key, a webhook secret or a number.
    That is what turned a configured line into "not_configured" the first time
    the database store actually worked.
    """
    merged = _merge_mapping(base.model_dump(mode="python"), row)
    return Tenant.model_validate(merged)


class DbTenantRegistry:
    def __init__(self, base: Any, store: Any, *, ttl_seconds: float = DEFAULT_TTL_SECONDS) -> None:
        self._base = base
        self._store = store
        self._ttl = ttl_seconds
        self._snapshot: InMemoryTenantRegistry | None = None
        self._loaded_at = 0.0
        self.session_generation = getattr(base, "session_generation", None) or uuid4().hex

    async def _build(self) -> InMemoryTenantRegistry:
        tenants: list[Tenant] = list(await self._base.list_tenants()) if self._base else []
        by_id = {tenant.id: tenant for tenant in tenants}
        for row in await self._store.list():
            row_id = row.get("id") if isinstance(row, dict) else None
            if not isinstance(row_id, str) or not row_id:
                raise TenantConfigError("A shop record has no shop id")
            existing = by_id.get(row_id)
            # A row for a shop the deployment file already describes is merged
            # first and validated second: the row only has to carry the fields
            # it changed, because everything it leaves out comes from the file.
            # A row for a shop the file does not describe is the whole shop and
            # has to validate on its own.
            try:
                if existing is not None:
                    by_id[row_id] = merge_tenant(existing, row)
                else:
                    by_id[row_id] = Tenant.model_validate(row)
            except ValidationError as exc:
                details = "; ".join(
                    f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                    for err in exc.errors(include_url=False, include_input=False)
                )
                raise TenantConfigError(
                    f"Shop record {row_id} is not a valid shop: {details}"
                ) from exc
        merged = list(by_id.values())
        default_id: str | None = None
        if self._base is not None:
            current = await self._base.get_default()
            if current is not None and current.id in by_id:
                default_id = current.id
        if default_id is None and len(merged) == 1:
            default_id = merged[0].id
        try:
            return InMemoryTenantRegistry(merged, default_tenant_id=default_id)
        except TenantConfigError as exc:
            raise TenantConfigError(f"Shop records conflict: {exc}") from exc

    async def _current(self, *, force: bool = False) -> InMemoryTenantRegistry:
        now = time.monotonic()
        if not force and self._snapshot is not None and now - self._loaded_at <= self._ttl:
            return self._snapshot
        try:
            snapshot = await self._build()
        except Exception as exc:
            # One bad row, or a database that is not answering, must not take
            # calls down: keep serving the last good set of shops and say loudly
            # what is wrong. This used to catch only a bad row, so an outage in
            # the shop table turned every incoming call into a 500 instead of
            # routing it to the shop the last good snapshot describes.
            logger.error(
                "Shop records unavailable (%s); serving the last good set of shops",
                type(exc).__name__,
            )
            if self._snapshot is not None:
                return self._snapshot
            fallback = self._base if self._base is not None else InMemoryTenantRegistry([])
            self._snapshot = fallback
            self._loaded_at = now
            return self._snapshot
        self._snapshot = snapshot
        self._loaded_at = now
        return self._snapshot

    async def refresh(self) -> None:
        await self._current(force=True)

    async def in_deployment_file(self, tenant_id: str) -> bool:
        """Whether the deployment file, not the shop table, is where this shop lives.

        A shop the file describes cannot be deleted from the admin page: the file
        would put it back on the next reload. The page asks this before offering
        a delete.
        """
        if self._base is None:
            return False
        return any(tenant.id == tenant_id for tenant in await self._base.list_tenants())

    async def get(self, tenant_id: str) -> Tenant | None:
        return await (await self._current()).get(tenant_id)

    async def get_by_phone_number(self, number: str) -> Tenant | None:
        return await (await self._current()).get_by_phone_number(number)

    async def get_default(self) -> Tenant | None:
        return await (await self._current()).get_default()

    async def list_tenants(self) -> list[Tenant]:
        return await (await self._current()).list_tenants()

    async def watch(self, interval_seconds: float) -> None:  # pragma: no cover - background loop
        """Keep the snapshot warm, and keep reloading the shops file underneath."""
        import asyncio

        base_watch = getattr(self._base, "watch", None)
        watcher = asyncio.create_task(base_watch(interval_seconds)) if base_watch else None
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                try:
                    await self.refresh()
                except Exception as exc:
                    logger.warning("Shop records refresh failed (%s)", type(exc).__name__)
        finally:
            if watcher is not None:
                watcher.cancel()
