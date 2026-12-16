"""member_active is idempotent per (tenant, principal, UTC day) and tenant-scoped."""
from datetime import UTC, datetime

from app.modules.user.usage import service


def test_member_active_dedup_per_tenant_principal_and_utc_day(two_tenants):
    t = two_tenants
    day = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)

    async def go():
        async with t.as_tenant(t.a) as conn:
            first = await service.write_member_active(conn, tenant_id=str(t.a), principal="u1", occurred_at=day)
            same_day = await service.write_member_active(conn, tenant_id=str(t.a), principal="u1", occurred_at=day.replace(hour=23))
            next_day = await service.write_member_active(conn, tenant_id=str(t.a), principal="u1", occurred_at=day.replace(day=17))
            other_member = await service.write_member_active(conn, tenant_id=str(t.a), principal="u2", occurred_at=day)
            count = await conn.fetchval(
                "SELECT count(*) FROM usage_events WHERE tenant_id = $1 AND resource_type = 'member_active'", t.a
            )
        async with t.as_tenant(t.b) as conn:
            other_tenant = await service.write_member_active(conn, tenant_id=str(t.b), principal="u1", occurred_at=day)
        return first, same_day, next_day, other_member, other_tenant, count

    first, same_day, next_day, other_member, other_tenant, count = t.run(go())
    assert (first, same_day, next_day, other_member, other_tenant) == (True, False, True, True, True)
    assert count == 3
