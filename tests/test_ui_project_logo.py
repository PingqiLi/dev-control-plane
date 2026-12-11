"""Tests for automatic managed-project favicon/logo discovery, safe serving, and UI rendering."""

from __future__ import annotations

import subprocess
from pathlib import Path

from dcp.core.auth import Authenticator
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.server import ControlPlaneApp, TrustedProxyConfig
from dcp.server.ui import (
    UI_CSP,
    UI_CSS,
    UI_SECURITY_HEADERS,
    clear_project_logo_cache,
    resolve_project_logo,
)
from dcp.server.ui.project_logo import MAX_LOGO_BYTES, is_valid_logo_bytes, score_logo_candidate

_VALID_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
_VALID_ICO = b"\x00\x00\x01\x00\x01\x00\x01\x01\x00\x00\x01\x00\x18\x00\x00\x00\x00\x00\x16\x00\x00\x00"
_ADAPTIVE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    b"<style>path{fill:#111827;}@media (prefers-color-scheme:dark){path{fill:#f8fafc;}}</style>"
    b'<defs><linearGradient id="g"><stop offset="0%" stop-color="#1d4ed8"/></linearGradient></defs>'
    b'<path fill="url(#g)" d="M4 28 L16 4 L28 28 Z"/></svg>'
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
    ).strip()


