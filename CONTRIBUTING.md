# Contributing

This repository contains standalone skills and plugins for Codex and Claude Code.
Standalone skills live directly under `skills/`. Plugins live under `plugins/`
and are listed in both host marketplaces. Read [the plugin architecture guide](plugins/README.md)
before changing plugin package structure or shared runtime artifacts.

## Prepare a checkout

Use Git, Node `24.18.0`, and pnpm `12.27.0`, which are the versions declared by the root package and used by the repository workflows. Install the locked release toolchain from the repository root:

```console
pnpm ci
```

Then enable the tracked hook:

```console
git config core.hooksPath .githooks
```

An ordinary push runs non-mutating release checks. If a plugin or the aggregate marketplace needs a release, the hook blocks the push and prints the release command.

## Make a change

Keep each capability's instructions and resources together in the skill or plugin
that owns them. Do not copy resources between the two distribution paths.

### Standalone skills

Add a standalone skill as `skills/<name>/SKILL.md`, with a frontmatter `name`
matching its folder. Keep its references, scripts, fixtures, and other bundled
resources inside that folder. Use one folder per skill, without category groups.

Standalone skills do not need plugin manifests, marketplace entries, or release
metadata. They are outside the automated plugin release process. Existing
changelogs in skill folders are historical records, not generated release targets.

### Plugins

A plugin directory contains both `.claude-plugin/plugin.json` and
`.codex-plugin/plugin.json`; their `version` fields must always match exactly.
Marketplace entries for the plugin must both point to `./plugins/<plugin-name>`.

Do not edit an existing plugin version or `CHANGELOG.md` manually. Semantic-release derives the next version from Conventional Commits that touch that plugin directory:

- `fix` produces a patch release.
- `feat` produces a minor release.
- a breaking change produces a major release.
- commits without a release-worthy change do not release the plugin.

A commit that touches more than one plugin can release each affected plugin independently. The commit scope does not select the plugin; changed paths do.

When adding a plugin, give its two host manifests the same initial version, add it to both marketplaces, and add the identity-only `package.json` and `.releaserc.cjs` used by the release tooling. The package file is semantic-release metadata, not an npm package or version authority.

The Skill Creator package has additional development environments and contributor instructions:

- [Skill Creator contribution guide](plugins/skill-creator/skills/skill-creator/CONTRIBUTING.md)
- [Evaluation viewer contribution guide](plugins/skill-creator/skills/skill-creator/eval-viewer/CONTRIBUTING.md)

## Validate the change

Run the checks relevant to the files you changed. The repository layout and
plugin checks are:

```console
node --test .githooks/pre-push.test.cjs scripts/release.test.cjs .github/scripts/release-config.test.cjs
node --test .github/scripts/check-plugins.test.mjs
node --test plugins/review-swarm/shared/review-swarm.test.mjs
node --test plugins/review-swarm-fast/shared/review-swarm-fast.test.mjs
node .github/scripts/check-plugins.mjs .
```

The invariant checker verifies direct standalone skill folders and their names,
the absence of plugin wrappers in those folders, marketplace sources, manifest
shape, semantic versions, exact Claude/Codex version equality, release package
identity, and required runtime artifacts.

CI additionally validates the Claude marketplace and every Claude plugin with `@anthropic-ai/claude-code@2.1.104`. It installs every Codex marketplace entry with `@openai/codex@0.145.0`, installs the locked release toolchain, and exercises the pre-push hook on Windows and Ubuntu.

Before opening a pull request, review the diff for generated files, unrelated edits, credentials, and manual version or changelog changes. Describe the behavior changed and the validation performed.

## Release prerequisites

Run `pnpm ci` whenever `pnpm-lock.yaml` changes or `node_modules` is absent. The root package contains only exact release-toolchain development dependencies and the release command; it defines no workspaces, package version, or publishing workflow.

If the local release executable is absent, release checks and publication exit
with instructions to run `pnpm ci`.

Releases run only from `main`. Start with a clean, current branch, passing validation, and direct permission to push commits and tags to `main`.

## Publish a release

Run the cross-platform release command from the repository root:

```console
pnpm run release
```

The release script invokes semantic-release sequentially for each configured plugin and then for the aggregate marketplace. It does not calculate versions or edit release files itself. The pre-push hook calls the same script's non-mutating check operation; it is not a release entry point.

For each plugin with release-worthy commits, semantic-release:

1. Considers only commits that touched that plugin directory.
2. Calculates the next version using Conventional Commit rules.
3. Updates both host manifests and prepends the plugin's `CHANGELOG.md`.
4. Commits the generated files as `chore(plugin-release): <plugin>-v<version> [skip ci]`.
5. Creates and pushes `<plugin>-v<version>`.

After all plugin releases finish, the root release recognizes the generated plugin-release commits, increments `.claude-plugin/marketplace.json` once for the batch, commits only that manifest, and creates `marketplace-v<version>`. The Codex marketplace has no aggregate version field. The process creates no GitHub Release and publishes no npm package.

Semantic-release pushes during this command carry an environment guard, so the pre-push hook does not recursively run another release check.

## Recover from a partial release

Plugin releases are sequential, not transactional. If a later release fails after an earlier plugin was pushed, correct the reported problem and run the same command again. Existing component tags prevent completed releases from being repeated, and the final root run completes any pending marketplace increment.

Published tags are immutable. Never move, delete, or reuse a published tag to correct a release. Revert or correct the faulty change and publish the next semantic version.

The independent-release architecture is recorded in [ADR 2](doc/arch/0002-use-semantic-release-for-independent-plugin-versioning.md). [ADR 3](doc/arch/0003-manage-the-release-toolchain-with-npm.md) records npm's toolchain-management boundary.
