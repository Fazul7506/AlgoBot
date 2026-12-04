"""Middleware helpers for low-value automated probes.

AlgoBot is not a WordPress installation or a generic file server. Internet
scanners routinely probe common CMS paths, dotfiles, credentials, deployment
manifests, and debug endpoints. Reject those signatures before session,
authentication, admin routing, or application business logic.
"""
import re
from urllib.parse import unquote

from django.http import HttpResponseNotFound


class WordPressProbeMiddleware:
    """Short-circuit common reconnaissance requests with a uniform 404."""

    _PATH_MARKERS = (
        "/wp-admin/", "/wp-json/", "/wp-includes/", "/wp-content/",
        "/wp/v2/", "/wordpress/wp-", "/blog/wp-",
    )
    _ROOT_MARKERS = ("/wp/", "/wordpress/", "/blog/")
    _ALLOWED_HIDDEN_SEGMENTS = {".well-known"}
    _SENSITIVE_FILENAMES = {
        "dockerfile", "docker-compose.yml", "docker-compose.yaml",
        "composer.json", "composer.lock", "package-lock.json", "yarn.lock",
        "pnpm-lock.yaml", "sentry.properties", "server-info", "phpinfo",
        "phpinfo.php", "info.php", "actuator", "appsettings.json",
        "appsettings.production.json", "appsettings.development.json",
        "database.sql", "credentials", "credentials.ini", "credentials.json",
        "secrets.json", "auth.json", "config.env", "config.yaml", "config.yml",
        "config.php", "config.json", "config.js", "config.production.json",
        "runtime-config.js", "runtime-env.js", "env", "env.txt", "env.js", "env-config.js",
        # Exact configuration and deployment probes observed in production logs.
        "env.development.js", "env.production.js", "aws.env", "blog.env",
        "sendgrid.env", "database.yml", "databases.yml", "secrets.yml", "aws.yml",
        "config.properties", "parameters.yml", "cpanel.config", "robomongo.json",
        "redis.conf", "nuget.config", "web.config", "launchsettings.json",
        "local.xml", "env.php",
        "backup.sql", "db.sql", "dump.sql", "dbdump.sql", "mysql.sql",
        "db_backup.sql", "site.sql", "data.sql", "mysqldump.sql", "users.sql",
        "www.sql", "backup.zip", "site.zip", "backup.7z", "backup.tar.gz",
    }
    _SENSITIVE_PREFIXES = (
        "/.git/", "/.svn/", "/.hg/", "/.aws/", "/.docker/", "/.cursor/", "/.claude/",
        "/.ssh/", "/.config/", "/.npm/", "/.vscode/", "/_profiler/",
        "/actuator/", "/api/actuator/", "/vendor/composer/", "/vendor/phpunit/",
        "/storage/logs/", "/cgi-bin/", "/phpmyadmin/", "/pma/", "/adminer/",
        "/server-status/", "/server-info/",
        # Source-control metadata and framework configuration are never public.
        "/cvs/", "/_darcs/", "/.bzr/", "/app/etc/",
    )
    _SCRIPT_PROBE_SUFFIX = re.compile(
        r"\\.(?:php[0-9]*(?:\\.[0-9]+)?|phtml|phar|asp|aspx|jsp|cgi)"
        r"(?:\\.(?:bak|orig|old|swp|save|backup|tmp)|~)?$",
        re.I,
    )
    _ENV_PROBE_NAME = re.compile(r"env(?:[._-][a-z0-9_-]+)?$", re.I)
    _SUSPICIOUS_EXACT_PATHS = {"/null"}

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
        if normalized in cls._SUSPICIOUS_EXACT_PATHS or any(
            normalized == prefix.rstrip("/") or normalized.startswith(prefix)
            for prefix in cls._SENSITIVE_PREFIXES
        ):
            return True
        segments = [segment for segment in normalized.split("/") if segment]
        # This Django deployment has no PHP, ASP, JSP, CGI, or PHP-CGI runtime.
        # Reject alternate script suffixes (including .php7) before session,
        # authentication, request telemetry, or application routing.
        if any(
            cls._SCRIPT_PROBE_SUFFIX.search(segment)
            or cls._ENV_PROBE_NAME.fullmatch(segment)
            for segment in segments
        ):
            return True
        # Database dumps and common compressed dump variants are never public
        # application resources. Block them before Django sessions/auth/logging.
        if any(
            segment.endswith((".sql", ".sql.gz", ".sql.zip", ".sql.7z", ".sql.tar.gz"))
            for segment in segments
        ):
            return True
        if any(
            segment.startswith(".") and segment not in cls._ALLOWED_HIDDEN_SEGMENTS
            for segment in segments
        ):
            return True
        return any(segment in cls._SENSITIVE_FILENAMES for segment in segments)

    @classmethod
    def is_probe(cls, request):
        path = (request.path or "/").lower()
        query = (request.META.get("QUERY_STRING") or "").lower()
        method = request.method.upper()

        if cls.is_sensitive_path(path):
            return True
        if any(marker in path for marker in cls._PATH_MARKERS):
            return True
        if any(path == marker or path.startswith(marker) for marker in cls._ROOT_MARKERS):
            return "rest_route=" in query or method != "GET"
        return False

    def __call__(self, request):
        if not self.is_probe(request):
            return self.get_response(request)

        response = HttpResponseNotFound("Not found")
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class WordPressProbeLogFilter:
    """Hide known automated reconnaissance 404s from normal application logs."""

    def filter(self, record):
        request = getattr(record, "request", None)
        path = str(getattr(request, "path", "") or "").lower()
        message = str(record.getMessage() or "").lower()
        markers = (
            "/wp-admin/", "/wp-json/", "/wp-includes/", "/wp-content/",
            "/wp/v2/", "/wordpress/wp-", "/blog/wp-",
        )
        if any(marker in path or marker in message for marker in markers):
            return False
        if WordPressProbeMiddleware.is_sensitive_path(path):
            return False
        if "not found:" in message:
            probed_path = message.split("not found:", 1)[1].strip().split()[0]
            if WordPressProbeMiddleware.is_sensitive_path(probed_path):
                return False
        return True
