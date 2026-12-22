# Contribute a plugin

First [write the plugin](https://github.com/garthdw/launcher/blob/main/docs/external-plugins/write-a-plugin.md) and try it with `scripts/try plugins/<name>`, which opens a second Launcher with only that plugin and leaves your own alone. Then open a pull request with one plugin in it, in one of two ways:

- **Kept here:** add its folder as `plugins/<name>/`. You license it as this repository is.
- **Kept in your repository:** add `external/<name>.toml`, naming the commit to list:

  ```toml
  repo = "https://github.com/you/your-plugin"
  commit = "0123456789abcdef0123456789abcdef01234567"
  path = "plugin"  # The folder that holds plugin.toml. Leave it out for the repository's root.
  ```

`<name>` is the `name` in `plugin.toml`. To update a plugin, change its folder or its `commit`. Every version is reviewed.

If the plugin needs a later Launcher than others do, add the version to `launcher.toml`.

Attach screenshots to the pull request, not the plugin's folder: what the plugin does in the panel, and its page in the settings window. Use made-up data, since the pull request is public. `scripts/screenshot` takes them with only your plugin installed, and coding agents can follow the `add-plugin` skill in `.agents/skills`.

## What the checks need

- Scripts only: every file is text, or a PNG. No links or submodules, and 4 MB at most.
- ShellCheck passes on shell scripts.
- Launcher installs the plugin.
- The scan finds no risky code: text run as code, AppleScript built from variables, or reading secrets. It uses [Semgrep](https://semgrep.dev), with its public rules and those in `rules.yml`, and [Bandit](https://bandit.readthedocs.io) for Python. Comments that turn a rule off, such as `nosemgrep`, do nothing here.

When a plugin has a good reason for something the scan refuses, say so in the pull request and add it to `exceptions.toml`.

To run them, install [ShellCheck](https://www.shellcheck.net), [uv](https://docs.astral.sh/uv/) and Rust, commit your change, and run:

```sh
cargo build --locked --manifest-path installer/Cargo.toml
uv run registry.py check installer/target/debug/installer
uv run scan.py origin/main
```

If the plugin has tests, in `test_*.py` files beside `plugin.toml` that use `unittest`, run `uv run registry.py test origin/main` too. It runs only those of the plugins you changed, as the checks do.

When you change the Python here or `rules.yml`, run `uv run -m unittest` too.

## What a review checks

The reviewer reads every line that changed. For a plugin kept elsewhere, the check's summary shows them. The summary also lists what the scan found, and marks what's new in this version, such as a first use of the network. When a plugin that changed uses the network, a comment on the pull request lists the calls and the addresses in its files: they're allowed, but say in the description where they send data. The scan misses code that hides what it does, so a clean one proves nothing.

- It does what its title and description say, and nothing they leave out.
- It downloads no code to run, and doesn't update itself.
- It sends data only where its description says, and only what that needs.
- What the user types reaches commands as arguments or data, never as code: no `eval`, and no building of shell or AppleScript text.
- It reads no secrets, such as keychain items, SSH keys, tokens or browser data, unless its description says so.
- It writes only to `context.data_directory`, or where its description says.
- It asks first (`confirm`) before it deletes anything.
- `requires` lists every program it needs that macOS doesn't come with, and `permissions` only what it uses.
- Nothing is minified, encoded or generated without its source.
- The name and title don't pass it off as another plugin, product or author.
- For a plugin kept elsewhere, the commit is on a branch of the author's repository. GitHub shows a warning on the commit's page when it's only in a fork.
