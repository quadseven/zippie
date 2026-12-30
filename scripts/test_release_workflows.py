"""Daily releases compare the files each app is built from.

What this holds together (#683):

- Each release workflow compares a list of paths, and checks out that same
  list with sparse-checkout. So a source the build reads and the list does not name
  is absent from the build, which fails. The pull request checks build from the
  same files, so it fails there first.
- A release runs on a daily schedule from main or by hand from main, never on a pull request.
- A running release is not cancelled, and a throwaway build cannot replace a
  waiting release.
- One job can write to the repository, and it holds no signing secret.
- The signing Mac is not held while Apple processes an iPhone build.

The path patterns are run through git itself, on this repository's own files.

Runs on every pull request from check.operator-hosts.yml, without pytest and
without PyYAML: `python3 scripts/test_release_workflows.py`.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import itertools
import json
import os
import re
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
ANDROID = "app.companion-android.release.yml"
IOS = "app.companion-ios.testflight.yml"

# Checkout-only extras: git and the package manifest need these to exist,
# and nothing in them goes into the app.
NOT_SHIPPED = {
    ANDROID: ["/.gitignore"],
    IOS: ["/.gitignore", "companion/ZippieCompanionKit/Tests/**"],
}
# The job that signs, and the pull request job that builds the same app from the
# same files.
SIGNING_JOB = {ANDROID: "apk", IOS: "testflight"}
# The jobs that hold a secret. Each refuses by itself what is not main.
GUARDED_JOBS = {ANDROID: ("gate", "apk"), IOS: ("gate", "testflight", "distribute")}
PR_BUILD = {
    ANDROID: ("check.android-signing.yml", "release-apk"),
    IOS: ("app.companion-ios.ci.yml", "app"),
}


def code(name: str) -> str:
    """The workflow without its comments."""
    lines = (WORKFLOWS / name).read_text(encoding="utf-8").splitlines()
    kept = (ln for ln in lines if not ln.lstrip().startswith("#"))
    return "\n".join(re.sub(r"\s+#\s.*$", "", ln) for ln in kept) + "\n"


def block(text: str, key: str, indent: int) -> str:
    """The body under `key` at this indent: every deeper line that follows it."""
    pad = " " * indent
    found = re.search(rf"^{pad}{re.escape(key)}:.*\n((?:{pad} +.*\n|\n)*)", text, re.M)
    if not found:
        raise AssertionError(f"no `{key}:` at indent {indent}")
    return found.group(1)


def block_line(text: str, key: str) -> str:
    """The value of a job's own `key: value`."""
    return re.search(rf"^    {re.escape(key)}: (.+)$", text, re.M).group(1)


def event_paths(name: str, event: str) -> list[str]:
    body = block(block(code(name), "on", 0), event, 2)
    return re.findall(r"^      - '([^']+)'$", block(body, "paths", 4), re.M)


def build_inputs(name: str) -> list[str]:
    from release_due import build_paths

    return build_paths(WORKFLOWS / name)


def jobs(name: str) -> list[str]:
    return re.findall(r"^  ([\w-]+):$", block(code(name), "jobs", 0), re.M)


def job(name: str, job_id: str) -> str:
    return block(block(code(name), "jobs", 0), job_id, 2)


def sparse_paths(name: str, job_id: str) -> list[str]:
    text = job(name, job_id)
    if "sparse-checkout-cone-mode: false" not in text:
        raise AssertionError(f"{name}:{job_id} does not use pattern mode")
    return block(text, "sparse-checkout", 10).split()


def git(*args: str, cwd: Path) -> str:
    done = subprocess.run(
        ["git", *args],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        cwd=cwd,
        timeout=60,
    )
    return done.stdout


def selected(patterns: list[str]) -> set[str]:
    """The tracked files a sparse checkout with these patterns puts on disk.

    Asked of git, in an empty repository that borrows this one's objects. An
    ignore file is no stand-in: there, a "!" line cannot bring back a file whose
    directory is already matched.
    """
    tree = git("rev-parse", "HEAD^{tree}", cwd=REPO).strip()
    objects = git(
        "rev-parse", "--path-format=absolute", "--git-path", "objects", cwd=REPO
    ).strip()
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        git("init", "-q", ".", cwd=repo)
        info = repo / ".git"
        (info / "objects" / "info" / "alternates").write_text(
            objects + "\n", encoding="utf-8"
        )
        (info / "info").mkdir(exist_ok=True)
        rules = "\n".join(patterns) + "\n"
        (info / "info" / "sparse-checkout").write_text(rules, encoding="utf-8")
        git("config", "core.sparseCheckout", "true", cwd=repo)
        git("read-tree", "-mu", tree, cwd=repo)
        listed = git(
            "-c", "core.quotePath=off", "ls-files", "-t", cwd=repo
        ).splitlines()
    # "S" marks a file the sparse checkout leaves out.
    return {line[2:] for line in listed if not line.startswith("S ")}


