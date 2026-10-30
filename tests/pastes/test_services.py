import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from sessionbin.adapters.claude_code import ADAPTER_VERSION
from sessionbin.pastes.models import Paste, hash_token
from sessionbin.pastes.render import RENDERER_VERSION
from sessionbin.pastes.services import (
    FUTURE_TOLERANCE,
    FutureTimestampError,
    check_not_future,
    create_paste_from_upload,
    delete_paste,
)
from sessionbin.schema.types import Session, Turn
from sessionbin.storage.exceptions import NotFoundError
from sessionbin.storage.factory import get_storage


@pytest.mark.django_db
class TestCreatePasteFromUpload:
    def test_sha256(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert paste.sha256 == hashlib.sha256(fixture_bytes).hexdigest()

    def test_size_bytes(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert paste.size_bytes == len(fixture_bytes)

    def test_versions(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert paste.renderer_version == RENDERER_VERSION
        assert paste.adapter_version == ADAPTER_VERSION

    def test_uploader_ip(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip="192.168.1.1")
        assert paste.uploader_ip == "192.168.1.1"

    def test_uploader_ip_none(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert paste.uploader_ip is None

    def test_slug_populated(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert len(paste.slug) == 10

    def test_delete_token_returned_and_hashed(self, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert len(token) == 32
        assert paste.delete_token_hash == hash_token(token)

    def test_storage_files_written(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        storage = get_storage()
        fragment = storage.read_fragment(paste.slug)
        assert len(fragment) > 0

    def test_paste_persisted_to_db(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert Paste.objects.filter(slug=paste.slug).exists()

    def test_two_uploads_produce_different_slugs(self, fixture_bytes):
        paste1, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        paste2, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert paste1.slug != paste2.slug
        assert paste1.sha256 == paste2.sha256


@pytest.mark.django_db
class TestDeletePaste:
    def test_sets_deleted_at(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert paste.deleted_at is None
        delete_paste(paste)
        paste.refresh_from_db()
        assert paste.deleted_at is not None

    def test_removes_storage_files(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        storage = get_storage()
        assert len(storage.read_fragment(paste.slug)) > 0
        delete_paste(paste)
        with pytest.raises(NotFoundError):
            storage.read_fragment(paste.slug)

    def test_db_record_still_exists(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        delete_paste(paste)
        assert Paste.objects.filter(slug=paste.slug).exists()

    def test_idempotent_on_already_deleted(self, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        delete_paste(paste)
        paste.refresh_from_db()
        first_deleted_at = paste.deleted_at
        delete_paste(paste)
        paste.refresh_from_db()
        assert paste.deleted_at == first_deleted_at


# The fixture's last turn is stamped 2026-01-20T10:10:10Z.
FIXTURE_LAST_TURN = datetime(2026, 1, 20, 10, 10, 10, tzinfo=UTC)


@pytest.mark.django_db
class TestFutureTimestamps:
    def upload_at(self, monkeypatch, fixture_bytes, now):
        monkeypatch.setattr(timezone, "now", lambda: now)
        return create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)

    def test_session_after_its_upload_is_rejected(self, monkeypatch, fixture_bytes):
        now = datetime(2026, 1, 20, 9, 0, tzinfo=UTC)
        with pytest.raises(FutureTimestampError):
            self.upload_at(monkeypatch, fixture_bytes, now)
        assert Paste.objects.count() == 0

    def test_nothing_is_stored_on_rejection(self, monkeypatch, fixture_bytes, tmp_path):
        now = datetime(2026, 1, 20, 9, 0, tzinfo=UTC)
        with pytest.raises(FutureTimestampError):
            self.upload_at(monkeypatch, fixture_bytes, now)
        assert not [p for p in tmp_path.rglob("*") if p.is_file()]

    def test_clock_skew_within_tolerance_is_accepted(self, monkeypatch, fixture_bytes):
        now = FIXTURE_LAST_TURN - FUTURE_TOLERANCE
        paste, _ = self.upload_at(monkeypatch, fixture_bytes, now)
        assert Paste.objects.filter(slug=paste.slug).exists()

    def test_clock_skew_past_tolerance_is_rejected(self, monkeypatch, fixture_bytes):
        now = FIXTURE_LAST_TURN - FUTURE_TOLERANCE - timedelta(seconds=1)
        with pytest.raises(FutureTimestampError):
            self.upload_at(monkeypatch, fixture_bytes, now)

    def test_timestamp_without_offset_is_not_judged(self):
        turn = Turn(index=0, role="user", timestamp=datetime(2999, 1, 1))
        check_not_future(Session(harness="claude-code", turns=[turn]))

    def test_late_completion_time_is_judged(self):
        turn = Turn(
            index=0,
            role="assistant",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            ended_at=datetime(2999, 1, 1, tzinfo=UTC),
        )
        with pytest.raises(FutureTimestampError):
            check_not_future(Session(harness="opencode", turns=[turn]))
