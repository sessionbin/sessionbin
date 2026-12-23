import logging

from django.conf import settings
from django.http import Http404, HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare
from ninja import File, Header, Router, Status
from ninja.files import UploadedFile
from ninja.throttling import AnonRateThrottle

from sessionbin.adapters import ADAPTERS
from sessionbin.pastes.models import Paste, hash_token
from sessionbin.pastes.services import (
    FutureTimestampError,
    NotASessionError,
    create_paste_from_upload,
    delete_paste,
)
from sessionbin.security.redact import RedactionError

logger = logging.getLogger(__name__)

router = Router()

FUTURE_TIMESTAMP_MESSAGE = (
    "session is dated after the upload; check the clock of the machine that recorded it"
)

NOT_A_SESSION_MESSAGE = "no turns found; this is not a session file from a supported harness"


@router.post("/upload", throttle=[AnonRateThrottle(settings.SESSIONBIN["UPLOAD_RATE"])])
def upload(
    request: HttpRequest,
    file: UploadedFile = File(...),
    harness: str | None = None,
):
    # Validated here rather than with a Literal annotation so the caller gets the same
    # `{"error": ...}` shape as the other upload failures; ninja would reject an unknown
    # value with a 422 schema error before this ran.
    if harness is not None and harness not in ADAPTERS:
        return JsonResponse(
            {"error": f"unknown harness: {harness}", "valid": list(ADAPTERS)},
            status=400,
        )
    max_bytes = settings.SESSIONBIN["MAX_UPLOAD_BYTES"]
    if file.size and file.size > max_bytes:
        return JsonResponse({"error": "file too large", "max_bytes": max_bytes}, status=413)
    raw = file.read()
    try:
        paste, delete_token = create_paste_from_upload(
            raw=raw,
            uploader_ip=request.META.get("REMOTE_ADDR"),
            harness=harness,
        )
    except RedactionError:
        logger.exception("secret scan failed")
        return JsonResponse({"error": "secret scan failed, nothing was stored"}, status=503)
    except FutureTimestampError:
        logger.warning("rejected an upload dated in the future")
        return JsonResponse({"error": FUTURE_TIMESTAMP_MESSAGE}, status=400)
    except NotASessionError:
        logger.warning("rejected an upload that is not a session")
        return JsonResponse({"error": NOT_A_SESSION_MESSAGE}, status=400)
    return {
        "slug": paste.slug,
        "url": request.build_absolute_uri(paste.url),
        "delete_token": delete_token,
    }


@router.delete("/p/{slug}", response={204: None, 404: dict})
def api_delete(request: HttpRequest, slug: str, x_delete_token: str = Header(...)):
    paste = get_object_or_404(Paste, slug=slug)
    if not constant_time_compare(paste.delete_token_hash, hash_token(x_delete_token)):
        raise Http404
    delete_paste(paste)
    return Status(204, None)
