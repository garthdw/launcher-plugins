# shellcheck shell=sh
# Sourced by the scripts here, to run a second Launcher with only one plugin, on temporary settings,
# so the user's own copy, settings and data are left alone.

root=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck disable=SC2034
launcher=${LAUNCHER_REPO:-$root/../launcher}
data='' config='' menu_bar=false process='' backdrop=''

fail() {
    echo "$(basename "$0"): $1" >&2
    exit 1
}

manifest_value() {
    uv run --quiet --project "$root" python -c 'import sys, tomllib
manifest = tomllib.load(open(sys.argv[1], "rb"))
print(manifest.get(sys.argv[2], manifest["name"]))' "$plugin/plugin.toml" "$1"
}

finish() {
    for started in $process $backdrop; do
        kill "$started" 2>/dev/null || true
        # Collects it here, so the shell doesn't report that it was killed.
        wait "$started" 2>/dev/null || true
    done
    rm -rf "$work"
}

# Writes the settings for the plugin in the folder $1 to $work, and has Launcher use them.
make_sandbox() {
    plugin=$(cd "$1" && pwd) || exit 1
    name=$(manifest_value name)
    work=$(mktemp -d)
    trap finish EXIT
    trap 'exit 130' INT TERM
    mkdir -p "$work/plugins" "$work/data/$name"
    # Linked, so ⌘R loads a change to the plugin.
    ln -s "$plugin" "$work/plugins/$name"
    [ -z "$data" ] || cp -R "$data/." "$work/data/$name"
    {
        # The user's own copy holds the default hotkey.
        printf 'hotkey = "alt+shift+space"\nmenu_bar = %s\n' "$menu_bar"
        [ -z "$config" ] || cat "$config"
        printf '\n[%s]\nenabled = false\n' window plugins.apps plugins.calculator plugins.cron plugins.devtools \
            plugins.jwt plugins.kagi plugins.system_settings
    } >"$work/config.toml"
    export LAUNCHER_CONFIG_DIR="$work"
}
