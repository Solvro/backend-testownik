SPECTACULAR_SETTINGS = {
    "TITLE": "Testownik API",
    "DESCRIPTION": "API documentation for Testownik application",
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
    "ENUM_NAME_OVERRIDES": {
        "AccountLevelEnum": "users.models.AccountLevel.choices",
        "AccountLevelGrantSourceEnum": "users.models.AccountLevelGrantSource.choices",
        "SourceEnum": "quizzes.models.QuizVersionSource.choices",
    },
}
