# Security

Report a harmful plugin, or a way around the review, [privately on GitHub](https://github.com/garthdw/launcher-plugins/security/advisories/new) rather than in an issue.

Taking a plugin off the list stops new installs, and adding its version to `revoked.toml` turns it off for those who have it, the next time Launcher checks for updates, which is at most every three hours. It stays on for anyone who turned those checks off, or who enables it anyway. Neither removes the plugin from a Mac: `Launcher plugin remove NAME` does.
