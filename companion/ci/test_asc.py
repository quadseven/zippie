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
    """What the testers' devices run, and what must never reach a public log."""

    now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
    private = ("Someone", "someone@example.com", "iPhone99,9", "Private iPhone")

    def person(self, *versions, state="INSTALLED"):
        # More than the call asks for, as if the server ignored the field list.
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

    def run_command(self, testers, builds=(("25", "2026-12-20T10:00:00-08:00"),)):
        """The exit message (None for success), and everything that was printed."""
        listed = [
            {"attributes": {"version": v, "uploadedDate": at}} for v, at in builds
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
        failed, printed = self.run_command([self.person("25")])
        self.assertIsNone(failed)
        self.assertIn("testers INSTALLED: 1", printed)
        self.assertIn("build 25: installed on 1 device(s)", printed)
        self.assertIn("build 25 is the newest one that is due", printed)

    def test_a_phone_behind_a_build_that_is_a_day_old_fails(self):
        failed, printed = self.run_command([self.person("24"), self.person("25")])
        self.assertIn("1 device(s) behind build 25", failed)
        self.assertIn("build 24: installed on 1 device(s)", printed)

    def test_a_build_is_due_exactly_a_day_after_its_upload(self):
        for uploaded, due in (
            ("2026-12-21T16:00:00+00:00", True),
            ("2026-12-21T16:00:01+00:00", False),
        ):
            with self.subTest(uploaded):
                builds = (("26", uploaded), ("25", "2026-12-01T00:00:00+00:00"))
                failed, _ = self.run_command([self.person("25")], builds)
                self.assertEqual(failed is not None, due)

    def test_no_device_is_a_failure_and_not_a_pass(self):
        failed, printed = self.run_command([self.person(state="ACCEPTED")])
        self.assertIn("no device reports a build", failed)
        self.assertIn("testers ACCEPTED: 1", printed)

    def test_a_value_that_is_not_a_build_number_is_counted_and_not_printed(self):
        failed, printed = self.run_command(
            [self.person("25", "Private iPhone", state="Someone")]
        )
        self.assertIn("1 device(s) unreadable", failed)
        self.assertIn("testers UNKNOWN: 1", printed)

    def test_devices_of_another_shape_are_unreadable_and_not_a_crash(self):
        for shape in (
            {"model": "Private iPhone"},
            "Private iPhone",
            ["Private iPhone"],
        ):
            with self.subTest(type(shape).__name__):
                odd = self.person("25")
                odd["attributes"]["appDevices"] = shape
                failed, _ = self.run_command([self.person("25"), odd])
                self.assertIn("1 device(s) unreadable", failed)

    def test_only_the_state_and_the_devices_are_asked_for(self):
        self.run_command([self.person("25")])
        params = self.sent.call_args_list[0].kwargs["params"]
        self.assertEqual(params["fields[betaTesters]"], "state,appDevices")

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
