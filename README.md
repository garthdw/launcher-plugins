# Launcher plugins

The reviewed plugins that [Launcher](https://github.com/garthdw/launcher) can install with `Launcher plugin install NAME`. The command isn't in a Launcher release yet.

Plugins run with your permissions, without a sandbox. Every version here was reviewed, and Launcher installs only the files that were, but a review can miss things: read a plugin's source before you install it.

- `plugins/<name>/` holds the plugins kept here.
- `external/<name>.toml` points at a commit of a plugin kept in its author's repository.
- `launcher.toml` gives the oldest Launcher version a plugin works with.
- `revoked.toml` lists versions that turned out to be harmful, which Launcher warns about and refuses to install.

When a change merges, CI publishes each new version as a release that can't change afterwards, and lists it in `index.json` on the `index` branch, which Launcher reads. Each plugin's `added` and `modified` there are when its first and latest changes reached `main`.

To add or update a plugin, see [CONTRIBUTING.md](CONTRIBUTING.md). To report a harmful plugin, see [SECURITY.md](SECURITY.md).

## License

The registry and the plugins in `plugins/` are licensed under either of [Apache License 2.0](LICENSE-APACHE) or [MIT](LICENSE-MIT) at your option. Plugins kept elsewhere have their authors' licenses.
