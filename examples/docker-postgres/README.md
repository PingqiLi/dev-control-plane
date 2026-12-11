# Docker verification with PostgreSQL

Use the contents of this directory as the root of a committed repository. Configure the verifier host with Docker and the four images named in [project.toml](project.toml). The database lane starts a disposable PostgreSQL sidecar, connects using the URL injected by DCP and checks the result of a SQL expression. Three independent lanes compile or run a small test with Node, Go and Rust. Each lane selects its own toolchain image.

Run `dcp project lint project.toml`. Set `verify.repo_path` to the host's canonical bare repository, register the manifest, and stage the candidate SHA there. Submit `dcp verify --project polyglot-checks --aggregate example --commit <SHA> --full` and inspect the returned operation. [Verification and settlement](../../docs/concepts/delivery-and-settlement.md)