def commit_all(repo: Path, message: str) -> None:
    git("add", ".", cwd=repo)
    who = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    git(*who, "-c", "commit.gpgsign=false", "commit", "-qm", message, cwd=repo)


class DailyInputsMatchTheBuild(unittest.TestCase):
    def test_the_release_checkout_adds_only_the_named_extras(self):
        for name, job_id in SIGNING_JOB.items():
            with self.subTest(name):
                wanted = build_inputs(name) + NOT_SHIPPED[name]
                self.assertEqual(sparse_paths(name, job_id), wanted)

    def test_the_pull_request_build_reads_the_same_files(self):
        for name, (check, job_id) in PR_BUILD.items():
            with self.subTest(name):
                wanted = build_inputs(name) + NOT_SHIPPED[name]
                self.assertEqual(sparse_paths(check, job_id), wanted)

    def test_the_pull_request_build_runs_for_every_path_that_releases(self):
        for name, (check, _) in PR_BUILD.items():
            runs_for = event_paths(check, "pull_request")
            with self.subTest(name):
                wanted = [p for p in build_inputs(name) if not p.startswith("!")]
                self.assertEqual([p for p in wanted if p not in runs_for], [])

    def test_the_workflow_file_itself_is_an_input(self):
        for name in SIGNING_JOB:
            self.assertIn(f".github/workflows/{name}", build_inputs(name))

    # Expected values: what each build script opens. bind-datapath-aar.sh sources
    # companion/scripts/setup-gomobile.sh and binds travel/datapath-go/mobile, whose
    # go.mod replaces the core module with ../. build-datapath-framework.sh binds
    # the same module for iOS.
    CORE = (
        "travel/datapath-go/go.mod",
        "travel/datapath-go/mobile/mobile.go",
        "travel/datapath-go/zippie/transport.go",
        "companion/scripts/setup-gomobile.sh",
    )
    RELEASES = {
        ANDROID: (
            "companion-android/app/build.gradle.kts",
            "companion-android/app/src/main/java/app/zippie/companion/RelayService.kt",
            "companion-android/ci/build-signed-apk.sh",
            "companion-android/gradlew",
        ),
        IOS: (
            "companion/Base.xcconfig",
            "companion/ZippieCompanionTunnel/PacketTunnelProvider.swift",
            "companion/ci/asc.py",
            "companion/project.yml",
        ),
    }
    NEVER = (
        "AGENTS.md",
        "README.md",
        "companion-android/README.md",
        "companion-android/app/src/test/java/app/zippie/companion/RelayStatsTest.kt",
        "companion/README.md",
        "companion/ModelTests/Package.swift",
        "companion/scripts/test-models.sh",
        "companion/ZippieCompanionKit/Tests/ZippieCompanionKitTests/RelayVerdictTests.swift",
        "hub/hub.py",
        "travel/bond-agent/zippie/agent.py",
        "travel/datapath-go/cmd/zippie-clienthome/main.go",
        "travel/datapath-go/zippie/transport_test.go",
    )

    def test_sources_release_and_everything_else_does_not(self):
        for name, other in ((ANDROID, IOS), (IOS, ANDROID)):
            files = selected(build_inputs(name))
            yes = self.CORE + self.RELEASES[name]
            no = self.NEVER + self.RELEASES[other]
            with self.subTest(name):
                for path in yes + no:
                    self.assertTrue(
                        (REPO / path).is_file(), f"{path} moved; follow it here"
                    )
                self.assertEqual([p for p in yes if p not in files], [])
                self.assertEqual([p for p in no if p in files], [])


