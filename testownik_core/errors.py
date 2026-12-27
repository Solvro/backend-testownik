from django.http import JsonResponse
from django.views.defaults import page_not_found
from drf_standardized_errors.formatter import ExceptionFormatter
from drf_standardized_errors.types import Error
from rest_framework_simplejwt.exceptions import AuthenticationFailed


class APIExceptionFormatter(ExceptionFormatter):
    def get_errors(self):
        # SimpleJWT's detail is a single error with metadata, not a serializer field map.
        if isinstance(self.exc, AuthenticationFailed):
            detail = self.exc.detail
            return [Error(str(detail["code"]), str(detail["detail"]), None)]
        return super().get_errors()


def api_error(status, code, detail):
    """Django errors outside DRF dispatch."""
    return JsonResponse(
        {
            "type": "server_error" if status >= 500 else "client_error",
            "errors": [{"code": code, "detail": detail, "attr": None}],
        },
        status=status,
    )


def not_found(request, exception):
    if request.path_info.startswith("/api/") and not request.path_info.startswith("/api/admin/"):
        return api_error(404, "not_found", "Not found.")
    return page_not_found(request, exception)
