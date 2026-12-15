"""Local CLI discovery, configuration suggestions and direct runs."""
import json

from ..executors.reviewer_profiles import ReviewerProfile, normalize_model_family, select_reviewers_for_author_family
from ..harnesses import HarnessRegistry
from ..harnesses.health import version_of
from ..harnesses.presets import PRESETS
from ..harnesses.protocol import Harness
from . import harness_run


def register(sub):
    harness = sub.add_parser("harness", help="low-level local CLI runner & discovery (prefer 'agent' for subagents)")
    actions = harness.add_subparsers(dest="action", required=True)
    harness_run.register(actions)
    detect = actions.add_parser("detect", help="find CLI agents and check local login status")
    output = detect.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit a machine-readable inventory")
    output.add_argument("--print-toml", action="store_true", help="suggest additions to harnesses.toml")


def _detect(registry):
    agents = []
    profiles = {}
    for name, preset in PRESETS.items():
        host = registry.resolve(name)
        if host.name != name or not isinstance(host, Harness):
            continue
        report = host.diagnose()
        if report["kind"] != "cli" or not report["binary"]:
            continue
        report["version"] = version_of(report["binary"])
        profile_id = f"{name}_review"
        model = host.headless_run.model or preset.model
        family = host.family
        if family == "other":
            family = normalize_model_family(model) or family
        profile = ReviewerProfile(profile_id, name, model, "high", family=family)
        report["review_family"] = profile.resolved_family()
        agents.append(report)
        profiles[profile_id] = profile
    # Prefer an authenticated CLI when multiple tools support the same family.
    healthy = {agent["name"] for agent in agents if agent["auth"]["status"] == "healthy"}
    profiles = dict(sorted(profiles.items(), key=lambda item: item[1].cli not in healthy))
    recommendations = {}
    families = sorted({p.resolved_family() for p in profiles.values()})
    if len(families) > 1:
        for family in families:
            chosen = select_reviewers_for_author_family(family, profiles)
            recommendations[family] = [p.profile_id for p in chosen]
    return agents, profiles, recommendations


def _print_toml(registry, agents, profiles, recommendations):
    print("# Suggested additions to ~/.config/dcp/harnesses.toml")
    for agent in agents:
        name = agent["name"]
        if name in registry.configured_names:
            print(f"# Keeping existing harnesses.{name}")
            continue
        print(f"\n[harnesses.{name}]")
        settings = PRESETS[name].declaration()
        if "aliases" in settings:
            settings["aliases"] = list(registry.resolve(name).aliases)
        settings["binary"] = agent["binary"]
        for key, value in settings.items():
            print(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    if recommendations:
        print("\n# Complementary reviewers by author family")
        for family, reviewers in recommendations.items():
            print(f"# {json.dumps(family)} -> {', '.join(reviewers)}")
        for name, profile in profiles.items():
            if name in registry.local_reviewers:
                continue
            print(f"\n[reviewers.{name}]")
            for key in ("cli", "model", "family"):
                print(f"{key} = {json.dumps(getattr(profile, key), ensure_ascii=False)}")


def run(args, emit):
    registry = HarnessRegistry()
    if args.action == "run":
        return harness_run.run(args, registry, emit)
    agents, profiles, recommendations = _detect(registry)
    if args.json:
        return emit({"harnesses": agents, "recommendations": recommendations})
    if args.print_toml:
        _print_toml(registry, agents, profiles, recommendations)
        return 0
    if not agents:
        print("No supported CLI agents found on PATH or in common user locations.")
    for agent in agents:
        auth = agent["auth"]
        print(f"{agent['name']} ({agent['family']})  {agent['binary']}  "
              f"version={agent['version'] or 'unknown'}  auth={auth['status']}")
        if auth["fix_hint"]:
            print(f"  {auth['detail']} {auth['fix_hint']}")
    for family, reviewers in recommendations.items():
        print(f"Complementary reviewers for {family}: {', '.join(reviewers)}")
    return 0
