# Resolve development ownership from paths

Commit an optional `.dcp-domains.toml` at the project root. Each identifier starts with a lowercase letter and can contain lowercase letters, digits, underscores and hyphens. A project can declare up to 128 domains in 256 KiB.

    version = 1
    [domains.service]
    paths = ["src/api/", "tests/api/"]
    [domains.web]
    paths = ["src/web/", "src/api/web_adapter.py"]

Use literal repository paths. The longest matching path wins at segment boundaries. For the example above, the web adapter belongs to web. Its siblings belong to service. An unmatched path remains unassigned. An empty array permits explicit assignment. Duplicate rules, traversal, links and unknown domain names fail validation.

Run `dcp compound cards --strict --paths src/api/web_adapter.py` against the registered repository. Add `--repo-dir .` to test a local change. The author view with injection enabled and the preview include `path_domains` with the declaration digest, all matched domains and the first 16 path explanations. A mapping change takes effect even when the cards stay unchanged. The declaration has no effect on leases, access or deployment.

Cards can declare a primary domain and up to 32 related domains and topics per field.

    domain: web
    related_domains: [service]
    topics: [pagination, recovery]

Without an explicit primary domain, the resolver uses a unique domain from code anchors, then falls back to applicable paths if the anchors yield none. Ambiguous evidence stays unassigned. Other matched domains remain searchable. The owner field continues to identify the maintainer. Repositories without a declaration retain path matching.
