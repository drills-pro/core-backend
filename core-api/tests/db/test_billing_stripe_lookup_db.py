async def go(t):
    async def setup():
        await t.conn.execute("UPDATE tenant_billing SET stripe_customer_id = 'cus_a', stripe_subscription_id = 'sub_a' WHERE tenant_id = $1", t.a)
        await t.conn.execute("UPDATE tenant_billing SET stripe_customer_id = 'cus_b', stripe_subscription_id = 'sub_b' WHERE tenant_id = $1", t.b)

    await setup()

    async def lookup():
        async with t.as_tenant(t.b) as conn:
            return await conn.fetchval("SELECT billing_tenant_for_stripe($1, $2)", "cus_a", None)

    assert str(await lookup()) == str(t.a)

    async def lookup_sub():
        async with t.as_tenant(t.a) as conn:
            return await conn.fetchval("SELECT billing_tenant_for_stripe($1, $2)", "unknown", "sub_b")

    assert str(await lookup_sub()) == str(t.b)
    return True


def test_stripe_lookup_sees_tenants_across_rls(two_tenants):
    assert two_tenants.run(go(two_tenants))
