"""Checks, builds and publishes the registry. Needs git, and an installer built from `installer/`.

registry.py check INSTALLER                 checks every plugin, and installs each as Launcher does
registry.py test BASE                       runs the Python tests of plugins kept here that changed since BASE
registry.py diff BASE                       prints what changed since BASE in plugins kept elsewhere
registry.py build INSTALLER DIST [PREVIOUS] writes the index and the archives not in PREVIOUS, an index
registry.py publish DIST                    releases the new archives, then replaces the published index

Plugins are read from commits, so commit a change before checking it. Only `test` runs a plugin.
"""

import base64
import difflib
import functools
import gzip
import hashlib
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REGISTRY = "garthdw/launcher-plugins"
RELEASES = f"https://github.com/{REGISTRY}/releases/download"
INDEX_BRANCH = "index"
SIZE_LIMIT = 4 * 1024 * 1024
# GitHub drops a job summary over 1 MiB, which would leave a reviewer nothing to read.
DIFF_LIMIT = 900_000
# They make text show in another order than it runs in.
BIDI_CONTROLS = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class Problem(Exception):
    pass


@dataclass(frozen=True)
class Source:
    """Where a version of a plugin's files are."""

    repository: str
    commit: str
    path: str

    @property
    def page(self):
        return f"https://github.com/{self.repository}/tree/{self.commit}/{self.path}".rstrip("/")


def git(*arguments, folder=None):
    done = subprocess.run(
        ["git", *arguments], cwd=folder or ROOT, capture_output=True, env=os.environ | {"GIT_TERMINAL_PROMPT": "0"}
    )
    if done.returncode:
        raise Problem(f"git {arguments[0]}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def sources(revision):
    """Every plugin the registry lists at `revision`, by name."""
    found = {}
    listed = git("ls-tree", "-r", "-z", "--name-only", revision, "plugins", "external").decode()
    for file in filter(None, listed.split("\0")):
        folder, _, rest = file.partition("/")
        name = rest.split("/")[0] if folder == "plugins" else rest.removesuffix(".toml")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise Problem(f"{file}: a plugin's name can have only a-z, 0-9 and -")
        if folder == "plugins":
            path = f"plugins/{name}"
            if name in found and found[name].path == path and found[name].repository == REGISTRY:
                continue
            commit = git("log", "-1", "--format=%H", revision, "--", path).decode().strip()
            source = Source(REGISTRY, commit, path)
        else:
            source = pointer(file, git("show", f"{revision}:{file}").decode())
        if name in found:
            raise Problem(f"`{name}` is in both plugins/ and external/")
        found[name] = source
    return dict(sorted(found.items()))


def pointer(file, text):
    try:
        given = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise Problem(f"{file}: {error}") from error
    patterns = {
        "repo": r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)",
        "commit": r"([0-9a-f]{40})",
        "path": r"((?:[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*)?)",
    }
    if unknown := given.keys() - patterns.keys():
        raise Problem(f"{file}: unknown {', '.join(sorted(unknown))}")
    values = {}
    for key, pattern in patterns.items():
        match = re.fullmatch(pattern, str(given.get(key, "")))
        if not match:
            raise Problem(f"{file}: `{key}` is missing or wrong")
        values[key] = match[1]
    return Source(values["repo"].removesuffix(".git"), values["commit"], values["path"])


@functools.cache
def clones():
    folder = tempfile.TemporaryDirectory()
    git("init", "--quiet", "--bare", folder.name)
    return folder


