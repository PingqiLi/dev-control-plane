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
_root = files("dcp.server.ui.assets")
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
    "settings.js": "application/javascript; charset=utf-8",
    "settings.css": "text/css; charset=utf-8",
    "dag.js": "application/javascript; charset=utf-8",
}.items():
    ASSETS[name] = _asset(content_type, (_root / name).read_bytes())

APP_JS = ASSETS["settings.js"].data + b"\n" + (_root / "app.js").read_bytes()
for dependency in ("dag.js", "dag.css"):
    APP_JS = APP_JS.replace(f"/ui/assets/{dependency}".encode(), asset_url(dependency).encode())
ASSETS["app.js"] = _asset("application/javascript; charset=utf-8", CLOCK_JS + APP_JS)
