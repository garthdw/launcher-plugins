---
name: add-plugin
description: Add a plugin to this registry, or update one, from writing its folder to opening the pull request with screenshots of what it does and its settings page. Use when asked to add, submit, list or update a Launcher plugin, or to add screenshots to a plugin's pull request.
---

# Add a plugin

`CONTRIBUTING.md` has the two ways to list a plugin, the checks and what a review looks for. Read it first. A pull request holds one plugin and nothing else.

## Write it

The format and protocol are in Launcher's [plugin reference](https://github.com/garthdw/launcher/blob/main/docs/external-plugins/reference.md), also in `docs/external-plugins/` of a checkout. The plugins in `plugins/` are small examples: `repos` has settings and an icon, `clipboard` confirms, `ping` streams.

- `description` is the plugin's documentation, shown on its settings page and in the index. Say what it does, each prefix and shortcut, what it sends and where, and any version `requires` can't express. Don't add a README: every file in the folder is installed, and changing one publishes a new version.
- Anything a user would want to change is a `[[setting]]`, with a `description`.
- Keep screenshots out of the folder too, for the same reason.

## Check it

Commit, since the checks read commits, then run the three commands under "What the checks need" in `CONTRIBUTING.md`. Fix what the scan refuses; add to `exceptions.toml` only with a reason a reviewer would accept.

## Let the user try it

`scripts/try plugins/NAME` opens a second Launcher with only this plugin, on temporary settings, until Ctrl-C. Give the user the command to run in their own terminal, with a few queries to type and what each should show. Its folder can be in another worktree.

## Take screenshots

`scripts/screenshot` runs a second Launcher on temporary settings with only this plugin, and saves just its window. It needs a checkout of [Launcher](https://github.com/garthdw/launcher) beside this repository, or at `$LAUNCHER_REPO`, built with its `scripts/bundle`. Its comment lists the options. Each run takes the keyboard for a few seconds, so tell the user before starting.

```sh
scripts/screenshot plugins/repos "$scratchpad/open.png" 'repo cargo'
scripts/screenshot plugins/repos "$scratchpad/settings.png" --settings
scripts/screenshot --data "$scratchpad/data" plugins/NAME "$scratchpad/detail.png" 'QUERY' right right
```

Take:

1. Each main thing the plugin does: the rows for a typical query, and a row's detail if it has one. One per prefix, provider or fallback worth showing. A fallback shows only when `fallbacks` lists it, so pass that with `--config`.
2. Its settings page, always: it shows the description as users read it, even when there's nothing to set.
3. For an update, only what changed, before and after. Take the first from `main`'s version of the folder.

The repository is public and an uploaded image can't be reliably taken back. Use made-up data: a neutral query, and `--data` for a plugin that shows history or other saved data. Don't press `return` on a row that acts outside the panel. Read every image before attaching it, and check that:

- it shows nothing private, such as names, tokens, paths or real references;
- it shows the plugin's answer, not a loading bar or an error; raise `--wait` for a slow one;
- the settings page isn't cut off; raise `--height` if it is.

If the screenshots can't be taken, say so in the pull request rather than leaving them out silently.

## Open the pull request

Write the body to a file in the scratchpad, with the images beside it:

- What the plugin does, in a sentence or two, then its prefixes and shortcuts.
- `### Screenshots`, each with alt text and a caption saying what was typed.
- `### For the review`: what it sends and where, what it writes, what it needs installed, and why for anything in `exceptions.toml`.
- `**Checked:**` what was run, in Launcher as well as the checks, and `**Not checked:**` what wasn't.

```markdown
### Screenshots
`repo cargo`:

![A row that opens the cargo repository](./open.png)

Its settings:

![The organisation and site settings](./settings.png)
```

`gh` uploads each `--attach` and rewrites the body's `./` paths to it:

```sh
gh pr create --title "Add the repos plugin" --body-file "$scratchpad/body.md" --attach "$scratchpad/open.png" --attach "$scratchpad/settings.png"
```

For an open pull request, edit its current body (`gh pr view N --json body --jq .body`) and pass the same flags to `gh pr edit N`. Then read the body back: no `./` path should be left. If an upload fails, `gh` exits non-zero but still creates the pull request, so attach the rest with `gh pr edit`.
