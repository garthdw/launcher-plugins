"""Scans every plugin for risky code, and reports in Markdown what it finds and what's new since BASE.

scan.py BASE [NETWORK]

Lists the network calls of the plugins that changed, and the addresses in them, in NETWORK, a file,
for a comment on the pull request.

Run it with `uv run`, which installs the tools it needs. Finds careless code and plain
abuse: someone hiding what a script does can get past it, so it doesn't stand in for a review.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from pathlib import Path

import registry
from registry import Problem

RULES = [str(registry.ROOT / "rules.yml"), "p/default", "p/command-injection", "p/security-audit"]
# Every fetch in Python, which `uses-network` reports without failing.
SKIPPED_RULE = "python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected"
SKIPPED_TEST = "B310"
NETWORK_RULES = {"uses-network", "uses-fetch"}
# Not the ones that XML, such as an SVG, names its formats with.
ADDRESS = re.compile(r"""https?://(?!www\.w3\.org/)[^\s"'`<>)\\]+""", re.IGNORECASE)
# A line, and those after it while each ends as one that goes on does.
WHOLE_CALL = re.compile(r"(?:.*[\\(\[{,][ \t\r]*\n){0,20}.*")
INTERPRETERS = {"python": ".py", "node": ".js", "ruby": ".rb", "php": ".php"}
# Anything else is read as shell, so a script can't avoid the shell rules by its name.
KNOWN_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".php", ".swift", ".toml", ".json", ".yml", ".yaml", ".svg", ".md", ".txt"}


def suffix(path, text):
    if shebang := re.match(r"#!.*", text):
        for interpreter, name in INTERPRETERS.items():
            if interpreter in shebang[0]:
                return name
        return ".sh"
    given = Path(path).suffix.lower()
    return given if given in KNOWN_SUFFIXES else ".sh"


def run(tool, *arguments, folder):
    """The JSON a tool writes. Both exit with 1 when they find something."""
    done = subprocess.run(
        [Path(sys.executable).parent / tool, *arguments],
        cwd=folder, capture_output=True, text=True, env=os.environ | {"SEMGREP_SEND_METRICS": "off"},
    )
    if done.returncode not in (0, 1):
        raise Problem(f"{tool} failed: {(done.stderr or done.stdout).strip()}")
    return json.loads(done.stdout)


def texts(files):
    return {path: contents.decode(errors="replace") for path, (_, contents) in files.items() if not registry.is_png(contents)}


def find(plugins, rules):
    """What the tools find in the files of `plugins`, by key: (rule, path, line, message, whether it fails)."""
    found = {key: [] for key in plugins}
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        # Under names of ours, since Semgrep skips files by their names, such as those in `tests/`,
        # or as a plugin's own .semgrepignore says.
        placed = {}
        for key, files in plugins.items():
            for path, text in texts(files).items():
                name = f"{len(placed)}{suffix(path, text)}"
                (folder / name).write_text(text)
                placed[name] = (key, path)
        if not placed:
            return found
        configs = [f"--config={rule}" for rule in rules]
        semgrep = run(
            "semgrep", "scan", "--json", "--quiet", "--disable-nosem", "--no-git-ignore", "--max-target-bytes=0",
            "--disable-version-check", f"--exclude-rule={SKIPPED_RULE}", *configs, *sorted(placed), folder=folder,
        )
        if missed := placed.keys() - {Path(name).name for name in semgrep["paths"]["scanned"]}:
            raise Problem(f"semgrep didn't scan {', '.join(placed[name][1] for name in sorted(missed))}")
        for result in semgrep["results"]:
            key, path = placed[Path(result["path"]).name]
            extra = result["extra"]
            found[key].append((
                result["check_id"].split(".")[-1], path, result["start"]["line"], extra["message"], extra["severity"] != "INFO",
            ))
        for error in semgrep["errors"]:
            if name := error.get("path"):
                key, path = placed[Path(name).name]
                found[key].append(("not-all-read", path, 0, "Semgrep couldn't read all of it: read it with care.", False))
        if scripts := sorted(name for name in placed if name.endswith(".py")):
            bandit = run(
                "bandit", "--format=json", "--quiet", "--ignore-nosec", f"--skip={SKIPPED_TEST}", "--severity-level=medium",
                *scripts, folder=folder,
            )
            for result in bandit["results"]:
                key, path = placed[Path(result["filename"]).name]
                found[key].append((result["test_id"], path, result["line_number"], result["issue_text"], True))
            for error in bandit["errors"]:
                key, path = placed[Path(error["filename"]).name]
                found[key].append(("not-all-read", path, 0, "Bandit couldn't read it: read it with care.", False))
    return {key: sorted(set(findings)) for key, findings in found.items()}


def network_use(name, files, findings, old):
    """The lines of a plugin that use the network, then every address in its files."""
    contents = texts(files)
    new = "" if old & NETWORK_RULES else "new "
    calls = [
        f"{new}{name}/{path}:{line}: "
        + textwrap.shorten(WHOLE_CALL.match(contents[path].split("\n", line - 1)[-1])[0], 200, placeholder=" [cut]")
        for rule, path, line, *_ in findings if rule in NETWORK_RULES
    ]
    if not calls:
        return []
    # A dict, to list each once and in order.
    return calls + list(dict.fromkeys(
        f"{name} has the address {address}" for text in contents.values() for address in ADDRESS.findall(text)
    ))


def scan(base, network=None, rules=RULES):
    before, after = registry.sources(base), registry.sources("HEAD")
    exceptions = tomllib.loads((registry.ROOT / "exceptions.toml").read_text())
    if unknown := exceptions.keys() - after.keys():
        raise Problem(f"exceptions.toml: there's no plugin {', '.join(sorted(unknown))}")
    changed = {name for name, source in after.items() if before.get(name) != source}
    found = find(
        {("after", name): registry.read(source) for name, source in after.items()}
        | {("before", name): registry.read(before[name]) for name in changed & before.keys()},
        rules,
    )
    lines, failed, used = [], [], []
    for name, source in after.items():
        old = {rule for rule, *_ in found.get(("before", name), [])}
        for rule, path, line, message, fails in found["after", name]:
            reason = exceptions.get(name, {}).get(rule)
            state = "accepted" if reason else "FAILS" if fails else "note"
            new = "new " if name in changed and rule not in old else ""
            lines.append(f"{new}{state}: {name}/{path}:{line} {rule}: {' '.join((reason or message).split())}")
            if state == "FAILS":
                failed.append(name)
        if name in changed:
            used += network_use(name, registry.read(source), found["after", name], old)
    if network:
        # As ASCII, so a letter that looks like another shows in an address.
        Path(network).write_text("".join(f"{registry.printable(line)}\n" for line in used), "ascii", "backslashreplace")
    print("## Scan\n")
    print(registry.fenced("\n".join(map(registry.printable, lines)) or "Nothing found."))
    if failed:
        raise Problem(f"the scan found risky code in {', '.join(dict.fromkeys(failed))}: see the job's summary")


if __name__ == "__main__":
    try:
        match sys.argv[1:]:
            case [_] | [_, _]:
                scan(*sys.argv[1:])
            case _:
                sys.exit(__doc__)
    except Problem as problem:
        sys.exit(str(problem))
