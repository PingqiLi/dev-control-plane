# Security policy

The supported release line is **1.x**. Use GitHub’s private “Report a vulnerability” option on the repository Security page when available. If private reporting is unavailable, contact a maintainer privately through the contact channel on their GitHub profile and request a confidential reporting channel. Include the affected version, deployment topology, observed impact and a minimal reproduction with secrets removed. Keep details private while maintainers investigate, coordinate a fix and arrange disclosure. [Repository security page](https://github.com/PingqiLi/dev-control-plane/security)

## Deployment boundaries

An unauthenticated server binds only to loopback. Bearer principals restrict API access by project and scope. Trusted-proxy mode also requires loopback. The proxy authenticates the caller and sets the identity header itself. Core checks the peer, host and allowed identity, and checks the Origin on mutations. [Self-hosting](docs/operations/self-hosting.md)

Reference secret values through environment names such as `token_env` and `api_key_env`. Keep values in the host secret store. GitHub webhooks use HMAC-SHA256 over the request body. The HTTP LLM reviewer rejects redirects to protect credentials. Exact-head compare-and-swap fences stale candidates, and uncertain external writes require evidence before settlement. [Delivery and settlement](docs/concepts/delivery-and-settlement.md)
