"""Compile every Django template owned by an AlgoBot application.

Third-party package templates are deliberately excluded: their optional tag
libraries and runtime integrations are validated by their owning dependencies.
"""
from pathlib import Path
import os
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "deriv_platform.settings")

import django
from django.template import TemplateSyntaxError, engines


def main() -> int:
    django.setup()
    engine = engines["django"]
    app_root = PROJECT_ROOT / "apps"
    template_roots = sorted(path for path in app_root.glob("*/templates") if path.is_dir())
    files = sorted(file for root in template_roots for file in root.rglob("*.html"))
    if not files:
        print("No app-owned Django templates found.")
        return 1

    failures = []
    for path in files:
        try:
            # Compile each physical file directly. Resolving by template name
            # could silently compile a same-named template from another app.
            engine.from_string(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, TemplateSyntaxError) as exc:
            failures.append(f"{path.relative_to(PROJECT_ROOT)}: {type(exc).__name__}: {exc}")
        except Exception as exc:
            failures.append(f"{path.relative_to(PROJECT_ROOT)}: {type(exc).__name__}: {exc}")

    if failures:
        print("App-owned template compilation failures:")
        print("\\n".join(failures))
        return 1
    print(f"Compiled {len(files)} app-owned Django templates successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
