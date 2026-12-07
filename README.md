# claude-plugins

The plugin catalog for [pedro-angel](https://github.com/pedro-angel)'s Claude Code plugins.

Each entry takes one of three forms, chosen per plugin:

- **Follows `main`** of the plugin's own repository, with no version: the commit is the version, so
  every merge there is an update and this catalog is not touched. The default for new plugins.
- **Pinned** to a tag and an exact commit of the plugin's own repository: an update is a reviewed
  edit here. For plugins whose changes must be reviewed before they reach a machine.
- **In this repository**, under `plugins/<name>/` with a relative-path source: for small plugins
  that do not need a repository of their own. None yet.

## Use it

```bash
claude plugin marketplace add pedro-angel/claude-plugins
claude plugin install claude-agent-methodology@pedro-angel
```

Or declare it in a repository's `.claude/settings.json`, so anyone who trusts that project gets
it without a separate prompt:

```json
{
  "extraKnownMarketplaces": {
    "pedro-angel": { "source": { "source": "github", "repo": "pedro-angel/claude-plugins" } }
  },
  "enabledPlugins": { "claude-agent-methodology@pedro-angel": true }
}
```

## What it lists

| Plugin | Source | Form |
| :--- | :--- | :--- |
| `claude-agent-methodology` | [pedro-angel/claude-agent-methodology](https://github.com/pedro-angel/claude-agent-methodology) | pinned: `v0.3.1` → `0d31dd7` |
| `bambu-retarget` | [pedro-angel/bambu-retarget](https://github.com/pedro-angel/bambu-retarget) | follows `main` |

## Updates

Claude Code installs a new copy only when a plugin's computed version changes. For an entry that
follows `main` that is every new commit; a plugin that declares a `version` in its manifest or
here is fixed until that value changes, so such entries declare none.

Auto-update is off by default for this marketplace. Turn it on per machine in `/plugin` >
Marketplaces, or run `claude plugin marketplace update pedro-angel` and
`claude plugin update <plugin>@pedro-angel`.

## How a pin works

A pinned entry names both a `ref` and a `sha`, and when both are present **the `sha` is the
effective pin** — Claude Code fetches and checks out that commit directly. The tag is what keeps
the commit reachable; the sha is what makes a moved tag detectable instead of followed. That is
the tag-addressed, SHA-asserted consumption ADR-0023 requires. Bumping a pinned plugin is a
reviewed edit of its `ref` and `sha` together, in a pull request here — never a silent retag
upstream.

## Adding a plugin

Add an entry to `.claude-plugin/marketplace.json` and validate before opening the PR:

```bash
claude plugin validate .
```
