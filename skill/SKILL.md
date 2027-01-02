---
name: arbiter
description: >-
  Use when an agent needs to work with Arbiter: discover what an Arbiter server
  exposes, choose a capability, inspect operation schemas, run approved
  operations, or reason about Arbiter without direct access to service
  credentials.
---

# Arbiter

## Check the target

Use `arbiter` on PATH (`arbiter.exe` on Windows). If it is missing, look for
`bin/arbiter` relative to this installed `SKILL.md`. The skill installer uses
that name on every platform. Substitute its absolute path for `arbiter` in
each command.

Let the CLI load `arbiter.url` from `~/.arbiter/arbiter-client.yaml` first.
A nonempty `ARBITER_URL` takes precedence over the file. Before connecting,
run this local check to see the effective URL and its source.

```bash
arbiter config url
```

If the target is unclear, confirm it with the user. Never guess a host or
port. If the user explicitly requests a different target, replace `<url>`
in `arbiter.url=<url>` with that URL and insert it after `arbiter` in each
command. This overrides both settings.

If a command says that this client is not enrolled, tell the user. Never enroll
without a request from the user.

## Inspect the server

```bash
arbiter info server
```

Check `server_url`, `name`, `version` and `deployment_scope` against the
intended server. If the scope is `staged` when you expect `installed`, or
the identity is unexpected, stop and confirm before continuing.

```bash
arbiter plugins
```

Discovery prints JSON by default. For human reading, optionally use
`--yaml` or pipe JSON to `jq`.

## Narrow the search

The remaining commands are templates. Replace each angle-bracketed value
with a discovered name or the required input. Inspect only what you need.

1. Read the plugin summary with `arbiter plugins <plugin>`.
2. List accounts with `arbiter plugins <plugin> accounts` and inspect one
   with `arbiter plugins <plugin> account <account>`.
3. Check its named policy with `arbiter plugins <plugin> policy <policy>`.
4. Find an operation with `arbiter op list <plugin>`. Check its purpose,
   effects and input schema with `arbiter op desc <plugin>:<operation>`.

## Run an authorized operation

Only after confirming the target, inputs and authorization for the intended
effects, use `arbiter op run <plugin>:<operation> --args '<json-object>'`.
Arbiter manages upstream credentials. Never request or expose them.
