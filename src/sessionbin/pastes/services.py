import hashlib
from datetime import timedelta

from django.utils import timezone
from django.utils.crypto import get_random_string

from sessionbin.adapters import parse as adapter_parse
from sessionbin.pastes.models import DELETE_TOKEN_LENGTH, Paste, hash_token
from sessionbin.pastes.render import RENDERER_VERSION, render
from sessionbin.schema.types import Session
from sessionbin.security.redact import redact_secrets
from sessionbin.storage.factory import get_storage

# Room for the uploader's clock to run ahead. Hand-written spam sessions have been dated
# four to sixteen minutes past their own upload.
FUTURE_TOLERANCE = timedelta(minutes=2)


class FutureTimestampError(ValueError):
    pass


def check_not_future(session: Session) -> None:
    """Reject a session dated after its own upload, which no real recording can be.

    A timestamp without an offset is skipped rather than guessed at.
    """
    limit = timezone.now() + FUTURE_TOLERANCE
    for turn in session.turns:
        for stamp in (turn.timestamp, turn.ended_at):
            if stamp and stamp.tzinfo and stamp > limit:
                raise FutureTimestampError


def create_paste_from_upload(
    *,
    raw: bytes,
    uploader_ip: str | None,
    harness: str | None = None,
) -> tuple[Paste, str]:
    redacted = redact_secrets(raw)
    session, adapter_version = adapter_parse(redacted, harness=harness)
    check_not_future(session)
    html = render(session)

    token = get_random_string(DELETE_TOKEN_LENGTH)
    paste = Paste(
        sha256=hashlib.sha256(redacted).hexdigest(),
        size_bytes=len(redacted),
        renderer_version=RENDERER_VERSION,
        adapter_version=adapter_version,
        uploader_ip=uploader_ip,
        harness=session.harness,
        session_models=session.models,
        turn_count=session.turn_count,
        tool_call_count=session.tool_call_count,
        delete_token_hash=hash_token(token),
    )

    storage = get_storage()
    storage.write_raw(paste.slug, redacted)
    storage.write_fragment(paste.slug, html)
    try:
        paste.save()
    except Exception:
        storage.delete(paste.slug)
        raise
    return paste, token


def delete_paste(paste: Paste) -> None:
    if paste.deleted_at is not None:
        return
    paste.deleted_at = timezone.now()
    paste.save(update_fields=["deleted_at"])
    get_storage().delete(paste.slug)
