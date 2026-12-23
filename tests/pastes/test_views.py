import gzip
import json
from datetime import UTC, datetime

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from sessionbin.adapters import parse
from sessionbin.pastes.models import Paste
from sessionbin.pastes.services import create_paste_from_upload, delete_paste
from sessionbin.pastes.views import build_og_description, session_stats


class TestSessionStats:
    def test_counts_of_one_are_singular(self):
        paste = Paste(turn_count=1, tool_call_count=1)
        assert session_stats(paste) == ["1 turn", "1 tool call"]

    def test_other_counts_are_plural(self):
        assert session_stats(Paste(turn_count=22, tool_call_count=8)) == [
            "22 turns",
            "8 tool calls",
        ]
        assert session_stats(Paste(turn_count=0, tool_call_count=0)) == [
            "0 turns",
            "0 tool calls",
        ]

    def test_missing_counts_are_left_out(self):
        assert session_stats(Paste()) == []
        assert session_stats(Paste(turn_count=3)) == ["3 turns"]
        assert session_stats(Paste(tool_call_count=3)) == ["3 tool calls"]


class TestOgDescription:
    def test_falls_back_without_a_harness(self):
        assert build_og_description(Paste()) == "Agentic coding session transcript on sessionbin."

    def test_pluralises_its_counts(self):
        paste = Paste(
            harness="claude-code",
            session_models=["claude-sonnet-4"],
            turn_count=1,
            tool_call_count=1,
        )
        expected = "claude-code session (claude-sonnet-4) — 1 turn, 1 tool call"
        assert build_og_description(paste) == expected

    def test_names_every_model_a_session_used(self):
        paste = Paste(harness="codex", session_models=["gpt-5.6-luna", "gpt-5.6-sol"])
        assert build_og_description(paste) == "codex session (gpt-5.6-luna, gpt-5.6-sol)"

    def test_omits_stats_it_does_not_have(self):
        assert build_og_description(Paste(harness="codex")) == "codex session"


