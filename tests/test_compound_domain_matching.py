from dataclasses import replace

from dcp.core.domain_map import DomainMap
from dcp.pipeline.compound import CompoundCard, evaluate_compound_triggers, match_compound_cards_for_task
from dcp.pipeline.compound.governance import _existing_solution

MAP = DomainMap.parse(b'''version=1
[domains.a]
paths=["src/api/refresh.py", "modules/jobs"]
[domains.b]
paths=["src/api/recover.py", "modules/jobs/peer.py"]
''')
CARD = CompoundCard("card", "docs/solutions/demo.md", "active", "Stale retry", "Verify owner",
                    ("src/api/",), "2026-01-01", domain="b", code_anchors=("src/proxy.py:recover",))
NOW = 1767312000


def match(paths, cards=(CARD,), **kw):
    return match_compound_cards_for_task(cards, paths, domain_map=MAP, now=NOW, **kw)


def test_shared_api_scope_and_exact_peer_evidence():
    wrong, right = "src/api/refresh.py", "src/api/recover.py"
    assert not match([wrong])["lessons"]
    assert match([wrong, right])["mounts"][0]["matched_paths"] == [right]
    assert match(["src/proxy.py"])["mounts"][0]["match_basis"] == "anchor"
    explicit = replace(CARD, applies_to_paths=(wrong,))
    assert match([wrong], [explicit])["mounts"][0]["match_basis"] == "exact_path"
    assert match([wrong], [replace(CARD, related_domains=("a",))])["lessons"]
    assert match_compound_cards_for_task([CARD], [wrong], now=NOW)["lessons"]


def test_related_files_are_bounded_hints_and_never_bypass_eligibility():
    card = replace(CARD, domain="a", applies_to_paths=("modules/jobs/worker/submit.py",))
    paths = ["modules/jobs/worker/submit_queue.py"]
    result = match(paths, [card, card])
    assert not result["lessons"] and len(result["more_cards"]) == 1
    assert result["more_cards"][0]["match_basis"] == "same_module"
    for name in ("login.py", "submitter.py", "submission.py", "cancel_queue.py", "other/submit.py"):
        unrelated = match(["modules/jobs/worker/" + name], [card])
        assert not unrelated["lessons"] and not unrelated["more_cards"]
    assert not match(["modules/jobs/other.py"], [card])["more_cards"]
    assert not match(paths, [card], excluded_card_ids={"card"})["more_cards"]
    assert not match(paths, [replace(card, status="draft")])["more_cards"]
    assert not match(paths, [replace(card, expires_at="2026-01-01")])["more_cards"]
    assert not match(paths, [card], config={"compound": {"max_overflow_pointers": 0}})["more_cards"]
    assert match(paths, [card], task_id="1", config={"compound": {"holdout_pct": 50}})["holdout"]


def test_counts_do_not_start_hygiene_or_force_a_merge():
    state = {"card_health": {"active": 200}, "card_drift": {"max_cards_per_dir": 22}}
    assert not evaluate_compound_triggers(state, {}, now=NOW)["slow"]["hygiene_due"]
    proposal = {"mechanism": "STALE   retry", "check": "verify owner"}
    assert _existing_solution([CARD], proposal) == CARD
    assert not _existing_solution([CARD], dict(proposal, check="verify result"))
    assert not _existing_solution([CARD, replace(CARD, card_id="other")], proposal)
