"""Public assets are fingerprinted after composing their served bytes."""

from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files


@dataclass(frozen=True)
class PublicAsset:
    data: bytes
    content_type: str
    version: str


ASSETS: dict[str, PublicAsset] = {}
_root = files(__package__ + ".assets")
CLOCK_JS = (_root / "time.js").read_bytes()


def asset_url(name: str) -> str:
    return f"/ui/assets/{name}?v={ASSETS[name].version}"


def _asset(content_type: str, data: bytes) -> PublicAsset:
    return PublicAsset(data, content_type, sha256(data).hexdigest()[:16])


for name, content_type in {
    "favicon.png": "image/png",
    "apple-touch-icon.png": "image/png",
    "dag.css": "text/css; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "theme.js": "application/javascript; charset=utf-8",
    "settings.js": "application/javascript; charset=utf-8",
    "settings.css": "text/css; charset=utf-8",
    "dag.js": "application/javascript; charset=utf-8",
}.items():
    ASSETS[name] = _asset(content_type, (_root / name).read_bytes())

# Keep the lazy DAG and its worker on the same fingerprinted, same-origin URL.
for extension in ("js", "css"):
    name = f"dag.{extension}"
    asset = ASSETS[name]
    view = (_root / f"dag_view.{extension}").read_bytes()
    data = view + b"\n" + asset.data if extension == "js" else asset.data + b"\n" + view
    ASSETS[name] = _asset(asset.content_type, data)

_modules_dir = _root / "modules"
_module_css = b"".join(
    b"\n" + p.read_bytes()
    for p in sorted(_modules_dir.iterdir(), key=lambda x: x.name)
    if p.is_file() and p.name.endswith(".css")
) if _modules_dir.is_dir() else b""
_module_js = b"".join(
    b"\n" + p.read_bytes()
    for p in sorted(_modules_dir.iterdir(), key=lambda x: x.name)
    if p.is_file() and p.name.endswith(".js")
) if _modules_dir.is_dir() else b""
if _module_css:
    ASSETS["settings.css"] = _asset("text/css; charset=utf-8", ASSETS["settings.css"].data + _module_css)

APP_JS = b"\n".join((
    ASSETS["settings.js"].data, (_root / "session_links.js").read_bytes(),
    (_root / "app.js").read_bytes(), _module_js,
))
for dependency in ("dag.js", "dag.css"):
    APP_JS = APP_JS.replace(f"/ui/assets/{dependency}".encode(), asset_url(dependency).encode())
ASSETS["app.js"] = _asset("application/javascript; charset=utf-8", CLOCK_JS + APP_JS)
