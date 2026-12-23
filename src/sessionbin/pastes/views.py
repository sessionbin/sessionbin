import logging

from django.conf import settings
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_http_methods, require_safe
from ninja.throttling import AnonRateThrottle

from sessionbin.pastes.forms import UploadForm
from sessionbin.pastes.models import Paste, hash_token
from sessionbin.pastes.services import (
    FutureTimestampError,
    NotASessionError,
    create_paste_from_upload,
    delete_paste,
)
from sessionbin.security.redact import RedactionError
from sessionbin.storage.exceptions import NotFoundError
from sessionbin.storage.factory import get_storage

logger = logging.getLogger(__name__)

SCAN_FAILED_MESSAGE = "The secret scan could not finish, so nothing was stored. Please try again."

RATE_LIMITED_MESSAGE = "Too many uploads from your address. Please wait a minute and retry."

FUTURE_TIMESTAMP_MESSAGE = (
    "This session is dated after the time of upload, so nothing was stored. "
    "Check the clock on the computer that recorded it."
)

NOT_A_SESSION_MESSAGE = (
    "This file has no conversation turns, so nothing was stored. "
    "Upload a session file from one of the supported harnesses."
)

upload_throttle = AnonRateThrottle(settings.SESSIONBIN["UPLOAD_RATE"])


def session_stats(paste: Paste) -> list[str]:
    stats = []
    if paste.turn_count is not None:
        stats.append(f"{paste.turn_count} turn{pluralize(paste.turn_count)}")
    if paste.tool_call_count is not None:
        stats.append(f"{paste.tool_call_count} tool call{pluralize(paste.tool_call_count)}")
    return stats


def build_og_description(paste: Paste) -> str:
    if not paste.harness:
        return "Agentic coding session transcript on sessionbin."
    parts = [f"{paste.harness} session"]
    if paste.session_models:
        parts[0] += f" ({', '.join(paste.session_models)})"
    stats = session_stats(paste)
    if stats:
        parts.append(", ".join(stats))
    desc = " — ".join(parts)
    if len(desc) > 250:
        return desc[:247] + "..."
    return desc


@require_safe
@cache_control(public=True, max_age=86400)
def view_paste(request, slug: str):
    paste = get_object_or_404(Paste, slug=slug)
    if paste.is_deleted:
        raise Http404
    storage = get_storage()
    try:
        fragment = storage.read_fragment(slug)
    except NotFoundError:
        raise Http404
    og_description = build_og_description(paste)
    response = render(
        request,
        "pastes/paste.html",
        {
            "paste": paste,
            "fragment": fragment,
            "og_description": og_description,
        },
    )
    # Pastes are anonymous uploads, so search engines get none of them. Link previews
    # read the OpenGraph tags and are unaffected.
    response["X-Robots-Tag"] = "noindex"
    return response


@require_safe
@cache_control(public=True, max_age=86400)
def raw_paste(request, slug: str):
    paste = get_object_or_404(Paste, slug=slug)
    if paste.is_deleted:
        raise Http404
    storage = get_storage()
    try:
        data = storage.read_raw(slug)
    except NotFoundError:
        raise Http404
    response = HttpResponse(data, content_type="application/jsonl")
    response["Content-Encoding"] = "gzip"
    response["Content-Disposition"] = f'attachment; filename="{slug}.jsonl"'
    response["X-Robots-Tag"] = "noindex"
    return response


@require_http_methods(["GET", "HEAD", "POST"])
def upload_view(request):
    form = UploadForm(request.POST or None, request.FILES or None)
    status = 200
    if request.method == "POST":
        if not upload_throttle.allow_request(request):
            form.add_error(None, RATE_LIMITED_MESSAGE)
            status = 429
        elif form.is_valid():
            raw = form.cleaned_data["file"].read()
            try:
                paste, delete_token = create_paste_from_upload(
                    raw=raw,
                    uploader_ip=request.META.get("REMOTE_ADDR"),
                )
            except RedactionError:
                logger.exception("secret scan failed")
                form.add_error(None, SCAN_FAILED_MESSAGE)
            except FutureTimestampError:
                logger.warning("rejected an upload dated in the future")
                form.add_error(None, FUTURE_TIMESTAMP_MESSAGE)
            except NotASessionError:
                logger.warning("rejected an upload that is not a session")
                form.add_error(None, NOT_A_SESSION_MESSAGE)
            else:
                return redirect(f"{paste.url}manage/?token={delete_token}")
    return render(request, "pastes/landing.html", {"form": form}, status=status)


@require_http_methods(["GET", "POST"])
def manage_paste(request, slug: str):
    paste = get_object_or_404(Paste, slug=slug)
    token = request.GET.get("token", "")
    if not constant_time_compare(paste.delete_token_hash, hash_token(token)):
        raise Http404

    if request.method == "POST" and paste.deleted_at is None:
        delete_paste(paste)
        return redirect(f"{request.path}?token={token}")

    summary = (
        ([paste.harness] if paste.harness else []) + paste.session_models + session_stats(paste)
    )
    return render(
        request,
        "pastes/manage.html",
        {
            "paste": paste,
            "paste_url": request.build_absolute_uri(paste.url),
            "manage_url": request.build_absolute_uri(f"{paste.url}manage/?token={token}"),
            "session_summary": " · ".join(summary),
        },
    )
