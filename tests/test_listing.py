"""目录表的检索、同步，以及页面缓存与压缩。"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select, text, update

from poets_catalog.api import create_app
from poets_catalog.catalog import CatalogRepository
from poets_catalog.db import engine
from poets_catalog.importer import load
from poets_catalog.models import Material, RightsReview, Work, WorkSearch, WorkVersion

FIXTURE = Path(__file__).parent / "fixtures" / "v1"
pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="需要独立的 PostgreSQL 测试库")


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.delenv("SITE_URL", raising=False)
    load(FIXTURE, ["tang"], "listing-fixture")
    db = engine()
    with db.connect() as connection:
        outer = connection.begin()
        try:
            yield connection
        finally:
            outer.rollback()
    db.dispose()


def target(conn):
    return conn.execute(select(Work.id.label("work_id"), Work.public_id, WorkVersion.id, WorkVersion.material_id,
                               WorkVersion.content_hash).join(WorkVersion, WorkVersion.work_id == Work.id)
                        .where(Work.source_lookup_key == "tang_poem:work-1", WorkVersion.is_current)).one()


def approve(conn, row, **extra):
    conn.execute(delete(RightsReview).where(RightsReview.material_id == row.material_id))
    conn.execute(insert(RightsReview).values(material_id=row.material_id, decision="approved", legal_basis="测试",
        permitted_scope="web", evidence_uri="test://x", reviewer="t", reviewed_hash=row.content_hash, **extra))
    conn.execute(update(Material).where(Material.id == row.material_id).values(workflow_status="published"))


def in_step(conn):
    """目录表与公开视图逐条一致。"""
    return conn.scalar(text("""SELECT count(*) FROM work_searches s
        LEFT JOIN public_work_versions p ON p.version_id = s.work_version_id
        WHERE (coalesce(s.public_until > now(), false)) <> (p.version_id IS NOT NULL)""")) == 0


def test_listing_follows_every_visibility_change(conn):
    row, public = target(conn), CatalogRepository(conn, "public")
    seen = lambda: public.search("春日", "title")["total"]
    assert seen() == 0
    approve(conn, row)
    assert seen() == 1 and in_step(conn)
    review = RightsReview.material_id == row.material_id
    for table, where, off, on in (
        (RightsReview, review, {"decision": "revoked"}, {"decision": "approved"}),
        (RightsReview, review, {"reviewed_hash": "other"}, {"reviewed_hash": row.content_hash}),
        (Material, Material.id == row.material_id, {"workflow_status": "withdrawn"}, {"workflow_status": "published"}),
        (Work, Work.id == row.work_id, {"identity_status": "archived"}, {"identity_status": "normal"}),
        (WorkVersion, WorkVersion.id == row.id, {"is_current": False}, {"is_current": True}),
    ):
        conn.execute(update(table).where(where).values(**off))
        assert seen() == 0 and in_step(conn), off
        conn.execute(update(table).where(where).values(**on))
        assert seen() == 1 and in_step(conn), on
    conn.execute(delete(RightsReview).where(review))
    assert seen() == 0 and in_step(conn)


def test_expiry_is_kept_and_stale_listing_never_reveals_text(conn):
    row, public = target(conn), CatalogRepository(conn, "public")
    until = datetime.now(timezone.utc) + timedelta(days=3)
    approve(conn, row, expires_at=until)
    assert conn.scalar(select(WorkSearch.public_until).where(WorkSearch.work_version_id == row.id)) == until
    conn.execute(update(RightsReview).where(RightsReview.material_id == row.material_id).values(decision="revoked"))
    # 人为制造偏差：目录表误标为公开，展示前的实时核对仍须拦住。
    conn.execute(update(WorkSearch).where(WorkSearch.work_version_id == row.id).values(public_until=until))
    assert public.search("春日", "title")["items"] == []
    assert public.search()["items"] == [] and public.public_ids(0, 10) == []
    assert public.detail(row.public_id) is None


@pytest.mark.parametrize("term", ["春", "春日", "日春", "蘇軾", "苏轼", "西湖 ", "湖 苏", "%", "_", "\\", "春%", "𠀀", "ｃ"])
def test_search_equals_plain_substring(conn, term):
    from poets_catalog.importer import normalize
    word = normalize(term.strip())
    preview = CatalogRepository(conn, "preview")
    rows = conn.execute(select(WorkSearch.normalized_author, WorkSearch.normalized_title, WorkSearch.normalized_tags)
                        .where(WorkSearch.is_listed)).all()
    for field, column in (("author", "normalized_author"), ("title", "normalized_title"), ("tag", "normalized_tags")):
        assert preview.search(term, field)["total"] == sum(word in getattr(r, column) for r in rows)


def test_pages_revalidate_and_assets_are_cached(conn):
    with TestClient(create_app(conn, mode="public"), base_url="http://localhost") as client:
        page = client.get("/")
        assert page.headers["cache-control"] == "private, no-cache"
        assert page.headers["content-encoding"] == "gzip"
        assert client.get("/", headers={"If-None-Match": page.headers["etag"]}).status_code == 304
        approve(conn, target(conn))
        assert client.get("/", headers={"If-None-Match": page.headers["etag"]}).status_code == 200
        css = page.text.split('rel="stylesheet" href="')[1].split('"')[0]
        style = client.get(css)
        assert "immutable" in style.headers["cache-control"] and "@import" not in style.text and ".poem-card" in style.text
        assert client.get("/assets/site.old.css").status_code == 404
        assert "content-encoding" not in client.get("/admin").headers


def test_deep_pages_match_plain_paging(monkeypatch):
    """借助起点跳页与从头数的结果相同，超出末页时为空。"""
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setattr("poets_catalog.catalog.MARK_EVERY", 2)
    load(FIXTURE, ["tang"], "listing-fixture")
    db = engine()
    try:
        with db.begin() as connection:
            approved = connection.execute(select(WorkVersion.material_id, WorkVersion.content_hash)
                .join(Material, Material.id == WorkVersion.material_id).where(Material.workflow_status == "staged")).all()
            for row in approved:
                approve(connection, row)
        try:
            jumping = CatalogRepository(db, "public")
            with db.connect() as connection:
                counting = CatalogRepository(connection, "public")
                assert counting.search()["total"] >= 2
                for genre in ("all", "tang_poem", "song_ci"):
                    for page in range(1, 7):
                        assert jumping.search(genre=genre, page=page, size=1) == counting.search(genre=genre, page=page, size=1)
        finally:
            with db.begin() as connection:
                for row in approved:
                    connection.execute(delete(RightsReview).where(RightsReview.material_id == row.material_id))
                    connection.execute(update(Material).where(Material.id == row.material_id).values(workflow_status="staged"))
    finally:
        db.dispose()


def test_concurrent_admin_changes_stay_in_step(monkeypatch):
    """审核与归档、换版同时进行时，不死锁，目录表也不会写回旧状态。"""
    import threading
    import time
    from sqlalchemy.orm import Session
    from poets_catalog.admin.schemas import ReviewInput
    from poets_catalog.admin.service import archive_work, review_material
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    load(FIXTURE, ["tang"], "listing-fixture")
    db = engine()
    approval = ReviewInput(decision="approved", legal_basis="测试", permitted_scope="web", evidence_uri="test://x")
    with db.connect() as connection:
        row = target(connection)

    def review(errors):
        try:
            with Session(db) as session, session.begin():
                review_material(session, row.material_id, approval)
        except Exception as exc:
            errors.append(exc)

    def race(first):
        errors = []
        with Session(db) as session, session.begin():
            first(session)
            session.flush()
            other = threading.Thread(target=review, args=(errors,))
            other.start()
            time.sleep(0.4)
        other.join(10)
        assert not other.is_alive()
        with db.connect() as connection:
            assert in_step(connection)
            assert connection.scalar(text("""SELECT count(*) FROM work_searches s JOIN work_versions v ON v.id = s.work_version_id
                JOIN works w ON w.id = v.work_id WHERE s.is_listed <> (v.is_current AND w.identity_status = 'normal')""")) == 0
        return errors

    def switch(current):
        return lambda session: session.execute(update(WorkVersion).where(WorkVersion.id == row.id).values(is_current=current))

    try:
        assert race(switch(False)) == []
        assert race(switch(True)) == []
        errors = race(lambda session: archive_work(session, row.work_id))
        # 归档先完成时，审核应得到明确的“已撤下”，而不是死锁。
        assert all(getattr(e, "status_code", None) == 409 for e in errors), errors
    finally:
        with db.begin() as connection:
            connection.execute(update(WorkVersion).where(WorkVersion.id == row.id).values(is_current=True))
            connection.execute(update(Work).where(Work.id == row.work_id).values(identity_status="normal"))
            connection.execute(delete(RightsReview).where(RightsReview.material_id == row.material_id))
            connection.execute(update(Material).where(Material.id == row.material_id).values(workflow_status="staged"))
        db.dispose()
