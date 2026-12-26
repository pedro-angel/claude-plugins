# claude-plugins

The plugin catalog for [pedro-angel](https://github.com/pedro-angel)'s Claude Code plugins.

Each entry takes one of three forms, chosen per plugin:

- **Follows `main`** of the plugin's own repository, with no version: the commit is the version, so
  every merge there is an update and this catalog is not touched. The default for new plugins.
- **Pinned** to a tag and an exact commit of the plugin's own repository: an update is a reviewed
  edit here. Available, not used by any entry today.
- **In this repository**, under `plugins/<name>/` with a relative-path source: for small plugins
  that do not need a repository of their own.

## Use it

```bash
claude plugin marketplace add pedro-angel/claude-plugins
claude plugin install engineering-discipline@pedro-angel
```

Or declare it in a repository's `.claude/settings.json`, so anyone who trusts that project gets
it without a separate prompt:

```json
{
  "extraKnownMarketplaces": {
    "pedro-angel": { "source": { "source": "github", "repo": "pedro-angel/claude-plugins" } }
  },
  "enabledPlugins": { "engineering-discipline@pedro-angel": true }
}
```

## What it lists

| Plugin | Source | Form |
| :--- | :--- | :--- |
| `engineering-discipline` | [pedro-angel/engineering-discipline](https://github.com/pedro-angel/engineering-discipline) | follows `main` |
| `bambu-retarget` | [pedro-angel/bambu-retarget](https://github.com/pedro-angel/bambu-retarget) | follows `main` |
| `course-authoring` | [plugins/course-authoring](plugins/course-authoring) | in this repository |
| `usage-audit` | [plugins/usage-audit](plugins/usage-audit) | in this repository |

## Updates

Claude Code installs a new copy only when a plugin's computed version changes. For an entry that
follows `main` that is every new commit; a plugin that declares a `version` in its manifest or
here is fixed until that value changes, so such entries declare none.

claude.ai (claude.ai/customize/plugins) works differently: it syncs this marketplace when a pull
request merges here or on "Re-sync", and skips the sync when this repository has no new commit
since the last one. A merge in a plugin's own repository alone does not reach claude.ai, so a
release meant for it gets a line in [CHANGELOG.md](CHANGELOG.md), and merging that line triggers
the sync ([support article](https://support.claude.com/en/articles/13837433-manage-plugins-for-your-organization)).

Auto-update is off by default for this marketplace. Turn it on per machine in `/plugin` >
Marketplaces, or run `claude plugin marketplace update pedro-angel` and
`claude plugin update <plugin>@pedro-angel`.

## How a pin works

No entry is pinned today. Until 2026-12-07 `engineering-discipline` (then named
`claude-agent-methodology`) was pinned by tag and
commit so that every update was a reviewed edit here; the owner retired that requirement, and
review now happens in the pull request to the plugin's own repository.

To pin an entry, give its source both a `ref` and a `sha`: when both are present the `sha` is the
effective pin, and Claude Code checks out that commit directly.

## Renamed plugins

The top-level `renames` map in `.claude-plugin/marketplace.json` records every former plugin name
and its current one, so Claude Code migrates existing installs and their `enabledPlugins` keys.
It is append-only: a second rename adds an entry and leaves the first in place.

| Former name | Current name | Date |
| :--- | :--- | :--- |
| `claude-agent-methodology` | `engineering-discipline` | 2026-12-08 |

## Adding a plugin

Add an entry to `.claude-plugin/marketplace.json` and validate before opening the PR:

```bash
claude plugin validate .
```
