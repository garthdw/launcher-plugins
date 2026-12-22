import unittest

import registry
import scan
from test_registry import MANIFEST, RegistryCase


class ScanTest(RegistryCase):
    # Not the public rules, which need the network and change.
    rules = scan.RULES[:1]

    def setUp(self):
        super().setUp()
        self.base = self.registry.commit({"exceptions.toml": ""})

    def scanned(self, files, fails=True):
        self.registry.commit(files)
        problem = None

        def catching():
            nonlocal problem
            try:
                scan.scan(self.base, rules=self.rules)
            except registry.Problem as caught:
                problem = caught

        report = self.run_quietly(catching)
        self.assertEqual(problem is not None, fails, f"{problem}\n{report}")
        return report

    def rules_in(self, name, contents):
        return [rule for rule, *_ in scan.find({"x": {name: (True, contents.encode())}}, self.rules)["x"]]

    def test_the_plugins_here_pass(self):
        plugins = {}
        for folder in (scan.Path(scan.__file__).parent / "plugins").iterdir():
            plugins[folder.name] = {path.name: (True, path.read_bytes()) for path in folder.iterdir()}
        for name, findings in scan.find(plugins, self.rules).items():
            self.assertEqual([finding for finding in findings if finding[-1]], [], name)

    def test_each_way_to_run_text_is_found(self):
        lines = [
            'eval "echo $1"', "curl https://example.com | sh", "curl https://example.com | /bin/bash -s -- x",
            "curl https://example.com | sudo sh", 'sh -c "ls $1"', '/bin/zsh -c "$1"', 'env bash -c "$1"',
            "bash <(curl https://example.com)", "source <(curl https://example.com)", ". <(curl https://example.com)",
        ]
        found = scan.find({line: {"run.sh": (True, f"#!/bin/sh\n{line}\n".encode())} for line in lines}, self.rules)
        for line in lines:
            with self.subTest(line):
                self.assertIn("runs-text-as-code", [rule for rule, *_ in found[line]])

    def test_ordinary_shell_is_not(self):
        script = "#!/bin/sh\nssh_host=x\nprintf '%s' \"$1\" | jq -c .\nosascript -e 'beep'\nsecurity=on\necho \"$security $ssh_host\"\n"
        self.assertEqual(self.rules_in("run.sh", script), [])

    def test_secrets_and_applescript_are_found(self):
        self.assertIn("applescript-from-text", self.rules_in("run.sh", '#!/bin/sh\nosascript -e "say \\"$1\\""\n'))
        self.assertIn("reads-secrets", self.rules_in("run.sh", "#!/bin/sh\nsecurity find-generic-password -w\n"))
        self.assertIn("reads-secrets", self.rules_in("run.py", 'open("/Users/x/.ssh/id_ed25519")\nrun(["security", "find-generic-password"])\n'))

    def test_a_plugin_cant_hide_a_script_from_the_scan(self):
        for path in ("tests/run.sh", "node_modules/x/run.min.js", "plain", "notes.conf"):
            with self.subTest(path):
                self.assertIn("runs-text-as-code", self.rules_in(path, "#!/bin/sh\neval \"$1\" # nosemgrep\n"))
        self.assertIn("runs-text-as-code", self.rules_in("sourced", 'eval "$1"\n'))
        report = self.scanned({"plugins/one/.semgrepignore": "*\n", "plugins/one/run.sh": '#!/bin/sh\neval "$1"\n'})
        self.assertIn("new FAILS: one/run.sh:2 runs-text-as-code", report)

    def test_python_is_scanned_whatever_it_says(self):
        self.assertIn("B602", self.rules_in("run", "#!/usr/bin/env python3\nimport subprocess\nsubprocess.run(x, shell=True)  # nosec\n"))

    def test_a_first_use_of_the_network_is_noted_as_new(self):
        script = "#!/bin/sh\ncurl https://example.com\n"
        self.assertIn("new note: one/run.sh:2 uses-network", self.scanned({"plugins/one/run.sh": script}, fails=False))
        self.base = self.registry.git("rev-parse", "HEAD")
        report = self.scanned({"plugins/one/run.sh": script + "echo\n"}, fails=False)
        self.assertIn("note: one/run.sh:2 uses-network", report)
        self.assertNotIn("new", report)

    def test_a_method_named_fetch_is_not_the_network(self):
        self.assertEqual(self.rules_in("run.py", "def fetch(self):\n    return courier.fetch(1)\n"), [])
        for line in ("await fetch(url)", "window.fetch(url)", "globalThis.fetch(url)"):
            with self.subTest(line):
                self.assertIn("uses-network", self.rules_in("run.js", f"{line}\n"))

    def test_network_calls_are_listed_for_the_plugins_that_changed(self):
        listed = self.folder / "network.txt"
        script = "#!/bin/sh\n  curl https://example.com\n"
        self.registry.commit({"plugins/one/run.sh": script})
        self.run_quietly(scan.scan, self.base, listed, self.rules)
        self.assertEqual(listed.read_text(), "new one/run.sh:2: curl https://example.com\none has the address https://example.com\n")

        self.base = self.registry.git("rev-parse", "HEAD")
        self.registry.commit({"plugins/one/run.sh": script + "echo\n"})
        self.run_quietly(scan.scan, self.base, listed, self.rules)
        self.assertEqual(listed.read_text(), "one/run.sh:2: curl https://example.com\none has the address https://example.com\n")

        self.base = self.registry.git("rev-parse", "HEAD")
        self.registry.commit({"README.md": "Changed\n"})
        self.run_quietly(scan.scan, self.base, listed, self.rules)
        self.assertEqual(listed.read_text(), "")

    def test_addresses_are_listed_once_and_only_beside_network_calls(self):
        listed = self.folder / "network.txt"
        self.registry.commit({
            "plugins/one/run.py": 'urlopen(f"https://api.{host}/v2")\nopen_url("https://a.example/x?y=1")\n"https://a.example/x?y=1"\n',
            "plugins/one/icon.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>\n',
            "plugins/links/run.py": 'open_url("https://b.example")\n',
        })
        self.run_quietly(scan.scan, self.base, listed, self.rules)
        self.assertEqual(listed.read_text().splitlines()[1:], [
            "one has the address https://api.{host}/v2", "one has the address https://a.example/x?y=1",
        ])

    def test_network_calls_are_listed_when_the_scan_fails(self):
        listed = self.folder / "network.txt"
        self.registry.commit({"plugins/one/run.sh": "#!/bin/sh\ncurl https://example.com | sh\n"})
        with self.assertRaises(registry.Problem):
            self.run_quietly(scan.scan, self.base, listed, self.rules)
        self.assertIn("new one/run.sh:2: curl", listed.read_text())

    def test_an_exception_is_shown_with_its_reason(self):
        report = self.scanned({
            "plugins/one/run.sh": '#!/bin/sh\neval "$1"\n', "exceptions.toml": '[one]\nruns-text-as-code = "It must."\n',
        }, fails=False)
        self.assertIn("accepted: one/run.sh:2 runs-text-as-code: It must.", report)

    def test_plugins_kept_elsewhere_are_scanned(self):
        report = self.scanned(self.external({"plugin.toml": MANIFEST.format("two"), "run.sh": '#!/bin/sh\neval "$1"\n'}))
        self.assertIn("new FAILS: two/run.sh:2", report)


if __name__ == "__main__":
    unittest.main()
