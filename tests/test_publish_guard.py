"""publish.command が公開するファイルを4つに固定する（配布事故の防止）。

secrets/ cache/ state/ tests/ reports/ を公開リポへ混ぜないこと。
内部文書が丸ごと公開された過去の事故があるため、文字列検査で固定する。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

PUBLISH = os.path.join(BASE_DIR, "publish.command")
EXPECTED = ["web/index.html", "web/price_guide.js", "web/data.json",
            "web/data.mobile.json"]
FORBIDDEN = ("secrets", "cache/", "state/", "tests/", "reports/", "db.sqlite",
             "soba.json", "*", "keywords")


class PublishGuardTest(unittest.TestCase):
    def setUp(self):
        with open(PUBLISH, encoding="utf-8") as f:
            self.text = f.read()
        self.cp_lines = [l.strip() for l in self.text.split("\n")
                         if re.match(r"^\s*cp\s", l)]

    def test_single_cp_line(self):
        self.assertEqual(len(self.cp_lines), 1, self.cp_lines)

    def test_copies_exactly_four_files(self):
        line = self.cp_lines[0]
        found = [tok for tok in line.split() if tok.startswith("web/")]
        self.assertEqual(found, EXPECTED, line)

    def test_no_forbidden_path_in_cp(self):
        line = self.cp_lines[0]
        for bad in FORBIDDEN:
            self.assertNotIn(bad, line, bad)

    def test_destination_is_publish_dir(self):
        self.assertIn('"$PUB/"', self.cp_lines[0])

    def test_never_rewrites_history_or_forces_push(self):
        self.assertNotIn("--amend", self.text)
        self.assertNotRegex(self.text, r"git\s+push\s+(?:-[^\s]*f|--force)")

    def test_stages_only_the_four_distribution_files(self):
        self.assertNotIn("git add -A", self.text)
        self.assertIn('git add -- "${DIST_FILES[@]}"', self.text)
        self.assertIn('commit -q -m "data update" --only -- "${DIST_FILES[@]}"',
                      self.text.replace("\\\n      ", ""))

    def test_unexpected_staged_files_fail_closed_without_unstaging(self):
        self.assertIn("配布対象外のstage", self.text)
        self.assertNotIn("git reset", self.text)
        self.assertNotIn("git restore --staged", self.text)

    def test_requires_a_complete_collection_before_copy_or_push(self):
        collect = self.text.index("--require-complete-collect")
        copy = self.text.index("cp web/index.html")
        push = self.text.index("git push origin main")
        self.assertLess(collect, copy)
        self.assertLess(copy, push)
        self.assertIn("set -euo pipefail", self.text)

    def test_release_path_uses_the_validated_sonnet_model_explicitly(self):
        self.assertIn("image_judge.release_enabled()", self.text)
        self.assertIn("--judge --judge-model sonnet", self.text)
        self.assertNotIn("--judge-model codex:gpt-5.6-sol", self.text)

    def test_release_model_matches_image_judge_constant(self):
        import image_judge
        self.assertEqual(image_judge.RELEASE_AI_MODEL, "sonnet")
        self.assertIn("--judge-model %s" % image_judge.RELEASE_AI_MODEL, self.text)

    def test_unchanged_distribution_is_a_noop(self):
        self.assertIn("git diff --cached --quiet", self.text)


class PublishRuntimeTest(unittest.TestCase):
    """隔離したローカルbare remoteで、index混入防止とpush再送を実動作で確かめる。"""

    FILES = ("index.html", "price_guide.js", "data.json", "data.mobile.json")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="publish_guard_")
        self.project = os.path.join(self.tmp, "project")
        self.repo = os.path.join(self.project, "_publish")
        self.remote = os.path.join(self.tmp, "origin.git")
        os.makedirs(os.path.join(self.project, "web"))
        shutil.copy2(PUBLISH, os.path.join(self.project, "publish.command"))
        subprocess.check_call(["git", "init", "--bare", self.remote],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.check_call(["git", "init", self.repo], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        self.git("checkout", "-b", "main")
        for name in self.FILES:
            self.write(os.path.join(self.repo, name), "old-" + name)
            self.write(os.path.join(self.project, "web", name), "old-" + name)
        self.git("add", "--", *self.FILES)
        self.git("-c", "user.email=test@example.invalid", "-c", "user.name=test",
                 "commit", "-m", "initial")
        self.git("remote", "add", "origin", self.remote)
        self.git("push", "-u", "origin", "main")
        self.fakebin = os.path.join(self.tmp, "fakebin")
        os.makedirs(self.fakebin)
        fake = os.path.join(self.fakebin, "python3")
        self.write(fake, "#!/bin/sh\nexit 0\n")
        os.chmod(fake, 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def git(self, *args, check=True):
        return subprocess.run(["git", *args], cwd=self.repo, check=check,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True)

    def run_publish(self):
        env = dict(os.environ)
        env["PATH"] = self.fakebin + ":/usr/bin:/bin"
        return subprocess.run(["/bin/bash", "publish.command"], cwd=self.project,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True)

    def test_preexisting_internal_stage_is_preserved_and_not_committed(self):
        self.write(os.path.join(self.repo, "reports", "internal.md"), "internal")
        self.git("add", "--", "reports/internal.md")
        before = self.git("rev-parse", "HEAD").stdout.strip()
        self.write(os.path.join(self.project, "web", "index.html"), "new-index")
        got = self.run_publish()
        self.assertNotEqual(got.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), before)
        staged = self.git("diff", "--cached", "--name-only").stdout.splitlines()
        self.assertEqual(staged, ["reports/internal.md"])

    def test_push_failure_is_retried_when_next_run_has_no_new_diff(self):
        self.write(os.path.join(self.project, "web", "index.html"), "new-index")
        hook = os.path.join(self.remote, "hooks", "pre-receive")
        self.write(hook, "#!/bin/sh\nexit 1\n")
        os.chmod(hook, 0o755)
        first = self.run_publish()
        self.assertNotEqual(first.returncode, 0)
        ahead = self.git("rev-list", "--count", "origin/main..HEAD").stdout.strip()
        self.assertEqual(ahead, "1")
        os.unlink(hook)
        second = self.run_publish()
        self.assertEqual(second.returncode, 0)
        local = self.git("rev-parse", "HEAD").stdout.strip()
        remote = subprocess.check_output(
            ["git", "--git-dir", self.remote, "rev-parse", "refs/heads/main"],
            text=True).strip()
        self.assertEqual(remote, local)


if __name__ == "__main__":
    unittest.main()