class DailyDelivery(unittest.TestCase):
    def test_manual_requests_bypass_history_and_lookup_errors_trigger_a_build(self):
        from release_due import due

        with (
            unittest.mock.patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"),
            unittest.mock.patch("release_due.last_delivery") as lookup,
        ):
            self.assertTrue(due(WORKFLOWS / IOS, "deliver"))
            lookup.assert_not_called()
        with (
            unittest.mock.patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"),
            unittest.mock.patch(
                "release_due.last_delivery",
                side_effect=subprocess.TimeoutExpired("gh", 20),
            ),
        ):
            self.assertTrue(due(WORKFLOWS / ANDROID, "deliver"))

    def test_only_delivered_runs_count(self):
        from release_due import last_delivery

        # Newer green checks and throwaway builds skipped the final job.
        runs = [{"id": i, "head_sha": str(i)} for i in (3, 2, 1)]

        def history(path):
            if path.endswith("/runs?branch=main&status=success&per_page=100&page=1"):
                return {"workflow_runs": runs}
            return {
                "jobs": [
                    {
                        "name": "deliver",
                        "conclusion": "success" if "/1/" in path else "skipped",
                    }
                ]
            }

        self.assertEqual(last_delivery("app.yml", "deliver", history), "1")
        self.assertIsNone(
            last_delivery("app.yml", "deliver", lambda _: {"workflow_runs": []})
        )

    def test_daily_diff_covers_both_platforms_and_retries_undelivered_changes(self):
        from release_due import changed

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git("init", "-q", cwd=repo)

            def change(path):
                file = repo / path
                file.parent.mkdir(exist_ok=True, parents=True)
                file.write_text("new")
                commit_all(repo, path)
                return git("rev-parse", "HEAD", cwd=repo).strip()

            released = change("README.md")
            change("companion/notes.md")
            change("travel/datapath-go/core_test.go")
            for name in SIGNING_JOB:
                self.assertFalse(changed(released, build_inputs(name), repo))
            change("companion/App.swift")
            self.assertTrue(changed(released, build_inputs(IOS), repo))
            self.assertFalse(changed(released, build_inputs(ANDROID), repo))
            android = change("companion-android/app/build.gradle.kts")
            self.assertTrue(changed(released, build_inputs(ANDROID), repo))
            self.assertFalse(changed(android, build_inputs(ANDROID), repo))
            latest = change("travel/datapath-go/core.go")
            for name in SIGNING_JOB:
                # Only the shared core changed after the Android commit.
                self.assertTrue(changed(android, build_inputs(name), repo))
                self.assertTrue(changed(released, build_inputs(name), repo))
                self.assertFalse(changed(latest, build_inputs(name), repo))
                self.assertTrue(changed("0" * 40, build_inputs(name), repo))


class OnlyMainReleases(unittest.TestCase):
    def test_one_daily_check_and_manual_dispatch_only(self):
        for name in SIGNING_JOB:
            on = block(code(name), "on", 0)
            with self.subTest(name):
                self.assertEqual(
                    re.findall(r"^  (\w+):", on, re.M),
                    ["schedule", "workflow_dispatch"],
                )
                self.assertRegex(
                    block(on, "schedule", 2), r"^    - cron: '[0-9]+ 9 [*] [*] [*]'\n$"
                )
                gate = job(name, "gate")
                self.assertIn("actions: read", gate)
                final = jobs(name)[-1]
                delivery = block_line(job(name, final), "name")
                self.assertIn(
                    f'python3 scripts/release_due.py .github/workflows/{name} "{delivery}"',
                    gate,
                )
                self.assertIn("steps.delivery.outputs.build", gate)
                self.assertIn(
                    "needs.gate.outputs.build == 'true'", job(name, SIGNING_JOB[name])
                )

    def test_every_job_waits_for_the_gate(self):
        for name, order in (
            (ANDROID, ["gate", "apk", "publish"]),
            (IOS, ["gate", "testflight", "distribute"]),
        ):
            with self.subTest(name):
                self.assertEqual(jobs(name), order)
                for before, job_id in itertools.pairwise(order):
                    self.assertIn(f"    needs: {before}\n", job(name, job_id))

    def run_refusal(self, name: str, job_id: str, event: str, ref: str) -> int:
        """Run the refusing step of a job, the way the runner would."""
        step = job(name, job_id).split(
            "      - name: Refuse anything that is not main\n"
        )[1]
        script = block(step.split("\n      - ")[0] + "\n", "run", 8)
        return subprocess.run(
            ["bash", "-e", "-c", script],
            env={
                "GITHUB_EVENT_NAME": event,
                "GITHUB_REF": ref,
                "PATH": "/usr/bin:/bin",
            },
            stdout=subprocess.DEVNULL,
            timeout=30,
            check=False,
        ).returncode

    def test_the_gate_and_every_job_with_a_secret_refuse_what_is_not_main(self):
        main = "refs/heads/main"
        refused = [("push", r) for r in ("refs/heads/topic", "refs/tags/main", "")]
        refused += [("workflow_dispatch", "refs/heads/topic"), ("pull_request", main)]
        refused += [
            ("pull_request", "refs/pull/1/merge"),
            ("push", main),
            ("schedule", "refs/heads/topic"),
        ]
        refused += [("workflow_run", main), ("pull_request_target", main)]
        for name, guarded in GUARDED_JOBS.items():
            for job_id in guarded:
                with self.subTest(f"{name}:{job_id}"):
                    for event in ("schedule", "workflow_dispatch"):
                        self.assertEqual(self.run_refusal(name, job_id, event, main), 0)
                    for event, ref in refused:
                        self.assertNotEqual(
                            self.run_refusal(name, job_id, event, ref), 0, ref
                        )

    def test_the_gate_and_every_job_with_a_secret_accept_exactly_the_same(self):
        events = (
            "schedule",
            "workflow_dispatch",
            "pull_request",
            "pull_request_target",
        )
        events += ("push", "workflow_run", "release", "repository_dispatch", "")
        refs = ("refs/heads/main", "refs/heads/main2", "refs/tags/main", "")
        for name, guarded in GUARDED_JOBS.items():
            for event, ref in itertools.product(events, refs):
                with self.subTest(f"{name} {event} {ref}"):
                    accepted = [
                        self.run_refusal(name, job_id, event, ref) == 0
                        for job_id in guarded
                    ]
                    expected = event in events[:2] and ref == refs[0]
                    self.assertEqual(accepted, [expected] * len(guarded))

    def test_a_job_with_a_secret_refuses_before_it_checks_anything_out(self):
        for name, guarded in GUARDED_JOBS.items():
            for job_id in guarded[1:]:
                text = job(name, job_id)
                self.assertLess(
                    text.index("Refuse anything that is not main"),
                    text.index("uses: "),
                )


