import json
import logging
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.source import Source, SourceStatus
from app.models.user import User
from app.services.source_seed import load_default_sources, seed_default_sources


@pytest.mark.asyncio
async def test_seed_default_sources_is_idempotent(tmp_path):
    seed_path = tmp_path / "sources.json"
    seed_path.write_text(
        json.dumps(
            [
                {
                    "name": "Example Feed",
                    "source_type": "RSS",
                    "url": " HTTPS://Example.com/feed.xml ",
                    "category": "测试",
                    "platform": "Example",
                    "weight": 4,
                    "fetch_interval_minutes": 120,
                },
                {
                    "name": "RSSHub Route",
                    "source_type": "RSSHub",
                    "url": "sspai/index",
                    "category": "效率",
                    "platform": "少数派",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            created = await seed_default_sources(db, seed_path=seed_path)
            await db.commit()
            assert created == 2

        async with session_factory() as db:
            created = await seed_default_sources(db, seed_path=seed_path)
            await db.commit()
            assert created == 0

            rows = (await db.execute(select(Source).order_by(Source.sort_order))).scalars().all()
            assert [source.name for source in rows] == ["Example Feed", "RSSHub Route"]
            assert rows[0].url == "https://example.com/feed.xml"
            assert rows[0].weight == 4
            assert rows[0].fetch_interval_minutes == 120
            assert rows[0].last_sync_at is not None
            assert rows[1].url == "sspai/index"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_default_sources_defers_existing_unsynced_source(tmp_path):
    seed_path = tmp_path / "sources.json"
    seed_path.write_text(
        json.dumps([{"name": "Example Feed", "url": "https://example.com/feed.xml"}]),
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            db.add(Source(name="Example Feed", url="https://example.com/feed.xml"))
            await db.commit()

        before = datetime.now(UTC).replace(tzinfo=None)
        async with session_factory() as db:
            created = await seed_default_sources(db, seed_path=seed_path)
            await db.commit()
            assert created == 0

            source = (await db.execute(select(Source))).scalar_one()
            assert source.last_sync_at is not None
            assert source.last_sync_at >= before
    finally:
        await engine.dispose()


def test_default_sources_uses_current_aihot_host():
    sources = load_default_sources()
    aihot = next((item for item in sources if item.get("name") == "AIHOT"), None)
    assert aihot is not None
    assert aihot["url"] == "https://aihot.news/feed/all.xml"
    assert all("virxact.com" not in str(item.get("url", "")) for item in sources)


@pytest.mark.asyncio
async def test_seed_default_sources_migrates_legacy_system_aihot_url_without_duplication(tmp_path):
    seed_path = tmp_path / "sources.json"
    seed_path.write_text(
        json.dumps([{"name": "AIHOT", "source_type": "RSS", "url": "https://aihot.news/feed/all.xml"}]),
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    previous_sync_at = datetime(2026, 10, 1, 12, 0, 0)
    try:
        async with session_factory() as db:
            old_source = Source(
                name="AIHOT",
                url="https://aihot.virxact.com/feed/all.xml",
                etag='"old-etag"',
                last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                status=SourceStatus.ERROR,
                sync_error="old host timeout",
                last_sync_at=previous_sync_at,
            )
            db.add(old_source)
            await db.commit()
            old_id = old_source.id

        async with session_factory() as db:
            created = await seed_default_sources(db, seed_path=seed_path)
            await db.commit()
            assert created == 0

            rows = (await db.execute(select(Source))).scalars().all()
            assert len(rows) == 1
            assert rows[0].id == old_id
            assert rows[0].url == "https://aihot.news/feed/all.xml"
            assert rows[0].etag is None
            assert rows[0].last_modified is None
            assert rows[0].status == SourceStatus.ACTIVE
            assert rows[0].sync_error is None
            assert rows[0].last_sync_at == previous_sync_at

        async with session_factory() as db:
            created = await seed_default_sources(db, seed_path=seed_path)
            await db.commit()
            assert created == 0
            assert len((await db.execute(select(Source))).scalars().all()) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_default_sources_does_not_mutate_private_user_source_with_legacy_url(tmp_path):
    seed_path = tmp_path / "sources.json"
    seed_path.write_text(
        json.dumps([{"name": "AIHOT", "source_type": "RSS", "url": "https://aihot.news/feed/all.xml"}]),
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            user = User(email="private_owner@example.com", password_hash="x")
            db.add(user)
            await db.flush()
            db.add(
                Source(
                    owner_user_id=user.id,
                    scope="user",
                    name="My AIHOT",
                    url="https://aihot.virxact.com/feed/all.xml",
                )
            )
            await db.commit()

        async with session_factory() as db:
            created = await seed_default_sources(db, seed_path=seed_path)
            await db.commit()
            assert created == 1

            rows = (await db.execute(select(Source).order_by(Source.id.asc()))).scalars().all()
            assert len(rows) == 2
            assert rows[0].scope == "user"
            assert rows[0].url == "https://aihot.virxact.com/feed/all.xml"
            assert rows[1].scope == "system"
            assert rows[1].owner_user_id is None
            assert rows[1].url == "https://aihot.news/feed/all.xml"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_default_sources_skips_legacy_migration_when_new_system_url_exists(tmp_path, caplog):
    seed_path = tmp_path / "sources.json"
    seed_path.write_text(
        json.dumps([{"name": "AIHOT", "source_type": "RSS", "url": "https://aihot.news/feed/all.xml"}]),
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            old_source = Source(name="AIHOT Old", url="https://aihot.virxact.com/feed/all.xml")
            db.add(old_source)
            db.add(Source(name="AIHOT", url="https://aihot.news/feed/all.xml"))
            await db.commit()
            old_id = old_source.id

        with caplog.at_level(logging.WARNING, logger="app.services.source_seed"):
            async with session_factory() as db:
                created = await seed_default_sources(db, seed_path=seed_path)
                await db.commit()
                assert created == 0

                urls = [row.url for row in (await db.execute(select(Source).order_by(Source.id.asc()))).scalars().all()]
                assert urls == [
                    "https://aihot.virxact.com/feed/all.xml",
                    "https://aihot.news/feed/all.xml",
                ]
        assert any(
            f"source_id={old_id}" in record.message and "https://aihot.news/feed/all.xml" in record.message
            for record in caplog.records
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_default_sources_skips_legacy_migration_when_private_user_owns_target_url(tmp_path, caplog):
    """目标 URL 已被用户私有源占用时不得迁移系统旧源，防止破坏全局 URL 唯一性并记录 warning。"""
    seed_path = tmp_path / "sources.json"
    seed_path.write_text(
        json.dumps([{"name": "AIHOT", "source_type": "RSS", "url": "https://aihot.news/feed/all.xml"}]),
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            user = User(email="pro_user@example.com", password_hash="x")
            db.add(user)
            await db.flush()
            old_system = Source(name="AIHOT", url="https://aihot.virxact.com/feed/all.xml")
            db.add(old_system)
            db.add(
                Source(
                    owner_user_id=user.id,
                    scope="user",
                    name="My AIHOT",
                    url="https://aihot.news/feed/all.xml",
                )
            )
            await db.commit()
            old_id = old_system.id

        with caplog.at_level(logging.WARNING, logger="app.services.source_seed"):
            async with session_factory() as db:
                created = await seed_default_sources(db, seed_path=seed_path)
                await db.commit()
                assert created == 0

                rows = (await db.execute(select(Source).order_by(Source.id.asc()))).scalars().all()
                assert len(rows) == 2
                assert rows[0].id == old_id
                assert rows[0].url == "https://aihot.virxact.com/feed/all.xml"
                assert rows[1].scope == "user"
                assert rows[1].url == "https://aihot.news/feed/all.xml"
        assert any(
            f"source_id={old_id}" in record.message and "https://aihot.news/feed/all.xml" in record.message
            for record in caplog.records
        )
    finally:
        await engine.dispose()