@functools.cache
def read(source):
    """The files of a plugin, by path: whether each is executable, and its contents."""
    if source.repository == REGISTRY:
        folder = ROOT
    else:
        folder = clones().name
        git("fetch", "--quiet", "--depth=1", f"https://github.com/{source.repository}", source.commit, folder=folder)
    # The tree itself, since a checkout or `git archive` lets the repository's attributes change or hide files.
    listed = git("ls-tree", "-r", "-l", "-z", "--full-tree", f"{source.commit}:{source.path}", folder=folder)
    entries = []
    for line in filter(None, listed.decode().split("\0")):
        details, path = line.split("\t", 1)
        mode, _, blob, size = details.split()
        if mode not in ("100644", "100755"):
            raise Problem(f"{path} is a link or a submodule")
        entries.append((path, mode == "100755", blob, int(size)))
    if sum(size for *_, size in entries) > SIZE_LIMIT:
        raise Problem(f"it's over {SIZE_LIMIT // 1024 // 1024} MB")
    return {path: (executable, git("cat-file", "blob", blob, folder=folder)) for path, executable, blob, _ in entries}


def write(files, folder):
    for path, (executable, contents) in files.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
        target.chmod(0o755 if executable else 0o644)


def is_png(contents):
    return contents.startswith(b"\x89PNG\r\n\x1a\n")


def lint(files):
    """What's wrong with a plugin's files that installing it wouldn't show."""
    problems = []
    if len({path.lower() for path in files}) != len(files):
        problems.append("two files differ only in case, and are one file on most Macs")
    scripts = []
    for path, (_, contents) in files.items():
        if path.endswith(".png") and is_png(contents):
            continue
        try:
            text = contents.decode()
        except UnicodeDecodeError:
            text = "\0"
        if "\0" in text:
            problems.append(f"{path} is neither text nor a PNG")
        elif BIDI_CONTROLS.search(text):
            problems.append(f"{path} has characters that change the direction of text")
        elif path.endswith(".sh") or re.match(r"#!.*\b(ba|da|k)?sh\b", text):
            scripts.append(path)
    if scripts and not problems:
        with tempfile.TemporaryDirectory() as folder:
            write(files, Path(folder))
            # Without the plugin's own .shellcheckrc, which could turn checks off.
            done = subprocess.run(
                ["shellcheck", "--norc", "--", *(f"./{script}" for script in scripts)],
                cwd=folder, capture_output=True, text=True,
            )
            if done.returncode:
                problems.append((done.stdout + done.stderr).strip())
    return problems


def pack(files):
    packed = io.BytesIO()
    # Without times, so the same files always make the same archive.
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            for path, (executable, contents) in sorted(files.items()):
                member = tarfile.TarInfo(path)
                member.size = len(contents)
                member.mode = 0o755 if executable else 0o644
                archive.addfile(member, io.BytesIO(contents))
    return packed.getvalue()


def oldest_launchers(names):
    oldest = tomllib.loads((ROOT / "launcher.toml").read_text())
    for name, version in oldest.items():
        if name not in names:
            raise Problem(f"launcher.toml: there's no plugin `{name}`")
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(version)):
            raise Problem(f"launcher.toml: `{name}` needs a version such as \"0.2.0\"")
    return oldest


def revoked_versions():
    given = tomllib.loads((ROOT / "revoked.toml").read_text())
    if given.keys() - {"revoked"}:
        raise Problem("revoked.toml: every entry starts with [[revoked]]")
    versions = given.get("revoked", [])
    patterns = {"name": r"[a-z0-9][a-z0-9-]*", "sha256": r"[0-9a-f]{64}", "reason": r"\S.*"}
    for version in versions:
        if version.keys() != patterns.keys():
            raise Problem(f"revoked.toml: an entry has {', '.join(patterns)}, and nothing else")
        for key, pattern in patterns.items():
            if not re.fullmatch(pattern, str(version[key])) or not str(version[key]).isprintable():
                raise Problem(f"revoked.toml: `{version['name']}` has a wrong `{key}`")
    return versions


