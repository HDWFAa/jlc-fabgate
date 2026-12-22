"""Build a portable single-file copy of the current showcase for offline review."""
from base64 import b64encode
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def main() -> None:
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    # The portable file has no browser cache keys or network requests.
    page = re.sub(r'(showcase/[\w-]+\.(?:css|js))\?v=[\w.-]+(?=")', r'\1', page)
    for name, mime in (("mark.svg", "image/svg+xml"), ("pcb.webp", "image/webp")):
        asset = "showcase/" + name
        encoded = b64encode((DOCS / asset).read_bytes()).decode("ascii")
        page = page.replace(f'"{asset}"', f'"data:{mime};base64,{encoded}"')

    for name in ("style", "experiments"):
        path = f"showcase/{name}.css"
        css = (DOCS / path).read_text(encoding="utf-8")
        page = page.replace(f'<link rel="stylesheet" href="{path}">', f"<style>{css}</style>")
    scripts = []
    for name in ("evidence", "content", "layers", "scenes", "motion", "experiments", "app"):
        path = f"showcase/{name}.js"
        page = page.replace(f'<script defer src="{path}"></script>', "")
        js = (DOCS / path).read_text(encoding="utf-8")
        js = re.sub(r"</script", r"<\\/script", js, flags=re.IGNORECASE)
        scripts.append(f"<script>{js}</script>")
    # Inline scripts run immediately, so they must follow the page elements.
    page = page.replace("</body>", "\n".join(scripts) + "\n</body>")
    if re.search(r'(src|href)="showcase/', page):
        raise SystemExit("Found an unpacked asset. Update pack_showcase.py before exporting.")
    target = ROOT / "dist/JLC-FabGate.html"
    target.parent.mkdir(exist_ok=True)
    target.write_text(page, encoding="utf-8")
    print(f"Exported {target.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
