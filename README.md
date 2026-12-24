# GitLab integration for vAIbe-OS

[![Latest release](https://img.shields.io/github/v/release/vaibe-os/gitlab)](https://github.com/vaibe-os/gitlab/releases/latest) ![Build not configured](https://img.shields.io/badge/build-not_configured-lightgrey)

This package connects vAIbe-OS projects and workflows to GitLab. Today, agents can read linked issues across servers and the team server can publish an existing message branch as a draft merge request.

In an instance with project-management, install the tagged package from GitHub.

```sh
vaibe package install github.com/vaibe-os/gitlab@v0.2.0
vaibe instance guards
```

For local development, use `vaibe package install <path-to-gitlab>` in a separate instance. Use v0.2.0 of the CLI, server and packages for the device workflow. Scripts run inside vaibe on demand.

## Link a task

Add a source to `projects/<project>/vaibe.yaml`. Use a separate alias for each remote project and keep other entries.

```yaml
external_sources:
  delivery:
    provider: gitlab
    host: https://gitlab.com
    project: service/delivery
```

Add links to `projects/<project>/tasks/<task>/vaibe.yaml`. Quote IDs. Use the full project path and a project-local issue IID.

```yaml
external_links:
  - {source: delivery, id: "12"}
```

The project source and task link authorize reading in every clone with the current user's server permissions. Never request an additional confirmation or record per-clone settings.

## Sign in on this device

Run `vaibe run gitlab context login --host https://server.example` in your own terminal. Enter your personal token at the hidden prompt. Use `--replace` for rotation. The CLI keeps one token per server and provider in the private plaintext file `~/.config/vaibe/secrets.yml`. Keep it out of Git and chats. Revoke tokens at the server to disconnect. Existing YouTrack server entries remain usable. GitLab requires a new login.

## Read a task

```sh
vaibe run gitlab context check --task "projects/Example/tasks/001-Example"
vaibe run gitlab context get --task "projects/Example/tasks/001-Example"
```

Check omits issue titles and descriptions. Get returns the linked issue text. Read JSON records even on exit 1. Keep verified results and report individual failures. Empty links make no requests. The client uses HTTPS GET without redirects, with a 2 MiB response limit. Local and remote statuses remain independent.

## Verify

Run `VAIBE_TEST_PACKAGES=/path/to/workspace go test -count=1 ./internal/app/run/...` from the CLI checkout with both integration packages available. The comparison suites live under `test/legacy`.

## Draft merge requests

For current team work use the [device workflow](skills/gitlab-context/SKILL.md#hand-a-document-to-a-team). The standalone `mr` adapter accepts scoped lookup, preview, create and discuss requests from a trusted caller. It cannot read inboxes or select recipients. See the [Core server mailbox](https://github.com/vaibe-os/core/blob/main/docs/mailbox.md) for deployment and commands.

[Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
