# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately through GitHub's
**Security > Report a vulnerability** form on this repository (private vulnerability
reporting). Do not open a public issue for a security problem.

Include what you found, how to reproduce it, and what an attacker could do with it. You
should get an acknowledgement within a week.

## Scope

This is a portfolio project that runs on synthetic data. Reports are still welcome for
anything that would matter if the patterns were deployed. In particular:

- a way to call an MCP tool without a valid token, as another tenant, with arguments
  outside the declared models, while the kill switch is engaged, or without an audit
  record;
- a way to read another tenant's rows despite row-level security;
- a way for a call to reach a provider while the spend flag is set, or for spend to go
  unrecorded;
- an order shape that `check_max_loss` allows although its loss is unbounded or above the
  limit;
- a read of a point-in-time table that sees data not yet known at `asof`.

## Secrets

The repository contains no secrets and needs none to run. Signing keys are generated at
runtime (`demo/keys.py` writes private keys with mode 0600 outside version control);
test keys are generated per test. `.env*` (except `.env.example`), `*.pem`, `*.key`,
`secrets/` and `.keys/` are git-ignored, and CI runs gitleaks over both the working tree
and the full history.

The passwords in `docker-compose.yml` and `.env.example` are local-only defaults for
throwaway containers bound to 127.0.0.1. The CI workflow uses the same defaults for its
service containers, which live only for the length of a job on a disposable runner.
Change them for anything else.
