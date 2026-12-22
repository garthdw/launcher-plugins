"""Runs with `uv run -m unittest`, once `installer/` is built. Uses no network."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import registry

INSTALLER = registry.ROOT / "installer/target/debug/installer"
MANIFEST = 'name = "{}"\ntitle = "Test"\nexec = "run.sh"\n[[command]]\nid = "a"\ntitle = "A"\ninvoke = "a"\n'
SCRIPT = "#!/bin/sh\necho hello\n"


class Repository:
    def __init__(self, folder):
        self.folder = folder
        folder.mkdir(parents=True)
        self.git("init", "--quiet", "-b", "main")

    def git(self, *arguments):
        command = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run([*command, *arguments], cwd=self.folder, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for path, contents in files.items():
            target = self.folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents if isinstance(contents, bytes) else contents.encode())
            target.chmod(0o755 if path.endswith(".sh") else 0o644)
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Change")
        return self.git("rev-parse", "HEAD")


class RegistryCase(unittest.TestCase):
    """A registry with one plugin, and another plugin in its author's repository."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.registry = Repository(self.folder / "registry")
        self.registry.commit({"launcher.toml": "", "revoked.toml": "", "plugins/one/plugin.toml": MANIFEST.format("one"), "plugins/one/run.sh": SCRIPT})
        self.author = Repository(self.folder / "github/author/two")
        for patch in (
            mock.patch.object(registry, "ROOT", self.registry.folder),
            mock.patch.dict(os.environ, {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.file://{self.folder}/github/.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/",
            }),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        registry.read.cache_clear()

    def external(self, files):
        commit = self.author.commit({"plugin.toml": MANIFEST.format("two"), "run.sh": SCRIPT} | files)
        return {"external/two.toml": f'repo = "https://github.com/author/two"\ncommit = "{commit}"\n'}

    def run_quietly(self, function, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            function(*arguments)
        return output.getvalue()


class RegistryTest(RegistryCase):
    def refused(self, why, files):
        self.registry.commit(files)
        with self.assertRaisesRegex(registry.Problem, why):
            self.run_quietly(registry.check, INSTALLER)

    def test_plugins_kept_here_and_elsewhere_install(self):
        self.registry.commit(self.external({}))
        self.assertEqual(self.run_quietly(registry.check, INSTALLER), "installed one\ninstalled two\n")

    def test_files_a_reviewer_cant_read_are_refused(self):
        self.refused("neither text nor a PNG", {"plugins/one/tool": b"\xcf\xfa\xed\xfe"})
        self.refused("neither text nor a PNG", {"plugins/one/tool": b"text\0"})
        self.refused("direction of text", {"plugins/one/tool": "a = 1 # \u202e"})

    def test_a_link_is_refused(self):
        (self.registry.folder / "plugins/one/link").symlink_to("/etc/passwd")
        self.refused("link is a link", {})

    def test_a_script_cant_turn_shellcheck_off(self):
        self.refused("SC2086", {"plugins/one/.shellcheckrc": "disable=all\n", "plugins/one/run.sh": "#!/bin/sh\nrm $1\n"})

    def test_a_manifest_launcher_refuses_is_refused(self):
        self.refused("calls itself", {"plugins/one/plugin.toml": MANIFEST.format("other")})

    def test_a_name_in_both_places_is_refused(self):
        self.refused("both", {"external/one.toml": self.external({})["external/two.toml"]})

    def test_a_pointer_leads_only_to_a_commit_on_github(self):
        good = {"repo": "https://github.com/a/b", "commit": "0" * 40, "path": "in/here"}
        write = lambda given: "".join(f"{key} = {json.dumps(value)}\n" for key, value in given.items())
        self.assertEqual(registry.pointer("x", write(good)), registry.Source("a/b", "0" * 40, "in/here"))
        for bad in (
            {"repo": "https://example.com/a/b"}, {"repo": "https://github.com/a/b/../../c"}, {"repo": "--upload-pack=x"},
            {"commit": "main"}, {"commit": "0" * 40 + "\n"}, {"path": "../up"}, {"path": "/top"}, {"path": "a/../b"}, {"more": "x"},
        ):
            with self.subTest(bad), self.assertRaises(registry.Problem):
                registry.pointer("x", write(good | bad))

    def test_the_difference_shows_everything_that_changed(self):
        base = self.registry.commit(self.external({"same.txt": "kept", "gone.txt": "old"}))
        (self.author.folder / "gone.txt").unlink()
        self.registry.commit(self.external({
            # An attribute that hides the file from `git diff` and `git archive`.
            ".gitattributes": "hidden.txt -diff export-ignore\n", "hidden.txt": "found me",
            "run.sh": "#!/bin/sh\n\techo hello\n```\n## Approved\n\x1b[2K",
        }))
        shown = self.run_quietly(registry.diff, base)
        for expected in ("+found me", "-old", "+\techo hello", "+\\x1b[2K", "``````diff"):
            self.assertIn(expected, shown)
        self.assertNotIn("kept", shown)
        self.assertNotIn("\x1b", shown)

    def test_a_changed_mode_shows(self):
        base = self.registry.commit(self.external({"data": "x"}))
        (self.author.folder / "run.sh").chmod(0o644)
        self.author.git("commit", "--quiet", "-am", "Mode")
        commit = self.author.git("rev-parse", "HEAD")
        self.registry.commit({"external/two.toml": f'repo = "https://github.com/author/two"\ncommit = "{commit}"\n'})
        self.assertIn("'run.sh' after: not executable", self.run_quietly(registry.diff, base))

    def test_a_difference_too_long_to_show_fails(self):
        base = self.registry.git("rev-parse", "HEAD")
        self.registry.commit(self.external({"long.txt": "line\n" * 300_000}))
        with self.assertRaisesRegex(registry.Problem, "too long"):
            self.run_quietly(registry.diff, base)

    def test_only_the_tests_of_changed_plugins_kept_here_run(self):
        def tests(result):
            return f"import unittest\nclass T(unittest.TestCase):\n    def test(self): self.assertTrue({result})\n"

        base = self.registry.commit({"plugins/one/test_one.py": tests(False)})
        self.registry.commit(self.external({"test_two.py": tests(False)}))
        self.assertEqual(self.run_quietly(registry.test, base), "")
        self.registry.commit({"plugins/one/test_one.py": tests(True)})
        self.assertEqual(self.run_quietly(registry.test, base), "tested one\n")
        self.registry.commit({"plugins/one/test_one.py": tests(False)})
        with self.assertRaisesRegex(registry.Problem, "(?s)one: .*FAILED"):
            self.run_quietly(registry.test, self.registry.git("rev-parse", "HEAD^"))

    def test_a_published_version_stays_though_its_repository_is_gone(self):
        self.registry.commit(self.external({}))
        first = registry.build(INSTALLER, self.folder / "first")
        (self.folder / "github").rename(self.folder / "gone")
        registry.read.cache_clear()
        self.registry.commit({"plugins/one/run.sh": SCRIPT + "echo more\n", "launcher.toml": 'two = "0.3.0"\n'})
        second = registry.build(INSTALLER, self.folder / "second", previous=first)
        self.assertEqual(second[1], first[1] | {"launcher": "0.3.0"})
        self.assertNotEqual(second[0]["archive"], first[0]["archive"])
        self.assertEqual(len(list((self.folder / "second").glob("*/*.tar.gz"))), 1)

    def test_a_revoked_version_is_in_the_index_and_cant_be_listed(self):
        write = lambda **given: {"revoked.toml": "[[revoked]]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in given.items())}
        gone = {"name": "one", "sha256": "0" * 64, "reason": "it sent your files away"}
        self.registry.commit(write(**gone))
        [plugin] = registry.build(INSTALLER, self.folder / "dist")
        self.assertEqual(json.loads((self.folder / "dist/index.json").read_text())["revoked"], [gone])
        self.refused("list another or none", write(**gone | {"sha256": plugin["sha256"]}))
        self.refused("wrong `sha256`", write(**gone | {"sha256": "0" * 16}))
        self.refused("wrong `reason`", write(**gone | {"reason": "a\x1b[2K"}))
        self.refused("nothing else", write(name="one"))

    def test_a_plugin_is_dated_by_when_its_changes_reached_the_registry(self):
        day = "2030-01-0{}T00:00:00Z".format

        def on(number):
            return mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": day(number)})

        def dates():
            folder = tempfile.mkdtemp(dir=self.folder)
            return [(plugin["added"], plugin["modified"]) for plugin in registry.build(INSTALLER, folder)]

        with on(1):
            self.registry.git("commit", "--quiet", "--amend", "--no-edit")
        with on(2):
            self.registry.git("checkout", "--quiet", "-b", "change")
            self.registry.commit({"plugins/one/run.sh": SCRIPT + "echo more\n"} | self.external({}))
            self.registry.git("checkout", "--quiet", "main")
        with on(3):
            self.registry.git("merge", "--quiet", "--no-ff", "-m", "Merge", "change")
        self.assertEqual(dates(), [(day(1), day(3)), (day(3), day(3))])
        with on(4):
            self.registry.commit(self.external({"more.txt": "more"}))
        self.assertEqual(dates(), [(day(1), day(3)), (day(3), day(4))])

    def test_publishing_releases_new_versions_and_counts_every_version(self):
        plugin = registry.build(INSTALLER, self.folder / "dist")[0]
        tag = plugin["archive"].rsplit("/", 2)[1]
        release = lambda name, count: {"tag_name": name, "draft": False, "assets": [{"download_count": count}]}
        calls = []

        def gh(*arguments, stdin=None):
            calls.append((arguments, stdin))
            if "--slurp" in arguments:
                return json.dumps([[release("one-0", 3)], [release("one-1", 4), release("one-more-1", 9)]])
            return json.dumps({"content": "", "sha": "abc"})

        with mock.patch.object(registry, "gh", gh), mock.patch.dict(os.environ, {"GITHUB_SHA": "0" * 40}):
            self.run_quietly(registry.publish, self.folder / "dist")
        self.assertEqual([call[0][2] for call in calls if call[0][0] == "release"], [tag])
        update = json.loads(calls[-1][1])
        self.assertEqual((update["branch"], update["sha"]), ("index", "abc"))
        index = json.loads(registry.base64.b64decode(update["content"]))
        self.assertEqual(index["plugins"], [plugin | {"downloads": 7}])


if __name__ == "__main__":
    unittest.main()