def entry(installer, name, source, base, dist):
    files = read(source)
    if "plugin.toml" not in files:
        raise Problem("there's no plugin.toml")
    try:
        manifest = tomllib.loads(files["plugin.toml"][1].decode())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise Problem(f"plugin.toml: {error}") from error
    with tempfile.TemporaryDirectory() as folder:
        write(files, Path(folder))
        sha256 = subprocess.run(
            [installer, "plugin", "hash", folder], check=True, capture_output=True, text=True
        ).stdout.strip()
    # Named by its files, so a version is released once and never changes.
    tag = f"{name}-{sha256[:16]}"
    archive = dist / tag / f"{tag}.tar.gz"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(pack(files))
    return {
        "name": name,
        "title": manifest.get("title", name),
        "description": manifest.get("description", ""),
        "requires": manifest.get("requires", []),
        "permissions": manifest.get("permissions", []),
        "source": source.page,
        "archive": f"{base}/{tag}/{tag}.tar.gz",
        "sha256": sha256,
    }


def dates(name):
    """When a plugin was added to the registry and last modified there."""
    # Along the first parents, so a merged change has the date of its merge, which is when it's published.
    landed = git(
        "log", "--first-parent", "--format=%ct", "HEAD", "--", f"plugins/{name}", f"external/{name}.toml"
    ).split()
    modified, added = (
        datetime.fromtimestamp(int(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ") for seconds in (landed[0], landed[-1])
    )
    return {"added": added, "modified": modified}


def build(installer, dist, base=RELEASES, previous=()):
    dist = Path(dist)
    listed = sources("HEAD")
    oldest = oldest_launchers(listed)
    revoked = revoked_versions()
    # An entry already published stays as it is, so an author who deletes a repository doesn't stop the rest.
    published = {(plugin["name"], plugin["source"]): plugin for plugin in previous}
    plugins, problems = [], []
    for name, source in listed.items():
        try:
            plugin = published.get((name, source.page)) or entry(installer, name, source, base, dist)
        except Problem as problem:
            problems.append(f"{name}: {problem}")
            continue
        if any((version["name"], version["sha256"]) == (name, plugin["sha256"]) for version in revoked):
            problems.append(f"{name}: this version is in revoked.toml, so list another or none")
            continue
        plugin = {key: value for key, value in plugin.items() if key not in ("launcher", "downloads")}
        plugins.append(plugin | dates(name) | ({"launcher": oldest[name]} if name in oldest else {}))
    if problems:
        raise Problem("\n".join(problems))
    dist.mkdir(parents=True, exist_ok=True)
    index = {"version": 1, "plugins": plugins, "revoked": revoked}
    (dist / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n")
    return plugins


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def check(installer):
    installer = Path(installer).resolve()
    problems = []
    for name, source in sources("HEAD").items():
        try:
            problems += [f"{name}: {problem}" for problem in lint(read(source))]
        except Problem as problem:
            problems.append(f"{name}: {problem}")
    if problems:
        raise Problem("\n".join(problems))
    with tempfile.TemporaryDirectory() as dist, tempfile.TemporaryDirectory() as config:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=dist))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        environment = os.environ | {"LAUNCHER_CONFIG_DIR": config, "LAUNCHER_REGISTRY": f"{base}/index.json"}
        for plugin in build(installer, dist, base):
            done = subprocess.run(
                [installer, "plugin", "install", plugin["name"], "--yes"],
                env=environment, capture_output=True, text=True,
            )
            print(done.stdout, end="")
            if done.returncode:
                problems.append(f"{plugin['name']}: {done.stderr.strip()}")
        server.shutdown()
        server.server_close()
    if problems:
        raise Problem("\n".join(problems))


def test(base):
    before = sources(base)
    problems = []
    for name, source in sources("HEAD").items():
        files = read(source) if source.repository == REGISTRY and source != before.get(name) else {}
        if not any(re.fullmatch(r"test\w*\.py", path) for path in files):
            continue
        with tempfile.TemporaryDirectory() as folder:
            write(files, Path(folder))
            done = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "--start-directory", folder], capture_output=True, text=True
            )
        if done.returncode:
            problems.append(f"{name}: {(done.stdout + done.stderr).strip()}")
        else:
            print(f"tested {name}")
    if problems:
        raise Problem("\n".join(problems))


def printable(line):
    """The line, as its escapes if it has characters that don't show, other than tabs."""
    return line if line.replace("\t", "").isprintable() else ascii(line)[1:-1]


