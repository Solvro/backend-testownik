from drf_spectacular.utils import OpenApiResponse
from drf_standardized_errors.openapi import AutoSchema
from drf_standardized_errors.openapi_serializers import (
    Error401Serializer,
    Error403Serializer,
    ErrorResponse401Serializer,
    ErrorResponse403Serializer,
)
from rest_framework import serializers


class AuthErrorSerializer(Error401Serializer):
    code = serializers.ChoiceField(
        choices=[
            "authentication_failed",
            "not_authenticated",
            "no_active_account",
            "user_banned",
            "token_not_valid",
            "bad_authorization_header",
            "user_not_found",
            "user_inactive",
            "password_changed",
        ]
    )


class AccessErrorSerializer(Error403Serializer):
    code = serializers.ChoiceField(
        choices=[
            "permission_denied",
            "user_banned",
            "guest_not_allowed",
            "ai_disabled",
            "account_disabled",
        ]
    )


class AuthErrorResponseSerializer(ErrorResponse401Serializer):
    errors = AuthErrorSerializer(many=True)


class AccessErrorResponseSerializer(ErrorResponse403Serializer):
    errors = AccessErrorSerializer(many=True)


class BadRequestErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()
    attr = serializers.CharField(allow_null=True)


class BadRequestResponseSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["validation_error", "client_error"])
    errors = BadRequestErrorSerializer(many=True)


class APISchema(AutoSchema):
    def _get_response_for_code(self, serializer, status_code, media_types=None, direction="response"):
        # A description-only response suppresses the package's automatic error schema.
        # Leave explicit payloads (including quota decisions) intact.
        if (
            direction == "response"
            and status_code in self._get_allowed_error_status_codes()
            and isinstance(serializer, OpenApiResponse)
            and serializer.response is None
        ):
            body = (
                BadRequestResponseSerializer
                if status_code == "400"
                else self._get_error_response_serializer(status_code)
            )
            serializer = OpenApiResponse(body, description=serializer.description, examples=serializer.examples)
        return super()._get_response_for_code(serializer, status_code, media_types, direction)

    def _get_http400_serializer(self):
        # Raw request schemas cannot supply field-specific validation codes.
        if self.method in {"POST", "PUT", "PATCH"} and isinstance(self.get_request_serializer(), dict):
            return BadRequestResponseSerializer
        return super()._get_http400_serializer()
