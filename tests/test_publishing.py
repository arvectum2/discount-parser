from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from src.modules.offers.models import Offer, Publication
from src.modules.publishing.service import PublishCriteria, list_publish_candidates
from src.shared.config import get_settings
from src.shared.db import Base, create_session, get_engine, reset_db_runtime
from src.telegram.publisher import publish_offer
from src.telegram.render import render_offer_caption


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.photos: list[dict] = []
        self.next_message_id = 100

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)
        self.next_message_id += 1
        return SimpleNamespace(message_id=self.next_message_id)

    async def send_photo(self, **kwargs):
        self.photos.append(kwargs)
        self.next_message_id += 1
        return SimpleNamespace(message_id=self.next_message_id)


@pytest.fixture
def sqlite_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "publishing.db"
    monkeypatch.setenv("DP_DATABASE_URL", f"sqlite:///{db_path}")
    get_settings.cache_clear()
    reset_db_runtime()
    Base.metadata.create_all(get_engine())
    try:
        yield db_path
    finally:
        reset_db_runtime()
        get_settings.cache_clear()


def test_publish_candidates_apply_discount_and_publication_ledger(sqlite_db: Path) -> None:
    with create_session() as session:
        low = Offer(title="10 percent", status="ready", discount_percent=Decimal("10"))
        good = Offer(title="30 percent", status="ready", discount_percent=Decimal("30"))
        used = Offer(title="50 percent", status="ready", discount_percent=Decimal("50"))
        session.add_all([low, good, used])
        session.flush()
        session.add(Publication(offer_id=used.id, channel_id="@channel", status="published"))
        session.commit()

    with create_session() as session:
        result = list_publish_candidates(
            session,
            channel_id="@channel",
            criteria=PublishCriteria(min_discount_percent=Decimal("20"), limit=10),
        )
        assert [offer.title for offer in result] == ["30 percent"]


def test_renderer_escapes_user_content(sqlite_db: Path) -> None:
    offer = Offer(
        title="<b>Unsafe</b>",
        status="ready",
        merchant="A & B",
        discount_percent=Decimal("25"),
        promo_code="A<B",
    )
    caption = render_offer_caption(offer)
    assert "&lt;b&gt;Unsafe&lt;/b&gt;" in caption
    assert "A &amp; B" in caption
    assert "A&lt;B" in caption


def test_publisher_sends_once_and_records_message(sqlite_db: Path) -> None:
    with create_session() as session:
        offer = Offer(
            title="Скидка 25%",
            status="ready",
            merchant="Shop",
            discount_percent=Decimal("25"),
            canonical_url="https://example.test/deal",
        )
        session.add(offer)
        session.commit()
        offer_id = offer.id

    bot = FakeBot()
    first = asyncio.run(publish_offer(bot, offer_id=offer_id, channel_id="@channel"))
    second = asyncio.run(publish_offer(bot, offer_id=offer_id, channel_id="@channel"))

    assert first.status == "published"
    assert first.telegram_message_id == "101"
    assert second.status == "duplicate"
    assert len(bot.messages) == 1
    assert len(bot.photos) == 0

    with create_session() as session:
        assert session.scalar(select(func.count()).select_from(Publication)) == 1
        publication = session.scalar(select(Publication))
        offer = session.get(Offer, offer_id)
        assert publication.status == "published"
        assert publication.telegram_message_id == "101"
        assert offer.status == "published"


def test_publisher_refuses_non_ready_offer_without_reservation(sqlite_db: Path) -> None:
    with create_session() as session:
        offer = Offer(
            title="Expired deal",
            status="expired",
            discount_percent=Decimal("40"),
        )
        session.add(offer)
        session.commit()
        offer_id = offer.id

    bot = FakeBot()
    result = asyncio.run(publish_offer(bot, offer_id=offer_id, channel_id="@channel"))

    assert result.status == "not_publishable"
    assert bot.messages == []
    assert bot.photos == []
    with create_session() as session:
        assert session.scalar(select(func.count()).select_from(Publication)) == 0


def test_failed_telegram_send_remains_eligible_and_reuses_reservation_on_retry(sqlite_db: Path) -> None:
    class FailingBot(FakeBot):
        async def send_message(self, **kwargs):
            self.messages.append(kwargs)
            raise RuntimeError("synthetic send failure")

    channel_id = "@testchannel"
    with create_session() as session:
        offer = Offer(title="Retry example", status="ready", discount_percent=Decimal("30"))
        session.add(offer)
        session.commit()
        offer_id = offer.id

    failed_bot = FailingBot()
    failed = asyncio.run(publish_offer(failed_bot, offer_id=offer_id, channel_id=channel_id))
    assert failed.status == "failed"
    assert failed.publication_id is not None
    assert len(failed_bot.messages) == 1
    assert failed_bot.photos == []
    with create_session() as session:
        record = session.get(Publication, failed.publication_id)
        assert record is not None
        assert record.status == "failed"
        assert record.telegram_message_id is None
        assert [item.id for item in list_publish_candidates(session, channel_id=channel_id)] == [offer_id]

    working_bot = FakeBot()
    retry = asyncio.run(publish_offer(working_bot, offer_id=offer_id, channel_id=channel_id))
    assert retry.status == "published"
    assert retry.publication_id == failed.publication_id
    assert retry.telegram_message_id == "101"
    assert len(working_bot.messages) == 1
    assert working_bot.photos == []
    with create_session() as session:
        assert session.scalar(select(func.count()).select_from(Publication)) == 1
        record = session.get(Publication, retry.publication_id)
        assert record is not None
        assert (record.status, record.telegram_message_id) == ("published", "101")
        assert session.get(Offer, offer_id).status == "published"
        assert list_publish_candidates(session, channel_id=channel_id) == []