def _init_repo(repo: Path, files: dict[str, bytes]) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Logo Test")
    _git(repo, "config", "user.email", "logo@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    for rel, content in files.items():
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed repo")
    return repo


def _to_bare_repo(src_repo: Path, bare_dest: Path) -> Path:
    subprocess.run(["git", "clone", "--bare", str(src_repo), str(bare_dest)], check=True, capture_output=True)
    return bare_dest


def _register_project(
    app: ControlPlaneApp,
    pid: str,
    *,
    repo_path: Path | None = None,
    ui_config: dict | None = None,
) -> None:
    cfg: dict = {"task_display_prefixes": [{"label": "domain:core", "prefix": "CORE"}]}
    if repo_path is not None:
        cfg["verify"] = {"repo_path": str(repo_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}
    if ui_config is not None:
        cfg["ui"] = ui_config
    app.projects.register(
        ProjectSpec(
            project_id=pid,
            provider="local",
            host="localhost",
            repository_id=f"local/{pid}",
            repository_slug=f"org/{pid}",
            default_branch="main",
            adapter="generic.v1",
            config=cfg,
        )
    )


def test_logo_candidate_ranking_and_ignored_dirs() -> None:
    """Standard favicons beat generic icons/brand marks, and test/vendor directories are ignored."""
    assert score_logo_candidate("tests/fixtures/favicon.svg") is None
    assert score_logo_candidate("node_modules/pkg/public/favicon.png") is None
    assert score_logo_candidate("dist/favicon.ico") is None
    assert score_logo_candidate("src/random/photo.png") is None

    s_root_svg = score_logo_candidate("public/favicon.svg")
    s_app_svg = score_logo_candidate("apps/web_ui/public/favicon.svg")
    s_pkg_png = score_logo_candidate("src/demo/server/ui/assets/favicon.png")
    s_touch = score_logo_candidate("apps/web_ui/public/apple-touch-icon.png")
    s_tauri = score_logo_candidate("apps/web_ui/src-tauri/icons/icon.png")
    s_brand = score_logo_candidate("assets/brand/demo-icon.svg")

    assert all(x is not None for x in (s_root_svg, s_app_svg, s_pkg_png, s_touch, s_tauri, s_brand))
    assert s_root_svg < s_app_svg < s_pkg_png < s_touch < s_tauri < s_brand  # type: ignore[operator]


def test_logo_validation_allows_adaptive_svg_and_rejects_unsafe_or_corrupt() -> None:
    """Validator accepts valid PNG/ICO/adaptive SVG and rejects scripts, handlers, external imports, and bad magic."""
    assert is_valid_logo_bytes("favicon.png", _VALID_PNG)
    assert is_valid_logo_bytes("favicon.ico", _VALID_ICO)
    assert is_valid_logo_bytes("favicon.svg", _ADAPTIVE_SVG)

    assert not is_valid_logo_bytes("favicon.png", b"not-a-png")
    assert not is_valid_logo_bytes("favicon.ico", b"not-an-ico")
    assert not is_valid_logo_bytes("favicon.png", _VALID_PNG + b"\x00" * (MAX_LOGO_BYTES + 1))
    assert not is_valid_logo_bytes("favicon.svg", b'<svg><script>alert(1)</script></svg>')
    assert not is_valid_logo_bytes("favicon.svg", b'<svg onload="alert(1)"><path d="M0 0"/></svg>')
    assert not is_valid_logo_bytes("favicon.svg", b'<svg><foreignObject><div>x</div></foreignObject></svg>')
    assert not is_valid_logo_bytes("favicon.svg", b'<svg><style>@import url("https://evil.example/a.css");</style></svg>')
    assert not is_valid_logo_bytes("favicon.svg", b'<svg><image href="https://evil.example/x.png"/></svg>')


def test_resolve_project_logo_bare_repo_fallback_override_and_cache_invalidation(tmp_path: Path) -> None:
    """Resolves standard logos from bare & worktree repos, falls back past unsafe SVG, honors config override, and refreshes on new commits."""
    clear_project_logo_cache()

    # 1. Bare repo with monorepo frontend favicon.svg + Tauri fallback icon
    work1 = _init_repo(
        tmp_path / "work1",
        {
            "apps/ui_frontend/public/favicon.svg": _ADAPTIVE_SVG,
            "apps/ui_frontend/public/apple-touch-icon.png": _VALID_PNG,
            "apps/ui_frontend/src-tauri/icons/icon.png": _VALID_PNG,
            "tests/fixtures/favicon.png": _VALID_PNG,
        },
    )
    bare1 = _to_bare_repo(work1, tmp_path / "repo1.git")
    logo1 = resolve_project_logo({"project_id": "p1", "default_branch": "main", "config": {"verify": {"repo_path": str(bare1)}}})
    assert logo1 is not None
    assert logo1.rel_path == "apps/ui_frontend/public/favicon.svg"
    assert logo1.content_type == "image/svg+xml"
    assert logo1.data == _ADAPTIVE_SVG

    # 2. Unsafe favicon.svg automatically falls back to safe apple-touch-icon.png
    work2 = _init_repo(
        tmp_path / "work2",
        {
            "public/favicon.svg": b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            "public/apple-touch-icon.png": _VALID_PNG,
        },
    )
    logo2 = resolve_project_logo({"project_id": "p2", "default_branch": "main", "config": {"verify": {"repo_path": str(work2)}}})
    assert logo2 is not None
    assert logo2.rel_path == "public/apple-touch-icon.png"
    assert logo2.content_type == "image/png"

    # 3. Declarative config.ui.logo_path override wins; traversal path is rejected and falls back cleanly
    work3 = _init_repo(
        tmp_path / "work3",
        {
            "src/pkg/ui/assets/favicon.png": _VALID_PNG,
            "assets/brand/custom-mark.svg": _ADAPTIVE_SVG,
        },
    )
    override_logo = resolve_project_logo(
        {
            "project_id": "p3",
            "default_branch": "main",
            "config": {"verify": {"repo_path": str(work3)}, "ui": {"logo_path": "assets/brand/custom-mark.svg"}},
        }
    )
    assert override_logo is not None
    assert override_logo.rel_path == "assets/brand/custom-mark.svg"

    traversal_logo = resolve_project_logo(
        {
            "project_id": "p3",
            "default_branch": "main",
            "config": {"verify": {"repo_path": str(work3)}, "ui": {"logo_path": "../../etc/passwd.png"}},
        }
    )
    assert traversal_logo is not None
    assert traversal_logo.rel_path == "src/pkg/ui/assets/favicon.png"

    # 4. New commit in repo invalidates stat cache immediately (zero stale favicon)
    updated_svg = _ADAPTIVE_SVG.replace(b"#1d4ed8", b"#22c55e")
    (work3 / "public").mkdir(parents=True, exist_ok=True)
    (work3 / "public" / "favicon.svg").write_bytes(updated_svg)
    _git(work3, "add", "-A")
    _git(work3, "commit", "-m", "add root public favicon.svg")

    refreshed = resolve_project_logo({"project_id": "p3", "default_branch": "main", "config": {"verify": {"repo_path": str(work3)}}})
    assert refreshed is not None
    assert refreshed.rel_path == "public/favicon.svg"
    assert refreshed.data == updated_svg
    assert refreshed.sha256_short != traversal_logo.sha256_short


def test_ui_renders_project_logos_serves_safe_endpoint_and_enforces_auth(tmp_path: Path) -> None:
    """Board HTML shows detected logos before project names with fallback to swatch, and endpoint enforces auth & CSP."""
    clear_project_logo_cache()

    repo_svg = _to_bare_repo(
        _init_repo(tmp_path / "src_svg", {"apps/web/public/favicon.svg": _ADAPTIVE_SVG}),
        tmp_path / "svg_proj.git",
    )
    repo_png = _to_bare_repo(
        _init_repo(tmp_path / "src_png", {"src/tool/server/ui/assets/favicon.png": _VALID_PNG}),
        tmp_path / "png_proj.git",
    )
    repo_none = _to_bare_repo(
        _init_repo(tmp_path / "src_none", {"README.md": b"# plain project\n"}),
        tmp_path / "none_proj.git",
    )

    app = ControlPlaneApp(StateDB(tmp_path / "ui_logos.sqlite3"))
    _register_project(app, "frontend-app", repo_path=repo_svg)
    _register_project(app, "control-app", repo_path=repo_png)
    _register_project(app, "plain-cli", repo_path=repo_none)
    app.tasks.add_task("frontend-app", TaskSpec(task_id="CORE-1", title="UI work", labels=("domain:core",)))
    # Escalate a task in control-app so cross-project inbox also renders control-app's logo
    app.tasks.add_task("control-app", TaskSpec(task_id="CORE-2", title="Needs decision", labels=("domain:core",)))
    app.tasks.escalate_task("control-app", "CORE-2", reason="choose option")

    resp = app.dispatch("GET", "/ui/projects/frontend-app")
    assert resp.status == 200
    assert resp.headers.get("Content-Security-Policy") == UI_CSP
    for k, v in UI_SECURITY_HEADERS.items():
        assert resp.headers.get(k) == v

    html = resp.raw_bytes.decode("utf-8")
    assert 'style="' not in html
    assert "onclick=" not in html

    svg_logo = resolve_project_logo(app.projects.get("frontend-app").to_dict())
    png_logo = resolve_project_logo(app.projects.get("control-app").to_dict())
    assert svg_logo is not None and png_logo is not None

    svg_url = f"/ui/assets/projects/frontend-app/logo?v={svg_logo.sha256_short}"
    png_url = f"/ui/assets/projects/control-app/logo?v={png_logo.sha256_short}"

    # Sidebar items render logo <img> before project name for projects with logos, and swatch fallback for plain-cli
    assert f'<span class="sb-proj-avatar has-logo" aria-hidden="true"><img class="sb-proj-logo" src="{svg_url}"' in html
    assert f'<span class="sb-proj-avatar has-logo" aria-hidden="true"><img class="sb-proj-logo" src="{png_url}"' in html
    assert '<span class="sb-proj-avatar swatch-' in html  # plain-cli fallback swatch
    assert "/ui/assets/projects/plain-cli/logo" not in html

    # Active project breadcrumb and mobile brand/tabs also show the logo before the project name
    assert f'<img class="crumb-proj-logo" src="{svg_url}"' in html
    assert f'<img class="brand-proj-logo" src="{svg_url}"' in html
    assert f'<img class="proj-tab-logo" src="{png_url}"' in html

    # CSS styles present
    for css_sel in (".sb-proj-avatar.has-logo", ".sb-proj-logo", ".crumb-proj-logo", ".proj-tab-logo", ".brand-proj-logo"):
        assert css_sel in UI_CSS

    # Logo HTTP endpoint returns validated asset + sandbox CSP + nosniff + cache headers (GET & HEAD)
    logo_resp = app.dispatch("GET", "/ui/assets/projects/frontend-app/logo", query={"v": svg_logo.sha256_short})
    assert logo_resp.status == 200
    assert logo_resp.content_type == "image/svg+xml"
    assert logo_resp.raw_bytes == _ADAPTIVE_SVG
    assert logo_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert "sandbox" in (logo_resp.headers.get("Content-Security-Policy") or "")
    assert logo_resp.headers.get("Cache-Control") == "private, max-age=3600"

    head_resp = app.dispatch("HEAD", "/ui/assets/projects/control-app/logo")
    assert head_resp.status == 200
    assert head_resp.content_type == "image/png"
    assert head_resp.raw_bytes == _VALID_PNG

    # Missing logo returns clean 404 JSON (not HTML error page)
    miss_resp = app.dispatch("GET", "/ui/assets/projects/plain-cli/logo")
    assert miss_resp.status == 404
    assert miss_resp.content_type.startswith("application/json")

    # Auth boundary: restricted Bearer principal cannot read another project's logo; proxy allowlisted user can
    tok_svg = "tok-svg-secret-0123456789"
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "svg-reader",
                    "token_env": "TEST_SVG_TOKEN",
                    "projects": ["frontend-app"],
                    "scopes": ["tasks:read"],
                }
            ]
        },
        environ={"TEST_SVG_TOKEN": tok_svg},
    )
    proxy = TrustedProxyConfig.from_dict(
        {"enabled": True, "origin": "https://proxy.example.test", "allowed_users": ["alice@example.com"]}
    )
    secured_app = ControlPlaneApp(StateDB(tmp_path / "ui_logos_auth.sqlite3"), auth=auth)
    _register_project(secured_app, "frontend-app", repo_path=repo_svg)
    _register_project(secured_app, "control-app", repo_path=repo_png)

    assert secured_app.dispatch("GET", "/ui/assets/projects/frontend-app/logo").status == 401
    assert secured_app.dispatch(
        "GET", "/ui/assets/projects/frontend-app/logo", headers={"Authorization": f"Bearer {tok_svg}"}
    ).status == 200
    assert secured_app.dispatch(
        "GET", "/ui/assets/projects/control-app/logo", headers={"Authorization": f"Bearer {tok_svg}"}
    ).status == 403

    proxy_app = ControlPlaneApp(StateDB(tmp_path / "ui_logos_proxy.sqlite3"), auth=auth, proxy_access=proxy)
    _register_project(proxy_app, "frontend-app", repo_path=repo_svg)
    proxy_ok = proxy_app.dispatch(
        "GET",
        "/ui/assets/projects/frontend-app/logo",
        headers={"Host": "proxy.example.test", "X-Forwarded-User": "alice@example.com"},
        client_host="127.0.0.1",
    )
    assert proxy_ok.status == 200
    assert proxy_ok.raw_bytes == _ADAPTIVE_SVG
