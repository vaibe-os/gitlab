# Contributing to gitlab

Start a branch from `main`. Install [vaibe](https://github.com/vaibe-os/cli#install-the-cli) and Git.
From this checkout, create an isolated instance with your local package.

```sh
package="$PWD"
work="$(mktemp -d)"
vaibe instance new --package project-management --package "$package" --harness codex "$work/example"
cd "$work/example"
git init
vaibe package install
vaibe schema validate
vaibe instance guards
```

Use test projects and mocked requests. Check an empty link list, a missing issue and a failed lookup. Verify that previews make no writes.

In your pull request, describe the change and include the steps you tested.
Update the affected documentation and the Unreleased section of the changelog.
Remove credentials and private project data from examples and logs.
