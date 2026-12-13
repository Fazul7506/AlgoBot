"""Early rejection of requests for private configuration and secret files.

This middleware is a narrow security boundary, not a reconnaissance scanner:
it does not inspect project files, enumerate routes, make network requests, or
write request contents to logs. It only normalizes the requested URL path and
returns a uniform 404 for known private-file signatures.
"""
import re
from urllib.parse import unquote

from django.http import HttpResponseNotFound


class SensitivePathGuardMiddleware:
    """Reject secret/configuration-file paths before sessions and app routing."""

    _SENSITIVE_PREFIXES = (
        "/.git/", "/.svn/", "/.hg/", "/.aws/", "/.docker/", "/.cursor/",
        "/.claude/", "/.ssh/", "/.config/", "/.npm/", "/.vscode/",
        "/_profiler/", "/actuator/", "/api/actuator/", "/vendor/composer/",
        "/vendor/phpunit/", "/storage/logs/", "/cgi-bin/", "/phpmyadmin/",
        "/pma/", "/adminer/", "/server-status/", "/server-info/", "/cvs/",
        "/_darcs/", "/.bzr/", "/app/etc/",
    )
    _SENSITIVE_FILENAMES = {
        "dockerfile", "docker-compose.yml", "docker-compose.yaml",
        "composer.json", "composer.lock", "package-lock.json", "yarn.lock",
        "pnpm-lock.yaml", "sentry.properties", "server-info", "phpinfo",
        "phpinfo.php", "info.php", "actuator", "appsettings.json",
        "appsettings.production.json", "appsettings.development.json",
        "database.sql", "credentials", "credentials.ini", "credentials.json",
        "secrets.json", "auth.json", "config.env", "config.yaml", "config.yml",
        "config.php", "config.json", "config.js", "config.production.json",
        "runtime-config.js", "runtime-env.js", "env", "env.txt", "env.js",
        "env-config.js", "env.development.js", "env.production.js", "aws.env",
        "blog.env", "sendgrid.env", "database.yml", "databases.yml",
        "secrets.yml", "aws.yml", "config.properties", "parameters.yml",
        "cpanel.config", "robomongo.json", "redis.conf", "nuget.config",
        "web.config", "launchsettings.json", "local.xml", "env.php",
        "backup.sql", "db.sql", "dump.sql", "dbdump.sql", "mysql.sql",
        "db_backup.sql", "site.sql", "data.sql", "mysqldump.sql", "users.sql",
        "www.sql", "backup.zip", "site.zip", "backup.7z", "backup.tar.gz",
    }
    _SCRIPT_SUFFIX = re.compile(
        r"\\.(?:php[0-9]*(?:\\.[0-9]+)?|phtml|phar|asp|aspx|jsp|cgi)"
        r"(?:\\.(?:bak|orig|old|swp|save|backup|tmp)|~)?$", re.I
    )
    _ENV_NAME = re.compile(r"env(?:[._-][a-z0-9_-]+)?$", re.I)
    _ALLOWED_HIDDEN_SEGMENTS = {".well-known"}

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def is_sensitive_path(cls, path):
        normalized = (path or "/").split("?", 1)[0].replace("\\\\", "/").lower()
        for _ in range(3):
            decoded = unquote(normalized)
            if decoded == normalized:
                break
            normalized = decoded
        normalized = normalized.rstrip("/") or "/"
        if any(normalized == prefix.rstrip("/") or normalized.startswith(prefix)
               for prefix in cls._SENSITIVE_PREFIXES):
            return True
        segments = [segment for segment in normalized.split("/") if segment]
        if any(cls._SCRIPT_SUFFIX.search(segment) or cls._ENV_NAME.fullmatch(segment)
               for segment in segments):
            return True
        if any(segment.endswith((".sql", ".sql.gz", ".sql.zip", ".sql.7z", ".sql.tar.gz"))
               for segment in segments):
            return True
        if any(segment.startswith(".") and segment not in cls._ALLOWED_HIDDEN_SEGMENTS
               for segment in segments):
            return True
        return any(segment in cls._SENSITIVE_FILENAMES for segment in segments)

    def __call__(self, request):
        if not self.is_sensitive_path(request.path):
            return self.get_response(request)
        response = HttpResponseNotFound("Not found")
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
