"""Compile all templates discovered through Django's installed-app template loader."""
from pathlib import Path
import os
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "deriv_platform.settings")

import django
from django.template import TemplateDoesNotExist, engines
from django.template.exceptions import TemplateSyntaxError


def main() -> int:
    django.setup()
    engine = engines["django"]
    loader = engine.engine.template_loaders
    roots = [Path(root) for item in loader for root in getattr(item, "get_dirs", lambda: [])()]
    files = sorted({path for root in roots if root.is_dir() for path in root.rglob("*.html")})
    if not files:
        print("No app-owned Django templates found.")
        return 1
    failures = []
    checked = set()
    for path in files:
        for root in roots:
            try:
                name = path.relative_to(root).as_posix()
            except ValueError:
                continue
            if name in checked:
                break
            checked.add(name)
            try:
                engine.get_template(name)
            except (TemplateDoesNotExist, TemplateSyntaxError) as exc:
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
            except Exception as exc:
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
            break
    if failures:
        print("Template compilation failures:")
        print("\n".join(failures))
        return 1
    print(f"Compiled {len(checked)} app-owned Django templates successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