def lines_to_show(file):
    if file is None:
        return []
    contents = file[1]
    if is_png(contents):
        return [f"a PNG of {len(contents)} bytes, SHA-256 {hashlib.sha256(contents).hexdigest()}"]
    return [printable(line) for line in contents.decode(errors="backslashreplace").split("\n")]


def fenced(text, language=""):
    # Longer than any run of backticks inside, so a plugin's files can't end the block.
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 3)
    return f"{fence}{language}\n{text}\n{fence}\n"


def diff(base):
    before, after = sources(base), sources("HEAD")
    shown = []
    for name, source in after.items():
        old = before.get(name)
        if source.repository == REGISTRY or source == old:
            continue
        old_files, new_files = read(old) if old else {}, read(source)
        lines = []
        for path in sorted(old_files.keys() | new_files.keys()):
            was, now = old_files.get(path), new_files.get(path)
            if was == now:
                continue
            for label, file in (("before", was), ("after", now)):
                kind = "absent" if file is None else "executable" if file[0] else "not executable"
                lines.append(f"# {path!a} {label}: {kind}")
            lines += difflib.unified_diff(
                lines_to_show(was), lines_to_show(now), f"a/{path!a}", f"b/{path!a}", lineterm=""
            )
        text = "\n".join(lines) or "No files changed."
        was = f"[{old.commit[:12]}]({old.page})" if old else "new"
        shown.append(f"## {name}\n\n{was} → [{source.commit[:12]}]({source.page})\n\n{fenced(text, 'diff')}")
    summary = "\n".join(shown) or "No plugin kept elsewhere changed.\n"
    if len(summary.encode()) > DIFF_LIMIT:
        raise Problem("the difference is too long to show whole: split the change")
    print(summary)


def gh(*arguments, stdin=None):
    return subprocess.run(["gh", *arguments], check=True, stdout=subprocess.PIPE, input=stdin, text=True).stdout


def publish(dist):
    dist = Path(dist)
    index = json.loads((dist / "index.json").read_text())
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{REGISTRY}/releases?per_page=100"))
    releases = [release for page in pages for release in page if not release["draft"]]
    tags = {release["tag_name"] for release in releases}
    for plugin in index["plugins"]:
        tag = plugin["archive"].rsplit("/", 2)[1]
        if tag not in tags:
            gh("release", "create", tag, str(dist / tag / f"{tag}.tar.gz"), f"--repo={REGISTRY}", "--latest=false",
               f"--target={os.environ['GITHUB_SHA']}", f"--title={tag}", f"--notes={plugin['source']}")
            print(f"released {tag}")
        plugin["downloads"] = sum(
            asset["download_count"]
            for release in releases if release["tag_name"].rpartition("-")[0] == plugin["name"]
            for asset in release["assets"]
        )
    text = json.dumps(index, indent=2, ensure_ascii=False) + "\n"
    contents = f"repos/{REGISTRY}/contents/index.json"
    current = json.loads(gh("api", f"{contents}?ref={INDEX_BRANCH}"))
    if base64.b64decode(current["content"]).decode() == text:
        print("the index is up to date")
        return
    # Through the API, so GitHub signs the commit, as the branch requires.
    gh("api", "--method=PUT", contents, "--input=-", stdin=json.dumps({
        "message": "Update the index", "branch": INDEX_BRANCH, "sha": current["sha"],
        "content": base64.b64encode(text.encode()).decode(),
    }))
    print("updated the index")


def main():
    match sys.argv[1:]:
        case ["check", installer]:
            check(installer)
        case ["test", base]:
            test(base)
        case ["diff", base]:
            diff(base)
        case ["build", installer, dist]:
            build(installer, dist)
        case ["build", installer, dist, previous]:
            build(installer, dist, previous=json.loads(Path(previous).read_text())["plugins"])
        case ["publish", dist]:
            publish(dist)
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except Problem as problem:
        sys.exit(str(problem))
