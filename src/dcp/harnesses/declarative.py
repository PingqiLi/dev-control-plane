"""Build composed harnesses from machine-local execution settings and project metadata."""
from ..core.harness_policy import load_local_harness_config, validate_harnesses


def declarations_with_agents(config):
    local, reviewers, agents = load_local_harness_config()
    project = (config or {}).get("harnesses", {})
    validate_harnesses(project)
    merged = {}
    for name in dict.fromkeys((*local, *project)):
        settings = dict(local.get(name, {}))
        if settings.pop("acp_wake_enabled", False):
            settings["wake_driver"] = "acp"
        # Flatten local HTTP options before overlaying model/schema metadata.
        if "http_llm" in settings:
            settings.update(settings.pop("http_llm"))
            settings.setdefault("wire_format", "openai")
        merged[name] = {**settings, **project.get(name, {})}
    validate_harnesses(merged, machine_local=True)
    return merged, reviewers, agents


def declarations(config):
    merged, reviewers, _ = declarations_with_agents(config)
    return merged, reviewers
