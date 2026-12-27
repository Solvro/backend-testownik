SPECTACULAR_SETTINGS = {
    "TITLE": "Testownik API",
    "DESCRIPTION": (
        "REST errors contain a type and an errors array. Each error has a machine-readable code, "
        "a detail message and a nullable attr (dotted field path for validation errors). "
        "For user_banned, detail contains the ban reason. AI quota decisions (409/429), "
        "OAuth protocol responses and MCP tool results retain their own formats."
    ),
    "VERSION": "1.0.0",
    # Tags come from the first path segment after this prefix. Without it the prefix is guessed
    # from all paths, `/.well-known/` makes that `/`, and every endpoint lands under `api`.
    "SCHEMA_PATH_PREFIX": "/api",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SWAGGER_UI_SETTINGS": {
        "deepLinking": True,
        "persistAuthorization": True,
    },
    "SERVE_PUBLIC": True,
    "SERVE_PERMISSIONS": ["rest_framework.permissions.AllowAny"],
    "POSTPROCESSING_HOOKS": ["drf_standardized_errors.openapi_hooks.postprocess_schema_enums"],
    "ENUM_NAME_OVERRIDES": {
        "ValidationErrorEnum": "drf_standardized_errors.openapi_serializers.ValidationErrorEnum.choices",
        "ClientErrorEnum": "drf_standardized_errors.openapi_serializers.ClientErrorEnum.choices",
        "ServerErrorEnum": "drf_standardized_errors.openapi_serializers.ServerErrorEnum.choices",
        "ErrorCode401Enum": "drf_standardized_errors.openapi_serializers.ErrorCode401Enum.choices",
        "ErrorCode403Enum": "drf_standardized_errors.openapi_serializers.ErrorCode403Enum.choices",
        "ErrorCode404Enum": "drf_standardized_errors.openapi_serializers.ErrorCode404Enum.choices",
        "ErrorCode405Enum": "drf_standardized_errors.openapi_serializers.ErrorCode405Enum.choices",
        "ErrorCode406Enum": "drf_standardized_errors.openapi_serializers.ErrorCode406Enum.choices",
        "ErrorCode415Enum": "drf_standardized_errors.openapi_serializers.ErrorCode415Enum.choices",
        "ErrorCode429Enum": "drf_standardized_errors.openapi_serializers.ErrorCode429Enum.choices",
        "ErrorCode500Enum": "drf_standardized_errors.openapi_serializers.ErrorCode500Enum.choices",
        "AccountLevelEnum": "users.models.AccountLevel.choices",
        "AccountLevelGrantSourceEnum": "users.models.AccountLevelGrantSource.choices",
        "SourceEnum": "quizzes.models.QuizVersionSource.choices",
    },
}
