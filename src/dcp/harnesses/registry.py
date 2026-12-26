"""The harness catalog for a local installation and an optional project."""
from copy import copy
from importlib.metadata import entry_points

from ..core.errors import ValidationError
from ..core.harness_policy import BUILTINS, NAME, validate_harnesses
from .builtins import compose, infer_hook_host
from .declarative import declarations_with_agents
from .headless import HeadlessRunner, ReviewerHarness
from .permissions import DEFAULT_MAX_PERMISSION, resolve_permission
from .presets import PRESETS, preset_settings
from .protocol import AgentHarness, Harness


class HarnessRegistry:
    def __init__(self, config=None, *, load_builtins=True):
        self._names: dict[str, AgentHarness] = {}
        self._aliases: dict[str, str] = {}
        self._presets = {}
        self._resolved_presets = {}
        self.local_reviewers = {}
        self.local_agents = {}
        self.configured_names = set()
        self.explicit_ceilings: dict[str, str] = {}
        self.harness_models: dict[str, tuple[str, ...]] = {}
        self.harness_priorities: dict[str, int] = {}
        self.harness_timeouts: dict[str, float] = {}
        self.harness_idle_timeouts: dict[str, float] = {}
        self.harness_transports: dict[str, str] = {}
        if load_builtins:
            specs, self.local_reviewers, self.local_agents = declarations_with_agents(config)
            self.configured_names = set(specs)
            for name, spec in specs.items():
                if "max_permission" in spec:
                    self.explicit_ceilings[name] = spec["max_permission"]
                if "models" in spec:
                    self.harness_models[name] = tuple(spec["models"])
                if "priority" in spec:
                    self.harness_priorities[name] = spec["priority"]
                if "timeout_sec" in spec:
                    self.harness_timeouts[name] = float(spec["timeout_sec"])
                if "idle_timeout_sec" in spec:
                    self.harness_idle_timeouts[name] = float(spec["idle_timeout_sec"])
                if "transport" in spec:
                    self.harness_transports[name] = str(spec["transport"])
            for name in BUILTINS:
                self.register(compose(name, specs.pop(name, {})))
            for entry in entry_points(group="dcp.harnesses"):
                factory = entry.load()
                installed = factory() if callable(factory) else factory
                self.register(installed, replace=False)
                if installed.name in specs:
                    metadata = specs.pop(installed.name)
                    # declarations() validates the ceiling as machine-only. Keep executable
                    # overrides out of installed plugins while allowing that local restriction.
                    public = {k: v for k, v in metadata.items() if k != "max_permission"}
                    validate_harnesses({installed.name: public})
                    self.register(_configure_installed(self.resolve(installed.name), metadata))
            reserved = set(specs) | self._names.keys() | self._aliases.keys()
            for spec in specs.values():
                reserved.update(spec.get("aliases", ()))
            for name, spec in specs.items():
                if name in PRESETS:
                    spec = preset_settings(PRESETS[name], spec, reserved)
                self.register(compose(name, spec), replace=False)
            # Resolve dormant presets without advertising them as installed or
            # including them in automatic session and hook discovery.
            for name, preset in PRESETS.items():
                if name not in reserved:
                    for key in (name, *preset.aliases):
                        if key not in reserved:
                            self._presets[key] = preset

    def register(self, harness, *, replace=True):
        # Command frontends also register isolated read-only invocations.
        if isinstance(harness, ReviewerHarness) and not hasattr(harness, "headless_run"):
            base = compose(harness.name, {})
            harness = Harness(base.name, base.identity, base.hooks, base.wake, HeadlessRunner(harness))
        if not isinstance(harness, AgentHarness):
            raise ValueError("a registered agent harness must implement all four capability slots")
        name = harness.name
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f"invalid registered harness name: {name!r}")
        aliases = set(getattr(harness, "aliases", ()))
        if name in self._aliases or (name in self._names and not replace):
            raise ValueError(f"harness already registered: {name}")
        if name in aliases or any(not NAME.fullmatch(a) for a in aliases):
            raise ValueError(f"invalid alias for {name}")
        if any(a in self._names or self._aliases.get(a, name) != name for a in aliases):
            raise ValueError(f"harness alias collision: {name}")
        self._aliases = {a: n for a, n in self._aliases.items() if n != name}
        self._aliases.update(dict.fromkeys(aliases, name))
        self._names[name] = harness
        # Late plugin registrations also take precedence over dormant aliases.
        if name in self._presets:
            self._presets = {key: preset for key, preset in self._presets.items()
                             if preset.name != name and key != name}

    def resolve(self, name: str) -> AgentHarness:
        key = str(name).strip().casefold()
        key = self._aliases.get(key, key)
        if key in self._names:
            return self._names[key]
        if preset := self._presets.get(key):
            if preset.name in self._resolved_presets:
                return self._resolved_presets[preset.name]
            spec = preset_settings(preset, {}, self._names.keys() | self._aliases.keys())
            host = compose(preset.name, spec)
            self._resolved_presets[preset.name] = host
            return host
        raise ValueError(f"unsupported reviewer cli or harness: {name}")

    def for_identity(self, name):
        # Existing claim records also allow arbitrary manually named owners.
        return self.resolve(name) if self.has(name) else compose(name, {"session_env": "DCP_THREAD_ID"})

    def list_harnesses(self):
        return sorted(self._names)

    def hook_harnesses(self):
        return [host for host in self._names.values() if getattr(host.hooks, "managed", True)]

    def has(self, name):
        key = str(name).strip().casefold()
        return key in self._aliases or key in self._names or key in self._presets

    def family_for(self, name):
        return getattr(self.resolve(name), "family", "") if self.has(name) else ""

    def get_reviewer_harness(self, name):
        return self.resolve(name).headless_run

    def get(self, name):
        """Return the invocation builder for frontends that decorate the command environment."""
        cap = self.get_reviewer_harness(name)
        if not getattr(cap, "reviewer", None):
            raise ValueError(f"unsupported reviewer cli: {name}")
        return cap.reviewer

    def list_names(self):
        return sorted(n for n, h in self._names.items() if getattr(h.headless_run, "reviewer", True) is not None)

    def detect_identity(self, env, *, harness=None, session=None, label=None, claim=False, hook=None):
        if hook is not None:
            name = harness or infer_hook_host(hook)
            host = self.resolve(name)
            return host.name, host.identity.resolve_session_from_hook(hook), label or hook.get("session_label")

        name = harness or env.get("DCP_HARNESS")
        label = label or env.get("DCP_SESSION_LABEL")
        if name:
            host = self.for_identity(name)
            ident = host.identity
            detected = ident.resolve_session_from_env(env)
            if session and detected and session != detected:
                raise ValidationError(f"--{'owner' if claim else 'session'} conflicts with the current {host.name} session")
            if claim and ident.require_session and not detected and self.has(name):
                raise ValidationError(f"Cannot identify the current {host.name} session: {ident.session_env} is missing or invalid")
            if claim and not (detected or session):
                raise ValidationError(f"--owner is required for {name}")
            return host.name, session or detected, label
        matches = []
        for host in self._names.values():
            detected = host.identity.resolve_session_from_env(env)
            if detected and (not session or detected == session):
                matches.append((host.name, detected))
        if len(matches) > 1:
            raise ValidationError("Multiple harness identities present. Specify --harness.")
        name, session = matches[0] if matches else (None, session)
        return name, session, label


