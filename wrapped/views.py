from constance import config as constance_config
from django.views.decorators.cache import cache_control
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAdminUser
from rest_framework.request import Request
from rest_framework.response import Response

from wrapped import config
from wrapped.models import WrappedReport

TERM_PARAMETER = OpenApiParameter(
    "term",
    str,
    description="Term id, for example `2025/26-L`. Defaults to the newest term that can be shown.",
)

# Clients tell these apart by the error code, all with status 404.
AVAILABILITY_NOTE = (
    " Responds with 404 and the code `wrapped_disabled` when the current edition is switched off, "
    "`wrapped_not_open` before it opens, or `wrapped_unknown_term` when the term has no Wrapped."
)


def _disabled() -> NotFound:
    return NotFound("Wrapped is not available.", code="wrapped_disabled")


def _not_open() -> NotFound:
    return NotFound("Wrapped for this term is not open yet.", code="wrapped_not_open")


def _unknown_term() -> NotFound:
    return NotFound("There is no Wrapped for this term.", code="wrapped_unknown_term")


def _empty_payload(term, *, is_global: bool) -> dict:
    """Shown when there is no activity in the term."""
    return {
        "is_empty": True,
        "is_global": is_global,
        "term": term.id if term is not None else None,
        "season": config.season_block(term) if term is not None else None,
    }


def _term_payload(term_id: str, reports, *, is_global: bool) -> dict:
    if not config.is_real_term(term_id):
        raise _unknown_term()

    match config.availability(term_id):
        case config.Availability.NOT_OPEN:
            raise _not_open()
        case config.Availability.DISABLED:
            raise _disabled()

    report = reports.filter(term_id=term_id).first()
    if report is not None:
        return report.to_payload()

    # Someone without activity gets the empty state, but only once the term has reports.
    any_report = WrappedReport.objects.filter(term_id=term_id).select_related("term").first()
    if any_report is None:
        raise _not_open() if term_id == constance_config.WRAPPED_CURRENT_TERM else _unknown_term()
    return _empty_payload(any_report.term, is_global=is_global)


def _latest_payload(reports, *, is_global: bool) -> dict:
    if not constance_config.WRAPPED_ENABLED:
        raise _disabled()

    for report in reports.order_by("-term__finish_date"):
        if config.availability(report.term_id) == config.Availability.OPEN:
            return report.to_payload()
    return _empty_payload(config.select_term(), is_global=is_global)


def _wrapped_response(request: Request, reports, *, is_global: bool) -> Response:
    reports = reports.select_related("term").prefetch_related("top_quizzes")
    term_id = request.query_params.get("term")
    if term_id is None:
        return Response(_latest_payload(reports, is_global=is_global))
    return Response(_term_payload(term_id, reports, is_global=is_global))


@extend_schema(
    parameters=[TERM_PARAMETER],
    responses=OpenApiTypes.OBJECT,
    summary="Get Testownik Wrapped",
    description="Returns the current user's Wrapped report for a term, or the empty state when they had no "
    "activity in it." + AVAILABILITY_NOTE,
)
@cache_control(private=True, no_store=True)
@api_view(["GET"])
def get_wrapped(request: Request) -> Response:
    reports = WrappedReport.objects.filter(user=request.user, is_global=False)
    return _wrapped_response(request, reports, is_global=False)


@extend_schema(
    parameters=[TERM_PARAMETER],
    responses=OpenApiTypes.OBJECT,
    summary="Get global Testownik Wrapped",
    description="Platform-wide Wrapped for a term, for staff only: it can quote private quizzes." + AVAILABILITY_NOTE,
)
@cache_control(private=True, no_store=True)
@api_view(["GET"])
@permission_classes([IsAdminUser])
def get_wrapped_global(request: Request) -> Response:
    return _wrapped_response(request, WrappedReport.objects.filter(is_global=True), is_global=True)
