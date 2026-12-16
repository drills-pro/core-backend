import asyncio
from http import HTTPStatus

import pytest

from app.core.authz.deps import _require_consents
from tests.support import FakeConn


def test_unaccepted_current_document_blocks_writes_after_grace():
    conn = FakeConn(row={"kind": "terms", "version": "2026-12-16"})
    with pytest.raises(Exception) as e:
        asyncio.run(_require_consents(conn, "t1", "u1"))
    assert e.value.status_code == HTTPStatus.PRECONDITION_REQUIRED
    assert e.value.code == "consent_required"


def test_nothing_pending_does_not_block():
    asyncio.run(_require_consents(FakeConn(row=None), "t1", "u1"))