@pytest.mark.django_db
class TestHealthEndpoint:
    def test_returns_status_ok(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "pastes" in data


@pytest.mark.django_db
class TestUploadEndpoint:
    def test_returns_slug_url_delete_token(self, client, fixture_bytes):
        resp = client.post("/api/upload", {"file": as_upload(fixture_bytes)})
        assert resp.status_code == 200
        data = resp.json()
        assert "slug" in data
        assert "url" in data
        assert "delete_token" in data
        assert data["slug"] in data["url"]

    def test_file_too_large(self, client, settings):
        settings.SESSIONBIN = {**settings.SESSIONBIN, "MAX_UPLOAD_BYTES": 10}
        resp = client.post("/api/upload", {"file": as_upload(b"x" * 11)})
        assert resp.status_code == 413
        data = resp.json()
        assert data["error"] == "file too large"
        assert data["max_bytes"] == 10

    def test_unknown_harness(self, client, fixture_bytes):
        resp = client.post("/api/upload?harness=bogus", {"file": as_upload(fixture_bytes)})
        assert resp.status_code == 400
        data = resp.json()
        assert data["error"] == "unknown harness: bogus"
        assert data["valid"] == ["claude-code", "codex", "opencode", "pi"]

    def test_explicit_harness_accepted(self, client, fixture_bytes):
        resp = client.post("/api/upload?harness=claude-code", {"file": as_upload(fixture_bytes)})
        assert resp.status_code == 200
        assert Paste.objects.get(slug=resp.json()["slug"]).harness == "claude-code"


@pytest.mark.django_db
class TestViewPaste:
    def test_returns_200(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/")
        assert resp.status_code == 200

    def test_contains_transcript(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/")
        content = resp.content.decode()
        assert "sessionbin" in content
        assert paste.slug in content

    def test_contains_download_link(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/")
        content = resp.content.decode()
        assert f"/raw/{paste.slug}.jsonl" in content
        assert "Download raw JSONL" in content

    def test_cache_control_header(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/")
        assert "max-age=86400" in resp["Cache-Control"]

    def test_kept_out_of_search_engines(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/")
        assert resp["X-Robots-Tag"] == "noindex"

    def test_landing_page_stays_indexable(self, client):
        assert "X-Robots-Tag" not in client.get("/")

    def test_nonexistent_slug_returns_404(self, client):
        resp = client.get("/p/nonexistent/")
        assert resp.status_code == 404

    def test_deleted_paste_returns_404(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        paste.deleted_at = timezone.now()
        paste.save()
        resp = client.get(f"/p/{paste.slug}/")
        assert resp.status_code == 404


@pytest.mark.django_db
class TestRawPaste:
    def test_returns_200_with_correct_headers(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/raw/{paste.slug}.jsonl")
        assert resp.status_code == 200
        assert resp["Content-Type"] == "application/jsonl"
        assert resp["Content-Encoding"] == "gzip"
        assert resp["Content-Disposition"] == f'attachment; filename="{paste.slug}.jsonl"'
        assert resp["X-Robots-Tag"] == "noindex"
        assert "max-age=86400" in resp["Cache-Control"]

    def test_content_is_the_shown_records(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/raw/{paste.slug}.jsonl")
        assert gzip.decompress(resp.content) == parse(fixture_bytes)[0].raw

    def test_nonexistent_slug_returns_404(self, client):
        resp = client.get("/raw/nonexistent.jsonl")
        assert resp.status_code == 404

    def test_deleted_paste_returns_404(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        delete_paste(paste)
        resp = client.get(f"/raw/{paste.slug}.jsonl")
        assert resp.status_code == 404


@pytest.mark.django_db
class TestEndToEnd:
    def test_upload_then_view(self, client, fixture_bytes):
        upload_resp = client.post("/api/upload", {"file": as_upload(fixture_bytes)})
        assert upload_resp.status_code == 200
        slug = upload_resp.json()["slug"]

        view_resp = client.get(f"/p/{slug}/")
        assert view_resp.status_code == 200
        assert slug in view_resp.content.decode()


@pytest.mark.django_db
class TestWebUpload:
    def test_get_returns_form(self, client):
        resp = client.get("/")
        content = resp.content.decode()
        assert resp.status_code == 200
        assert '<form method="post"' in content
        assert 'enctype="multipart/form-data"' in content

    def test_post_redirects_to_manage(self, client, fixture_bytes):
        resp = client.post("/", {"file": as_upload(fixture_bytes)})
        assert resp.status_code == 302
        assert "/manage/" in resp["Location"]
        assert "token=" in resp["Location"]

    def test_post_redirect_token_works(self, client, fixture_bytes):
        resp = client.post("/", {"file": as_upload(fixture_bytes)})
        manage_resp = client.get(resp["Location"])
        assert manage_resp.status_code == 200

    def test_post_without_file_returns_200_with_errors(self, client):
        resp = client.post("/", {})
        assert resp.status_code == 200
        assert Paste.objects.count() == 0

    def test_post_too_large_file(self, client, settings):
        settings.SESSIONBIN = {**settings.SESSIONBIN, "MAX_UPLOAD_BYTES": 10}
        resp = client.post("/", {"file": as_upload(b"x" * 11)})
        assert resp.status_code == 200
        content = resp.content.decode()
        assert "too large" in content
        assert Paste.objects.count() == 0


@pytest.mark.django_db
class TestManagePaste:
    def test_get_with_valid_token(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        assert resp.status_code == 200

    def test_get_without_token(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/")
        assert resp.status_code == 404

    def test_get_with_wrong_token(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token=wrong")
        assert resp.status_code == 404

    def test_get_nonexistent_slug(self, client):
        resp = client.get("/p/nonexistent/manage/?token=abc")
        assert resp.status_code == 404

    def test_shows_metadata_and_delete_button(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        content = resp.content.decode()
        assert paste.slug in content
        assert f'href="{paste.url}"' in content
        assert "Delete this paste" in content

    def test_shows_both_urls_in_full(self, client, fixture_bytes):
        # Absolute, because the displayed text is what someone selects by hand.
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        content = resp.content.decode()
        assert f"http://testserver/p/{paste.slug}/" in content
        assert f"http://testserver/p/{paste.slug}/manage/?token={token}" in content

    def test_shows_session_summary(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        models = " · ".join(paste.session_models)
        summary = (
            f"{paste.harness} · {models} · "
            f"{paste.turn_count} turns · {paste.tool_call_count} tool call"
        )
        assert summary in resp.content.decode()

    def test_summary_names_every_model_the_way_the_transcript_does(
        self, client, codex_fixtures_dir
    ):
        raw = (
            codex_fixtures_dir
            / "rollout-2026-09-14T10-20-48-01a0a04a-bfb2-7e12-8e42-9bdd2783d9d2.jsonl"
        ).read_bytes()
        paste, token = create_paste_from_upload(raw=raw, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        summary = "codex · gpt-5.6-luna · gpt-5.6-sol · 10 turns · 2 tool calls"
        assert summary in resp.content.decode()

    def test_no_summary_without_metadata(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        Paste.objects.filter(slug=paste.slug).update(
            harness=None, session_models=[], turn_count=None, tool_call_count=None
        )
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        assert "session-summary" not in resp.content.decode()

    def test_no_summary_after_deletion(self, client, fixture_bytes):
        # It describes a transcript nobody can read any more.
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        delete_paste(paste)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        assert "session-summary" not in resp.content.decode()

    def test_post_deletes_and_redirects(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        url = f"/p/{paste.slug}/manage/?token={token}"
        resp = client.post(url)
        assert resp.status_code == 302
        assert token in resp["Location"]
        paste.refresh_from_db()
        assert paste.deleted_at is not None

    def test_post_with_wrong_token(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.post(f"/p/{paste.slug}/manage/?token=wrong")
        assert resp.status_code == 404
        paste.refresh_from_db()
        assert paste.deleted_at is None

    def test_manage_page_after_deletion(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        delete_paste(paste)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        assert resp.status_code == 200
        content = resp.content.decode()
        assert "(deleted)" in content
        assert "Delete this paste" not in content
        assert f'href="{paste.url}"' not in content

    def test_post_on_already_deleted_is_noop(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        delete_paste(paste)
        paste.refresh_from_db()
        first_deleted_at = paste.deleted_at
        url = f"/p/{paste.slug}/manage/?token={token}"
        resp = client.post(url)
        assert resp.status_code == 200
        paste.refresh_from_db()
        assert paste.deleted_at == first_deleted_at

    def test_referrer_meta_tag(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.get(f"/p/{paste.slug}/manage/?token={token}")
        assert "strict-origin-when-cross-origin" in resp.content.decode()


@pytest.mark.django_db
class TestApiDelete:
    def test_deletes_paste(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.delete(
            f"/api/p/{paste.slug}",
            headers={"X-Delete-Token": token},
        )
        assert resp.status_code == 204
        paste.refresh_from_db()
        assert paste.deleted_at is not None

    def test_wrong_token_returns_404(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        resp = client.delete(
            f"/api/p/{paste.slug}",
            headers={"X-Delete-Token": "wrong"},
        )
        assert resp.status_code == 404
        paste.refresh_from_db()
        assert paste.deleted_at is None

    def test_nonexistent_slug_returns_404(self, client):
        resp = client.delete(
            "/api/p/nonexistent",
            headers={"X-Delete-Token": "whatever"},
        )
        assert resp.status_code == 404

    def test_idempotent(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        headers = {"X-Delete-Token": token}
        resp1 = client.delete(f"/api/p/{paste.slug}", headers=headers)
        resp2 = client.delete(f"/api/p/{paste.slug}", headers=headers)
        assert resp1.status_code == 204
        assert resp2.status_code == 204

    def test_paste_view_404_after_delete(self, client, fixture_bytes):
        paste, token = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        client.delete(
            f"/api/p/{paste.slug}",
            headers={"X-Delete-Token": token},
        )
        resp = client.get(f"/p/{paste.slug}/")
        assert resp.status_code == 404


@pytest.mark.django_db
class TestEndToEndDelete:
    def test_web_upload_then_manage_then_delete(self, client, fixture_bytes):
        upload_resp = client.post("/", {"file": as_upload(fixture_bytes)})
        manage_url = upload_resp["Location"]
        manage_resp = client.get(manage_url)
        assert manage_resp.status_code == 200
        assert "Delete this paste" in manage_resp.content.decode()

        delete_resp = client.post(manage_url)
        assert delete_resp.status_code == 302

        paste = Paste.objects.first()
        assert paste.deleted_at is not None
        assert client.get(f"/p/{paste.slug}/").status_code == 404

    def test_api_upload_then_api_delete(self, client, fixture_bytes):
        upload_resp = client.post("/api/upload", {"file": as_upload(fixture_bytes)})
        data = upload_resp.json()
        assert client.get(f"/p/{data['slug']}/").status_code == 200

        delete_resp = client.delete(
            f"/api/p/{data['slug']}",
            headers={"X-Delete-Token": data["delete_token"]},
        )
        assert delete_resp.status_code == 204
        assert client.get(f"/p/{data['slug']}/").status_code == 404

    def test_api_upload_then_web_delete(self, client, fixture_bytes):
        upload_resp = client.post("/api/upload", {"file": as_upload(fixture_bytes)})
        data = upload_resp.json()

        manage_url = f"/p/{data['slug']}/manage/?token={data['delete_token']}"
        client.post(manage_url)

        assert client.get(f"/p/{data['slug']}/").status_code == 404


def as_upload(data: bytes, name: str = "session.jsonl"):
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


@pytest.mark.django_db
class TestFutureDatedUpload:
    """The fixture is from 2026-01-20, so an upload "before" then is one it postdates."""

    @pytest.fixture(autouse=True)
    def clock_before_fixture(self, monkeypatch):
        monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 1, 20, 9, 0, tzinfo=UTC))

    def test_api_rejects_with_400(self, client, fixture_bytes):
        resp = client.post("/api/upload", {"file": as_upload(fixture_bytes)})
        assert resp.status_code == 400
        assert "dated after the upload" in resp.json()["error"]
        assert Paste.objects.count() == 0

    def test_web_form_shows_why(self, client, fixture_bytes):
        resp = client.post("/", {"file": as_upload(fixture_bytes)})
        assert resp.status_code == 200
        assert "dated after the time of upload" in resp.content.decode()
        assert Paste.objects.count() == 0


@pytest.mark.django_db
class TestNotASession:
    """A file no adapter finds a turn in, such as the web shell a bot once uploaded."""

    WEB_SHELL = b'<?php system($_GET["c"]); ?>\n'

    @pytest.mark.parametrize("query", ["", "?harness=codex"])
    def test_api_rejects_with_400(self, client, query):
        resp = client.post(f"/api/upload{query}", {"file": as_upload(self.WEB_SHELL)})
        assert resp.status_code == 400
        assert "no turns" in resp.json()["error"]
        assert Paste.objects.count() == 0

    @pytest.mark.parametrize(
        "data", [b"123", b"[1, 2]", b"null", "{}".encode("utf-16"), b'{"info": 1, "messages": 2}']
    )
    def test_shape_an_adapter_chokes_on_is_a_400(self, client, data):
        resp = client.post("/api/upload", {"file": as_upload(data)})
        assert resp.status_code == 400
        assert Paste.objects.count() == 0

    def test_web_form_shows_why(self, client):
        resp = client.post("/", {"file": as_upload(self.WEB_SHELL)})
        assert resp.status_code == 200
        assert "no conversation turns" in resp.content.decode()
        assert Paste.objects.count() == 0


@pytest.mark.django_db
class TestHeadRequests:
    """Link checkers and uptime monitors probe with HEAD."""

    def test_landing_page(self, client):
        assert client.head("/").status_code == 200

    def test_paste_and_raw(self, client, fixture_bytes):
        paste, _ = create_paste_from_upload(raw=fixture_bytes, uploader_ip=None)
        assert client.head(paste.url).status_code == 200
        assert client.head(f"/raw/{paste.slug}.jsonl").status_code == 200


@pytest.mark.django_db
def test_raw_download_leaves_out_what_the_page_hides(client):
    hidden = {"type": "attachment", "attachment": {"content": "# CLAUDE.md"}}
    shown = {"type": "user", "message": {"role": "user", "content": "hello"}}
    upload = f"{json.dumps(hidden)}\n{json.dumps(shown)}\n".encode()
    slug = client.post("/api/upload", {"file": as_upload(upload)}).json()["slug"]
    raw = gzip.decompress(client.get(f"/raw/{slug}.jsonl").content)
    assert raw == f"{json.dumps(shown)}\n".encode()
