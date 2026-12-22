//! Launcher's `plugin` command by itself, which CI runs so plugins are hashed and installed as
//! Launcher does it.

fn main() {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    std::process::exit(launcher_marketplace::run_command(&arguments).unwrap_or(64));
}
