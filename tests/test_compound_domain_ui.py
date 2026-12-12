from dcp.server.ui.compound import _domain_choices, render_compound_inner_html
from dcp.server.ui.details import _compound_mount_block


def test_primary_counts_peer_search_and_escaping():
    card = {"project_id": "demo", "card_id": "one", "status": "active", "domain": "jobs",
            "domain_basis": "declared", "topics": ["重试", "<img>"], "owner": "ops",
            "related_domains": ["api"], "rel_path": "docs/solutions/old/x.md"}
    cards = [card, dict(card, card_id="two", domain=None, domain_basis="ambiguous")]
    choices = dict(_domain_choices([*cards, card, dict(card, project_id="peer")]))
    assert choices["jobs"] == "jobs · 主责 2"
    assert choices["api"] == "api · 主责 0 · 关联 3"
    assert "未归类" in choices
    page = render_compound_inner_html({"projects": [{"project_id": "demo", "cards": cards}],
                                       "global_cards": cards}, active_pid="demo", ts_now=1700000000)
    assert page.count('data-filter="domains"') == 2
    assert page.count('data-domains="jobs api"') == 2
    assert page.count(">jobs</span>") == 2 and ">old</span>" not in page
    assert "&lt;img&gt;" in page and "<img>" not in page
    assert "重试" in page and "关联 api" in page


def test_mount_explains_exact_evidence():
    block = _compound_mount_block([{"title": "Validate", "matched_paths": ["jobs/a.py"], "domain": "jobs",
                                    "match_basis": "anchor", "check": "verify", "path": "foo.md"}])
    assert "jobs · 代码锚点" in block and "jobs/a.py" in block