def _configure_installed(host, metadata):
    """Keep plugin implementations and overlay only operator/project metadata."""
    settings = compose(host.name, metadata)
    runner = host.headless_run
    defaults = {k: metadata[k] for k in ("model", "json_schema", "timeout_sec") if k in metadata}
    ceiling = metadata.get("max_permission")
    if isinstance(runner, HeadlessRunner) and (defaults or ceiling):
        runner = copy(runner)
        if ceiling:
            runner.max_permission = ceiling
        for key, value in defaults.items():
            setattr(runner, "schema" if key == "json_schema" else key, value)
    elif defaults or ceiling:
        runner = _RunDefaults(runner, defaults, ceiling)
    return Harness(host.name, settings.identity if "session_env" in metadata else host.identity,
                   settings.hooks if "hook_format" in metadata else host.hooks, host.wake, runner,
                   metadata.get("family", getattr(host, "family", "")),
                   tuple(metadata.get("aliases", getattr(host, "aliases", ()))))


class _RunDefaults:
    def __init__(self, runner, defaults, ceiling):
        self.runner = runner
        self.defaults = defaults
        self.max_permission = ceiling or getattr(runner, "max_permission", DEFAULT_MAX_PERMISSION)
        self.enforce_ceiling = ceiling is not None

    def run(self, **options):
        if self.enforce_ceiling:
            requested = options.get("permission")
            grant = resolve_permission(options.get("mode", "readonly") if requested is None else requested,
                                       ceiling=self.max_permission, clamp=options.get("clamp_permission", False))
            options["permission"] = grant.effective_permission
            if "mode" in options:
                options["mode"] = grant.effective_permission
        merged = dict(self.defaults)
        for key, value in options.items():
            if value is None and key in merged and merged[key] is not None:
                continue
            if key == "model" and value == "" and merged.get("model"):
                continue
            merged[key] = value
        return self.runner.run(**merged)

    def __getattr__(self, name):
        return getattr(self.runner, name)


def default_harness_registry(config=None):
    return HarnessRegistry(config)


get_reviewer_harness_registry = default_harness_registry


def resolve_sender_identity(harness, env, registry=None):
    return (registry or default_harness_registry()).detect_identity(env, harness=harness)[:2]


def resolve_target_harness(target_thread, explicit_harness, registry=None):
    registry = registry or default_harness_registry()
    if explicit_harness:
        return registry.for_identity(explicit_harness).name
    matches = [n for n in registry.list_harnesses() if registry.resolve(n).wake.owns_local_session(target_thread)]
    if len(matches) > 1:
        raise ValidationError("Target thread belongs to multiple harnesses. Specify --to-harness.")
    return matches[0] if matches else None


def hook_host(name, payload):
    return default_harness_registry().resolve(name or infer_hook_host(payload))