class NewestWins(unittest.TestCase):
    def test_a_running_release_is_never_cancelled(self):
        for name in SIGNING_JOB:
            self.assertIn(
                "  cancel-in-progress: false\n", block(code(name), "concurrency", 0)
            )

    def test_a_throwaway_build_does_not_share_the_release_queue(self):
        group = block(code(ANDROID), "concurrency", 0)
        self.assertIn(
            "${{ inputs.keystore == 'throwaway' && '-throwaway' || '' }}", group
        )

    def test_an_old_ios_run_started_again_is_refused_once_main_has_newer_app_changes(
        self,
    ):
        step = job(IOS, "testflight").split(
            "Refuse an old release that is started again\n"
        )[1]
        self.assertTrue(step.lstrip().startswith("if: ${{ github.run_attempt > 1 }}"))
        script = block(step.split("\n      - ")[0] + "\n", "run", 8)
        for changed, refused in (("README.md", False), ("companion/App.swift", True)):
            with self.subTest(changed), tempfile.TemporaryDirectory() as tmp:
                main, runner = Path(tmp, "main"), Path(tmp, "runner")
                git("init", "-q", "-b", "main", str(main), cwd=Path(tmp))
                self.commit(main, "companion/App.swift", "one")
                git("clone", "-q", str(main), str(runner), cwd=Path(tmp))
                self.commit(main, changed, "two")
                done = subprocess.run(
                    ["bash", "-e", "-c", script],
                    cwd=runner,
                    stdout=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(done.returncode != 0, refused)

    def commit(self, repo: Path, path: str, text: str) -> None:
        (repo / path).parent.mkdir(exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
        commit_all(repo, text)


class LeastPermission(unittest.TestCase):
    def test_only_the_publishing_job_can_write(self):
        for name in SIGNING_JOB:
            self.assertEqual(
                block(code(name), "permissions", 0).split(), ["contents:", "read"]
            )
            for job_id in jobs(name):
                writes = re.findall(r"([\w-]+): write", job(name, job_id))
                wanted = (
                    ["contents", "id-token", "attestations"]
                    if job_id == "publish"
                    else []
                )
                self.assertEqual(writes, wanted, f"{name}:{job_id}")

    def test_the_job_that_can_write_has_no_signing_secret_and_no_persistent_machine(
        self,
    ):
        publish = job(ANDROID, "publish")
        self.assertNotIn("secrets.", publish)
        self.assertIn("runs-on: ubuntu-latest", publish)

    def test_a_throwaway_build_is_never_published(self):
        condition = "if: ${{ (inputs.keystore || 'release') == 'release' }}"
        self.assertIn(condition, job(ANDROID, "publish"))


class TheMacIsFreeAfterTheUpload(unittest.TestCase):
    def steps(self, job_id: str) -> list[str]:
        return job(IOS, job_id).split("\n      - ")[1:]

    def test_after_the_upload_the_mac_only_removes_the_key(self):
        self.assertIn("self-hosted", block_line(job(IOS, "testflight"), "runs-on"))
        upload, cleanup = self.steps("testflight")[-2:]
        self.assertIn("altool --upload-app", upload)
        # The key was written on this machine, so it is removed on this machine,
        # also when the upload failed.
        self.assertIn('"$HOME/.private_keys/AuthKey_', self.staged(cleanup))
        self.assertIn("if: always()", cleanup)

    def staged(self, step: str) -> str:
        return next(line for line in step.splitlines() if "rm -f" in line)

    def test_the_rest_runs_on_a_hosted_runner_with_the_api_key_alone(self):
        text = job(IOS, "distribute")
        self.assertEqual(block_line(text, "runs-on"), "ubuntu-latest")
        for command in ("asc.py distribute", "asc.py set-notes"):
            self.assertIn(command, text)
        # What a job is given: its own secrets, and those of the whole workflow.
        whole = block(code(IOS), "env", 0) + text
        self.assertEqual(
            set(re.findall(r"secrets\.(\w+)", whole)),
            {"ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"},
        )

    def test_a_step_that_installs_packages_is_not_given_the_key(self):
        steps = self.steps("distribute")
        installs = [step for step in steps if "pip install" in step]
        self.assertEqual(len(installs), 1)
        self.assertNotIn("secrets.", installs[0])
        # Nor by the job, which would give it to every step.
        self.assertNotIn("secrets.", job(IOS, "distribute").split("    steps:\n")[0])

    def run_step(self, command: str, number: str) -> tuple[int, list[str]]:
        """Run the step that holds `command`, and return what it called asc.py with."""
        step = next(s for s in self.steps("distribute") if command in s)
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp, "asc", "bin", "python")
            python.parent.mkdir(parents=True)
            python.write_text(
                '#!/bin/sh\necho "$@" >> "$RUNNER_TEMP/calls"\n', encoding="utf-8"
            )
            python.chmod(0o755)
            done = subprocess.run(
                ["bash", "-e", "-c", block(step + "\n", "run", 8)],
                cwd=REPO,
                env={
                    "BUILD_NUMBER": number,
                    "RUNNER_TEMP": tmp,
                    "PATH": "/usr/bin:/bin",
                },
                stdout=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            calls = Path(tmp, "calls")
            made = calls.read_text(encoding="utf-8") if calls.exists() else ""
        return done.returncode, made.splitlines()

    def test_it_releases_the_build_that_was_uploaded_and_no_other(self):
        self.assertIn(
            "      build_number: ${{ steps.build_number.outputs.value }}\n",
            job(IOS, "testflight"),
        )
        text = job(IOS, "distribute")
        self.assertIn(
            "      BUILD_NUMBER: ${{ needs.testflight.outputs.build_number }}\n", text
        )
        self.assertNotIn("next-build-number", text)
        self.assertEqual(
            self.run_step("asc.py distribute", "26"),
            (0, ["companion/ci/asc.py distribute 26"]),
        )
        self.assertEqual(
            self.run_step("asc.py set-notes", "26"),
            (0, ["companion/ci/asc.py set-notes 26"]),
        )

    def test_without_a_build_number_it_asks_for_nothing(self):
        # An empty number would match some other build in App Store Connect.
        for number in ("", " ", "26 27", "latest"):
            with self.subTest(number):
                status, calls = self.run_step("asc.py distribute", number)
                self.assertNotEqual(status, 0)
                self.assertEqual(calls, [])

    def test_a_failure_is_not_hidden(self):
        self.assertNotIn("continue-on-error", code(IOS))


def load_publisher():
    path = REPO / "companion-android" / "ci" / "publish-release.py"
    spec = importlib.util.spec_from_file_location("publish_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ANewDeviceSettingIsAnnounced(unittest.TestCase):
    """needs_device_settings: true stops the device side until a person has looked."""

    def setUp(self):
        self.pub = load_publisher()
        kept = unittest.mock.patch.dict("os.environ")
        kept.start()
        self.addCleanup(kept.stop)
        os.environ.pop("NEEDS_DEVICE_SETTINGS", None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        git("init", "-q", "-b", "main", ".", cwd=self.repo)
        for path in self.pub.SETTINGS_FILES:
            self.commit(path, "one")
        self.tag(516)

    def commit(self, path: str, text: str) -> str:
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text, encoding="utf-8")
        commit_all(self.repo, text)
        return git("rev-parse", "HEAD", cwd=self.repo).strip()

    def tag(self, code: int) -> None:
        git("tag", f"companion-android-{code}", cwd=self.repo)

    def needs(self, commit: str, newest: int = 516) -> bool:
        # From below the root, where the real script stands.
        folder = self.repo / "companion-android" / "app"
        return self.pub.needs_device_settings(commit, newest, folder)

    OTHER = "companion-android/app/Other.kt"

    def test_false_when_only_other_code_changed(self):
        self.assertIs(self.needs(self.commit(self.OTHER, "two")), False)

    def test_true_when_any_settings_file_changed(self):
        for number, path in enumerate(self.pub.SETTINGS_FILES, start=600):
            with self.subTest(path):
                self.tag(number)
                commit = self.commit(path, f"at {number}")
                self.assertIs(self.needs(commit, number), True)

    def test_a_change_in_a_commit_that_was_never_released_still_counts(self):
        self.commit(self.pub.SETTINGS_FILES[0], "two")
        self.assertIs(self.needs(self.commit(self.OTHER, "two")), True)

    def test_a_change_that_was_taken_back_still_counts(self):
        # The ticket asks about commits since the last release, not the net result.
        self.commit(self.pub.SETTINGS_FILES[0], "two")
        self.assertIs(self.needs(self.commit(self.pub.SETTINGS_FILES[0], "one")), True)

    def test_false_again_in_the_release_after_that(self):
        self.commit(self.pub.SETTINGS_FILES[0], "two")
        self.tag(517)
        self.assertIs(self.needs(self.commit(self.OTHER, "three"), 517), False)

    def test_a_person_can_set_it_and_not_unset_it(self):
        other = self.commit(self.OTHER, "two")
        os.environ["NEEDS_DEVICE_SETTINGS"] = "true"
        self.assertIs(self.needs(other), True)
        os.environ["NEEDS_DEVICE_SETTINGS"] = "false"
        self.assertIs(self.needs(other), False)
        settings = self.commit(self.pub.SETTINGS_FILES[0], "three")
        self.assertIs(self.needs(settings), True)

    def test_a_release_it_cannot_compare_with_is_an_error_and_not_a_no(self):
        head = git("rev-parse", "HEAD", cwd=self.repo).strip()
        with self.assertRaises(subprocess.CalledProcessError):
            self.needs(head, 999)

    def test_the_list_names_real_files_and_every_reader_of_the_restrictions(self):
        for path in self.pub.SETTINGS_FILES:
            self.assertTrue((REPO / path).is_file(), f"{path} moved; follow it there")
        sources = REPO / "companion-android" / "app" / "src" / "main"
        for source in sources.rglob("*.kt"):
            if "applicationRestrictions" in source.read_text(encoding="utf-8"):
                self.assertIn(str(source.relative_to(REPO)), self.pub.SETTINGS_FILES)

    def read(self, code: int, changes, **words) -> list[int]:
        entry = {"why": "why", "second_reader": "seat", **words}
        entry["changes"] = [{"commit": c, "file": f} for c, f in changes]
        path = self.repo / "read.json"
        path.write_text(json.dumps({str(code): entry}), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            return self.pub.settings_read(self.repo, path)

    def test_a_release_that_was_read_in_full_is_named(self):
        one, two = self.pub.SETTINGS_FILES[:2]
        changes = [(self.commit(one, "two"), one), (self.commit(two, "two"), two)]
        self.commit(self.OTHER, "two")
        self.tag(641)
        self.assertEqual(self.read(641, changes), [641])

    def test_an_entry_that_leaves_something_out_does_not_count(self):
        one, two = self.pub.SETTINGS_FILES[:2]
        first, second = self.commit(one, "two"), self.commit(two, "two")
        self.tag(641)
        whole = [(first, one), (second, two)]
        for why, changes in {
            "a file": [(first, one)],
            "the right file": [(first, one), (second, one)],
            "the full commit": [(first, one), (second[:9], two)],
            "everything": [],
        }.items():
            with self.subTest(why):
                self.assertEqual(self.read(641, changes), [])
        for word in ("why", "second_reader"):
            with self.subTest(word):
                self.assertEqual(self.read(641, whole, **{word: " "}), [])

    def test_a_version_that_is_not_out_does_not_count(self):
        path = self.pub.SETTINGS_FILES[0]
        self.assertEqual(self.read(641, [(self.commit(path, "two"), path)]), [])

    def test_a_release_with_nothing_to_read_does_not_count(self):
        # It said True because a person set it so. That stays.
        self.commit(self.OTHER, "two")
        self.tag(641)
        self.assertEqual(self.read(641, []), [])

    def test_what_was_read_does_not_answer_for_the_next_build(self):
        path = self.pub.SETTINGS_FILES[0]
        changes = [(self.commit(path, "two"), path)]
        self.tag(641)
        self.assertEqual(self.read(641, changes), [641])
        self.assertIs(self.needs(self.commit(path, "three"), 641), True)

    def ahead(self, commit: str, changes, key: str = "next", **words) -> bool:
        """Whether a build of `commit` is marked, with `changes` read ahead of it."""
        entry = {"why": "why", "second_reader": "seat", **words}
        entry["changes"] = [{"commit": c, "file": f} for c, f in changes]
        path = self.repo / "read.json"
        path.write_text(json.dumps({key: entry}), encoding="utf-8")
        return self.pub.needs_device_settings(commit, 516, self.repo, path)

    def test_a_change_that_was_read_before_the_release_does_not_mark_it(self):
        one, two = self.pub.SETTINGS_FILES[:2]
        changes = [(self.commit(one, "two"), one), (self.commit(two, "two"), two)]
        head = self.commit(self.OTHER, "two")
        self.assertIs(self.ahead(head, []), True)
        self.assertIs(self.ahead(head, changes), False)

    def test_a_change_nobody_read_still_marks_the_release(self):
        one, two = self.pub.SETTINGS_FILES[:2]
        first, second = self.commit(one, "two"), self.commit(two, "two")
        whole = [(first, one), (second, two)]
        for why, changes in {
            "a commit": [(first, one)],
            "the right file": [(first, one), (second, one)],
            "the full commit": [(first, one), (second[:9], two)],
        }.items():
            with self.subTest(why):
                self.assertIs(self.ahead(second, changes), True)
        for word in ("why", "second_reader"):
            with self.subTest(word):
                self.assertIs(self.ahead(second, whole, **{word: " "}), True)
        with self.subTest("a later change of the same file"):
            self.assertIs(self.ahead(self.commit(one, "three"), whole), True)
        with self.subTest("the entry of a past release"):
            self.assertIs(self.ahead(second, whole, key="516"), True)

    def test_a_person_marks_a_release_whatever_was_read(self):
        path = self.pub.SETTINGS_FILES[0]
        commit = self.commit(path, "two")
        os.environ["NEEDS_DEVICE_SETTINGS"] = "true"
        self.assertIs(self.ahead(commit, [(commit, path)]), True)

    def test_what_was_read_ahead_is_not_named_as_a_past_release(self):
        path = self.pub.SETTINGS_FILES[0]
        commit = self.commit(path, "two")
        self.ahead(commit, [(commit, path)])
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(
                self.pub.settings_read(self.repo, self.repo / "read.json"), []
            )
        self.assertEqual(said.getvalue(), "")

    def test_the_list_in_the_repository_is_whole(self):
        held = json.loads(self.pub.SETTINGS_READ.read_text(encoding="utf-8"))
        for version, entry in held.items():
            with self.subTest(version):
                self.assertRegex(version, r"\A([1-9][0-9]*|next)\Z")
                self.assertTrue(entry["why"].strip() and entry["second_reader"].strip())
                self.assertTrue(entry["changes"])
                for one in entry["changes"]:
                    self.assertRegex(one["commit"], r"\A[0-9a-f]{40}\Z")
                    self.assertIn(one["file"], self.pub.SETTINGS_FILES)

    def test_the_record_carries_the_list(self):
        apk = self.repo / "dist" / "a.apk"
        apk.parent.mkdir()
        apk.write_bytes(b"apk")
        facts = dict.fromkeys(
            ("package", "versionCode", "versionName", "signerSha256"), 1
        )
        fakes = {
            "newest_release": lambda: 641,
            "read_facts": lambda _: facts,
            "judge": lambda *_: None,
            "needs_device_settings": lambda *_: False,
            "settings_read": lambda *_: [641],
        }
        os.environ["GITHUB_SHA"] = "c" * 40
        with (
            unittest.mock.patch.multiple(self.pub, **fakes),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.pub.check(apk.parent)
        record = json.loads((apk.parent / "a.apk.json").read_text(encoding="ascii"))
        self.assertEqual(record["settings_read"], [641])

    def test_the_attestation_covers_the_file_that_says_so(self):
        attest = job(ANDROID, "publish").split("actions/attest-build-provenance@")[1]
        subjects = block(attest, "subject-path", 10).split("\n")
        wanted = ["apk", "record"]
        named = [
            f"            ${{{{ steps.check.outputs.{name} }}}}" for name in wanted
        ]
        self.assertEqual(subjects[:2], named)


class ThePublisherTrustsNothingItIsTold(unittest.TestCase):
    commit = "7c98573c1dc96e9b888e28fce552f8b6a9c74858"
    signer = "a" * 64
    sha = "b" * 64

    def setUp(self):
        self.pub = load_publisher()
        self.facts = {
            "package": "app.zippie.companion",
            "versionCode": 516,
            "versionName": "0.1.0-516-7c98573",
            "signerSha256": self.signer,
        }

    def judge(self, sha=sha, built=sha, **changed):
        self.pub.judge({**self.facts, **changed}, sha, built, self.commit, self.signer)

    def test_this_commits_release_build_is_accepted(self):
        self.judge()

    def test_anything_else_is_refused(self):
        cases = {
            "another file": {"sha": "c" * 64},
            "no digest from the signing job": {"built": ""},
            "another package": {"package": "app.example"},
            "a throwaway signer": {"signerSha256": "d" * 64},
            "a second signer": {"extraSigners": "d" * 64},
            "another commit": {"versionName": "0.1.0-516-0000000"},
            "a throwaway name": {"versionName": "0.1.0-516-7c98573-TESTKEY"},
            "a name that disagrees with the code": {"versionCode": 517},
        }
        for why, changed in cases.items():
            with self.subTest(why), self.assertRaises(self.pub.Refused):
                self.judge(**changed)

    def test_the_pinned_signer_is_read_from_the_build_script(self):
        self.assertRegex(self.pub.pinned_signer(), r"^[0-9a-f]{64}$")

    def publish(self, tags: str, bundle: str = "{}") -> list:
        calls = []

        def gh(*args):
            calls.append(args)
            return tags if args[0] == "api" else ""

        self.pub.gh = gh
        kept = unittest.mock.patch.dict("os.environ")
        with tempfile.TemporaryDirectory() as tmp, kept:
            made = Path(tmp, "attestation.json")
            made.write_text(bundle, encoding="ascii")
            os.environ["GITHUB_REPOSITORY"] = "example/app"
            os.environ["ATTESTATION_BUNDLE"] = str(made)
            record = {
                **self.facts,
                "file": "a.apk",
                "sha256": self.sha,
                "commit": self.commit,
            }
            Path(tmp, "a.apk.json").write_text(json.dumps(record), encoding="ascii")
            self.pub.publish(Path(tmp))
        return calls

    def test_a_higher_version_is_published_with_its_four_files(self):
        create = self.publish("companion-android-515\nsome-other-tag-900\n")[-1]
        self.assertEqual(create[:3], ("release", "create", "companion-android-516"))
        self.assertEqual(create[create.index("--target") + 1], self.commit)
        files = [Path(a).name for a in create[-4:]]
        # The names the device side's fetch job looks for.
        wanted = ["a.apk", "a.apk.sha256", "a.apk.json", "a.apk.sigstore.json"]
        self.assertEqual(files, wanted)

    def test_a_release_without_its_attestation_is_refused(self):
        with self.assertRaises(self.pub.Refused):
            self.publish("", bundle="")

    def test_the_publish_step_is_given_the_attestation_that_was_just_made(self):
        attest = job(ANDROID, "publish").split("actions/attest-build-provenance@")[1]
        self.assertIn("        id: attest\n", attest)
        passed_on = "ATTESTATION_BUNDLE: ${{ steps.attest.outputs.bundle-path }}"
        self.assertIn(passed_on, attest)

    def test_the_same_or_an_older_version_is_refused(self):
        for tags in (
            "companion-android-516\n",
            "companion-android-515\ncompanion-android-600\n",
        ):
            with self.subTest(tags), self.assertRaises(self.pub.Refused):
                self.publish(tags)


if __name__ == "__main__":
    unittest.main()
