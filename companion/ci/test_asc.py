import contextlib
import io
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import asc
import requests


class AppStoreConnectErrorsTest(unittest.TestCase):
    def test_json_403_reports_error_without_credentials_and_raises(self):
        token = ".".join(("synthetic", "jwt", "marker"))
        signing_line = "synthetic signing key material"
        response = requests.Response()
        response.status_code = 403
        response._content = json.dumps(
            {
                "errors": [
                    {
                        "code": "FORBIDDEN_ERROR",
                        "title": "Access denied",
                        "detail": f"Builds require a different role. Bearer {token} {signing_line}",
                    },
                    {
                        "code": "SECOND_ERROR",
                        "title": "Another title",
                        "detail": "Another detail",
                    },
                ]
            }
        ).encode()

        for method, path in (
            ("GET", "/v1/builds"),
            ("POST", "/v1/betaBuildLocalizations"),
            ("PATCH", "/v1/betaBuildLocalizations/localization-id"),
        ):
            lookup = requests.Response()
            lookup.status_code = 200
            localizations = [
                {"id": "localization-id", "attributes": {"locale": asc.NOTES_LOCALE}}
            ]
            lookup._content = json.dumps(
                {"data": localizations if method == "PATCH" else []}
            ).encode()
            with self.subTest(method=method):
                with (
                    patch.object(asc, "_token", return_value=token),
                    patch.dict(
                        os.environ,
                        {"ASC_KEY_P8": signing_line, "TESTFLIGHT_NOTES": "Sample"},
                    ),
                    patch.object(asc, "_find_build", return_value="build-id"),
                    patch.object(
                        asc.requests,
                        "request",
                        side_effect=[response]
                        if method == "GET"
                        else [lookup, response],
                    ),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                    self.assertRaises(requests.HTTPError) as raised,
                ):
                    if method == "GET":
                        asc.next_build_number()
                    else:
                        asc.set_notes("1")

                self.assertIs(raised.exception.response, response)
                output = stderr.getvalue()
                for field in (
                    f"HTTP 403 {method} {path}",
                    "FORBIDDEN_ERROR",
                    "Access denied",
                    "Builds require a different role.",
                    "SECOND_ERROR",
                    "Another title",
                    "Another detail",
                ):
                    self.assertIn(field, output)
                self.assertNotIn("Authorization", output)
                self.assertNotIn("Bearer", output)
                self.assertNotIn(token, output)
                self.assertNotIn(signing_line, output)

    def test_non_json_preview_redacts_before_truncating(self):
        token = ".".join(("synthetic", "jwt", "marker"))
        response = requests.Response()
        response.status_code = 502
        response._content = f"{'x' * 490}{token}outside the preview".encode()

        with (
            patch.object(asc, "_token", return_value=token),
            patch.object(asc.requests, "request", return_value=response),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(requests.HTTPError),
        ):
            asc.next_build_number()

        self.assertEqual(
            stderr.getvalue().splitlines(),
            [
                "App Store Connect HTTP 502 GET /v1/builds",
                f"  body={'x' * 490}[redacted]",
            ],
        )

    def test_releasing_a_build_again_changes_nothing(self):
        """A failed release job is started again, and Apple may be done by then."""
        with (
            patch.object(asc, "_find_build", return_value="build-id"),
            patch.object(
                asc,
                "_get",
                return_value={"data": {"attributes": {"processingState": "VALID"}}},
            ),
            patch.object(asc, "internal_build_state", return_value="IN_BETA_TESTING"),
            patch.object(asc, "_request") as sent,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            asc.distribute("1")
        sent.assert_not_called()
        self.assertIn("already released", stdout.getvalue())

    def test_distribution_422_still_verifies_release(self):
        refused = requests.Response()
        refused.status_code = 422
        refused._content = b"Cannot add internal group to a build"

        with (
            patch.object(asc, "_token", return_value="synthetic-token"),
            patch.object(asc, "_find_build", return_value="build-id"),
            patch.object(
                asc,
                "_get",
                return_value={"data": {"attributes": {"processingState": "VALID"}}},
            ),
            patch.object(
                asc,
                "internal_build_state",
                side_effect=["READY_FOR_BETA_TESTING", "IN_BETA_TESTING"],
            ),
            patch.object(asc.requests, "request", return_value=refused),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            asc.distribute("1")

        self.assertIn("HTTP 422 POST /v1/betaGroups/", stderr.getvalue())
        self.assertIn(
            "build 1 confirmed released to internal testers", stdout.getvalue()
        )


class InstalledBuildsTest(unittest.TestCase):
    """What the testers' devices run, and what must never reach a public log.

    The devices ride in the tester's attributes: the red run of 07:01:53Z
    found four there and could not read one of them, so the form of the
    values the server sends is unknown until the watch prints it. Each
    unreadable device must leave one masked line - the shape of its
    appBuildVersion (digits as 9, letters as a, cut at 20 signs) or
    "missing", beside its key names. The private words below may ride in
    the answer unasked; none of them may print.
    """

    now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
    private = ("Someone", "someone@example.com", "iPhone99,9", "Private iPhone")

    def one_tester(self, *versions, state="INSTALLED"):
        """One tester in Apple's shape: the devices ride in the tester's
        attributes, as the red run showed. More may ride than the call asks
        for - a name, an address, a model - and none of it may ever print."""
        devices = [
            {"model": "iPhone99,9", "platform": "IOS", "appBuildVersion": v}
            for v in versions
        ]
        return {
            "attributes": {
                "firstName": "Someone",
                "email": "someone@example.com",
                "state": state,
                "appDevices": devices,
            }
        }

    def answer(self, body, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    # Two builds the store lists: 24 is expired there and still a build.
    listed = (
        ("25", "2026-12-20T10:00:00-08:00"),
        ("24", "2026-12-01T00:00:00+00:00", "VALID", True),
    )

    def run_command(self, testers, builds=listed):
        """The exit message (None for success), and everything that was printed."""
        names = ("version", "uploadedDate", "processingState", "expired")
        usual = ("", "", "VALID", False)
        listed = [
            {"attributes": dict(zip(names, (*b, *usual[len(b) :]), strict=True))}
            for b in builds
        ]
        answers = [self.answer({"data": testers}), self.answer({"data": listed})]
        failed = None
        with (
            patch.object(asc, "_token", return_value="synthetic-token"),
            patch.object(asc.requests, "request", side_effect=answers) as sent,
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            try:
                asc.installed_builds(self.now)
            except SystemExit as stop:
                failed = str(stop.code)
        self.sent = sent
        printed = out.getvalue() + err.getvalue() + (failed or "")
        for word in self.private:
            self.assertNotIn(word, printed)
        return failed, printed

    def test_a_phone_on_the_newest_due_build_passes(self):
        failed, printed = self.run_command([self.one_tester("25")])
        self.assertIsNone(failed)
        self.assertIn("testers INSTALLED: 1", printed)
        self.assertIn("build 25: installed on 1 device(s)", printed)
        self.assertIn("build 25 is the newest one that is due", printed)

    def test_the_version_before_the_build_is_read_past(self):
        # The form all four devices sent on 2026-12-28: version (build).
        failed, printed = self.run_command(
            [self.one_tester("1.2.3 (25)", "1.2.3 (24)", "30.0 (25)")]
        )
        self.assertIn("1 device(s) behind build 25, 0 device(s) unreadable", failed)
        self.assertIn("build 25: installed on 2 device(s)", printed)
        self.assertIn("build 24: installed on 1 device(s)", printed)

    def test_a_number_the_store_does_not_list_is_unread_and_not_shown(self):
        failed, printed = self.run_command([self.one_tester("25", "1.2.3 (77)")])
        self.assertIn("0 device(s) behind build 25, 1 device(s) unreadable", failed)
        self.assertIn("build not in the store: 1 device(s)", printed)
        self.assertNotIn("77", printed)

        failed, _ = self.run_command([self.one_tester("77")])
        self.assertIn("no device reports a build", failed)

    def test_a_build_that_is_expired_or_not_ready_is_never_due(self):
        old = "2026-12-01T00:00:00+00:00"
        more = (("26", old, "VALID", True), ("27", old, "PROCESSING"))
        failed, printed = self.run_command(
            [self.one_tester("25")], (*self.listed, *more)
        )
        self.assertIsNone(failed)
        self.assertIn("build 25 is the newest one that is due", printed)

    def test_an_old_build_with_another_kind_of_number_is_left_out(self):
        more = (("1.0.3", "2026-12-01T00:00:00+00:00"),)
        failed, _ = self.run_command([self.one_tester("25")], (*self.listed, *more))
        self.assertIsNone(failed)

    def test_a_form_that_only_looks_like_it_stays_unread(self):
        for value in (
            "1.2.3",
            "(25)",
            "1.2.3 (25",
            "1.2.3 (2a)",
            "1.2.3 (25) x",
            "x (25)",
            "1.2.3 ()",
            "1.2.3 (25)\n",
        ):
            with self.subTest(value):
                failed, _ = self.run_command([self.one_tester("25", value)])
                self.assertIn("1 device(s) unreadable", failed)

    def test_a_phone_behind_a_build_that_is_a_day_old_fails(self):
        failed, printed = self.run_command(
            [self.one_tester("24"), self.one_tester("25")]
        )
        self.assertIn("1 device(s) behind build 25", failed)
        self.assertIn("build 24: installed on 1 device(s)", printed)

    def test_two_testers_can_run_the_same_build(self):
        # Separate testers, one build: both devices must count.
        failed, printed = self.run_command(
            [self.one_tester("25"), self.one_tester("25")]
        )
        self.assertIsNone(failed)
        self.assertIn("build 25: installed on 2 device(s)", printed)

    def test_a_build_is_due_exactly_a_day_after_its_upload(self):
        for uploaded, due in (
            ("2026-12-21T16:00:00+00:00", True),
            ("2026-12-21T16:00:01+00:00", False),
        ):
            with self.subTest(uploaded):
                builds = (("26", uploaded), ("25", "2026-12-01T00:00:00+00:00"))
                failed, _ = self.run_command([self.one_tester("25")], builds)
                self.assertEqual(failed is not None, due)

    def test_no_device_is_a_failure_and_not_a_pass(self):
        failed, printed = self.run_command([self.one_tester(state="ACCEPTED")])
        self.assertIn("no device reports a build", failed)
        self.assertIn("testers ACCEPTED: 1", printed)

    def test_an_unreadable_device_leaves_its_masked_form_and_key_names(self):
        # The lead's proof: one line per unreadable device naming the SHAPE of
        # what the server sent, a digit as 9 and a letter as a, with the
        # device's key names, so the real answer speaks from the log without a
        # value, a name, or an address in it.
        failed, printed = self.run_command(
            [self.one_tester("25"), self.one_tester("1.2x")]
        )
        self.assertIn("1 device(s) unreadable", failed)
        self.assertIn("appBuildVersion form 9.9a", printed)
        self.assertIn("keys appBuildVersion,model,platform", printed)
        self.assertNotIn("1.2x", printed)

    def test_a_key_name_that_looks_like_a_device_number_does_not_show(self):
        # The log is public and nobody knows what the server sends as key
        # names: only plain letter names show, one to thirty of them, and any
        # other key only as a count - never the name itself.
        tester = self.one_tester()
        tester["attributes"]["appDevices"] = [
            {"model": "iPhone99,9", "4015293011": "Private iPhone"}
        ]
        failed, printed = self.run_command([tester])
        self.assertIn("no device reports a build", failed)
        self.assertIn("keys model,other keys: 1", printed)
        self.assertNotIn("4015293011", printed)

    def test_a_device_without_a_value_says_missing(self):
        # A device document without an appBuildVersion says so out loud, with
        # whatever keys it did carry, instead of staying quiet.
        tester = self.one_tester()
        tester["attributes"]["appDevices"] = [{"model": "Private iPhone"}]
        failed, printed = self.run_command([tester])
        self.assertIn("no device reports a build", failed)
        self.assertIn("build unreadable: 1 device(s)", printed)
        self.assertIn("appBuildVersion form missing", printed)
        self.assertIn("keys model", printed)

    def test_a_long_form_is_cut_at_twenty_signs(self):
        # Thirty digits: unreadable by the build-number rule, and its masked
        # form stops at twenty signs so no log line can grow without bound.
        tester = self.one_tester("9" * 30)
        failed, printed = self.run_command([tester])
        self.assertIn("build unreadable: 1 device(s)", printed)
        self.assertIn("9" * 20, printed)
        self.assertNotIn("9" * 21, printed)

    def test_a_value_that_is_not_a_build_number_is_counted_and_not_printed(self):
        failed, printed = self.run_command(
            [self.one_tester("25", "Private iPhone", state="Someone")]
        )
        self.assertIn("1 device(s) unreadable", failed)
        self.assertIn("testers UNKNOWN: 1", printed)
        self.assertIn("build 25: installed on 1 device(s)", printed)

    def test_devices_of_another_shape_are_unreadable_and_not_a_crash(self):
        # Three shapes the server should not send for appDevices: a bare
        # device object, a bare string, and a list holding a string. None of
        # them may crash the reader, and each leaves its evidence line.
        for shape in (
            {"model": "Private iPhone"},
            "Private iPhone",
            ["Private iPhone"],
        ):
            with self.subTest(type(shape).__name__):
                odd = self.one_tester("25")
                odd["attributes"]["appDevices"] = shape
                failed, printed = self.run_command([self.one_tester("25"), odd])
                self.assertIn("1 device(s) unreadable", failed)
                self.assertIn("appBuildVersion form missing", printed)

    def test_only_the_state_and_the_devices_are_asked_for(self):
        self.run_command([self.one_tester("25")])
        params = self.sent.call_args_list[0].kwargs["params"]
        self.assertEqual(params["fields[betaTesters]"], "state,appDevices")
        self.assertNotIn("include", params)
        self.assertNotIn("fields[appDevices]", params)

    def test_a_refused_call_prints_nothing_the_server_said(self):
        said = {
            "errors": [
                {"code": "Someone", "title": "Someone", "detail": "someone@example.com"}
            ]
        }
        with (
            patch.object(asc, "_token", return_value="synthetic-token"),
            patch.object(asc.requests, "request", return_value=self.answer(said, 403)),
            contextlib.redirect_stderr(io.StringIO()) as err,
            self.assertRaises(requests.HTTPError) as raised,
        ):
            asc.installed_builds(self.now)
        self.assertEqual(
            err.getvalue(), "App Store Connect HTTP 403 GET /v1/betaTesters\n"
        )
        self.assertIsNone(raised.exception.response)
        self.assertNotIn("omeone", str(raised.exception))
