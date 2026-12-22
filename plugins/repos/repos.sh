#!/bin/sh
# The only request is an invoke of the prefix, whose `arg` is the repository's name. Every
# request carries the settings, at their values in config.toml or their defaults.
exec jq -c '
  .context.settings as $settings
  | {github: "github.com", gitlab: "gitlab.com", codeberg: "codeberg.org"}[$settings.site] as $host
  | {id, action: {open_url: "https://\($host)/\($settings.org | @uri)/\(.arg | @uri)"}}'
