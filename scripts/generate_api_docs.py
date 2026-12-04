"""Regenerate docs/api/README.md from the live OpenAPI schema (X1).

    python scripts/generate_api_docs.py
CI can run this and fail on a diff so the reference never drifts again.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("JWT_SECRET_KEY", "docs-only-" + "x" * 40)
os.environ.setdefault("SUPABASE_URL", "https://docs.invalid")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "eyJhbGciOiAiSFMyNTYifQ.eyJyb2xlIjogInNlcnZpY2Vfcm9sZSJ9.sig")
os.environ.setdefault("MQTT_ENABLED", "false")

from main import app  # noqa: E402


def auth_of(op: dict) -> str:
    deps = str(op.get("security", "")) + str(op.get("parameters", ""))
    if "X-Device-Key" in deps or "x-device-key" in deps:
        return "device key"
    return "bearer" if op.get("security") else "none"


def main() -> None:
    spec = app.openapi()
    lines = [
        "# FlexTraff API reference",
        "",
        f"Generated from the OpenAPI schema of version {spec['info']['version']} by "
        "`scripts/generate_api_docs.py`. Do not edit by hand.",
        "",
        "* Base path for new clients: `/api/v1/...`. Unversioned traffic paths are deprecated aliases.",
        "* Auth: `Authorization: Bearer <access token>` unless noted. Devices use `X-Device-Key`.",
        "* Errors always have the shape `{\"detail\": ...}` (a string, or a list for 422 validation errors).",
        "* Interactive docs: `/docs` (disabled when APP_ENV=production).",
        "",
    ]
    by_tag = {}
    for path, methods in sorted(spec["paths"].items()):
        for method, op in methods.items():
            tag = (op.get("tags") or ["other"])[0]
            by_tag.setdefault(tag, []).append((method.upper(), path, op))
    for tag in sorted(by_tag):
        lines += [f"## {tag}", "", "| Method | Path | Auth | Summary |", "|---|---|---|---|"]
        for method, path, op in by_tag[tag]:
            summary = (op.get("summary") or "").replace("|", "/")
            if op.get("deprecated"):
                summary = "**deprecated** " + summary
            lines.append(f"| {method} | `{path}` | {auth_of(op)} | {summary} |")
        lines.append("")
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "api", "README.md")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
