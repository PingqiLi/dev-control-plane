"""Board health findings and explicit operator controls."""
import json

from .common import _esc


def render_bottlenecks(findings):
    rows = []
    for finding in findings:
        action = finding["remediation"]
        label = _esc(action["label"])
        if action.get("href"):
            control = f'<a class="btn btn-ghost" href="{_esc(action["href"])}">{label}</a>'
        else:
            attr = "data-endpoint" if "endpoint" in action else "data-command"
            value = action.get("endpoint") or action["cli_hint"]
            payload = _esc(json.dumps(action.get("payload", {})))
            disabled = " disabled" if action.get("disabled") else ""
            control = (f'<button type="button" class="btn btn-ghost js-health-action"{disabled} '
                       f'data-payload="{payload}" {attr}="{_esc(value)}">{label}</button>')
        severity = "高" if finding["severity"] == "high" else "中"
        downstream = finding["downstream_blocked_count"]
        rows.append(f'<li><strong>{severity} · {_esc(finding["title"])}</strong> '
                    f'<span>{_esc(finding["summary"])} · 受阻下游 {downstream}</span>{control}</li>')
    if not rows:
        return ""
    return '<section class="board-health"><h2>实时瓶颈透视</h2><ul>' + "".join(rows) + "</ul></section>"
