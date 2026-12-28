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

    The answers here hold the shape Apple really sends, read 2026-12-28 from
    13 red runs of the watch: the testers carry their devices only as
    relationship references, and the build numbers live in the included
    documents. The old fixtures held full device objects inside the tester's
    attributes, a shape the server never sends, so every offline test passed
    while the watch had never once been green.
    """

    now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
    private = ("Someone", "someone@example.com", "iPhone99,9", "Private iPhone")

    def setUp(self):
        self._devices = 0

    def one_tester(self, *versions, state="INSTALLED"):
        """One tester in Apple's shape. The state sits in the attributes (the
        server may still send more than the call asks for, and it must never
        print); each device is one reference here and one included document
        carrying the build number and a model the log must never show."""
        refs, docs = [], []
        for v in versions:
            n = self._devices
            self._devices += 1
            refs.append({"type": "appDevices", "id": f"dev-{n}"})
            docs.append(
                {
                    "type": "appDevices",
                    "id": f"dev-{n}",
                    "attributes": {"appBuildVersion": v, "model": "Private iPhone"},
                }
            )
        return {
            "type": "betaTesters",
            "id": f"tester-{state}-{self._devices}",
            "attributes": {
                "firstName": "Someone",
                "email": "someone@example.com",
                "state": state,
            },
            "relationships": {"appDevices": {"data": refs}},
        }, docs

    def answer(self, body, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    def run_command(self, testers, builds=(("25", "2026-12-20T10:00:00-08:00"),)):
        """The exit message (None for success), and everything that was printed."""
        data, included = [], []
        for tester_data, tester_devices in testers:
            data.append(tester_data)
            included.extend(tester_devices)
        listed = [
            {"attributes": {"version": v, "uploadedDate": at}} for v, at in builds
        ]
        answers = [
            self.answer({"data": data, "included": included}),
            self.answer({"data": listed}),
        ]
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
        self.assertNotIn("Private iPhone", printed)

    def test_a_phone_behind_a_build_that_is_a_day_old_fails(self):
        failed, printed = self.run_command(
            [self.one_tester("24"), self.one_tester("25")]
        )
        self.assertIn("1 device(s) behind build 25", failed)
        self.assertIn("build 24: installed on 1 device(s)", printed)

    def test_two_testers_can_run_the_same_build(self):
        # Separate devices, one build: the reference ids must not collide.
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

    def test_a_value_that_is_not_a_build_number_is_counted_and_not_printed(self):
        failed, printed = self.run_command(
            [self.one_tester("25"), self.one_tester("Private iPhone", state="Someone")]
        )
        self.assertIn("1 device(s) unreadable", failed)
        self.assertIn("testers UNKNOWN: 1", printed)
        self.assertIn("build 25: installed on 1 device(s)", printed)

    def test_devices_of_another_shape_are_unreadable_and_not_a_crash(self):
        # Three references the server answered badly for: a document without a
        # build, a document whose attributes are gone, and no document at all.
        # A bare string in the included list must not crash the reader either.
        tester, included = self.one_tester("25")
        tester["relationships"]["appDevices"]["data"] += [
            {"type": "appDevices", "id": "j1"},
            {"type": "appDevices", "id": "j2"},
            {"type": "appDevices", "id": "j3"},
        ]
        included += [
            {"type": "appDevices", "id": "j1", "attributes": None},
            {
                "type": "appDevices",
                "id": "j2",
                "attributes": {"model": "Private iPhone"},
            },
            "Private iPhone",
        ]
        failed, printed = self.run_command([(tester, included)])
        self.assertIn("3 device(s) unreadable", failed)
        self.assertIn("build 25: installed on 1 device(s)", printed)
        self.assertNotIn("Private iPhone", printed)

    def test_a_document_of_another_type_is_ignored(self):
        tester, included = self.one_tester("25")
        included.append(
            {
                "type": "builds",
                "id": "b1",
                "attributes": {"appBuildVersion": "26"},
            }
        )
        failed, printed = self.run_command([(tester, included)])
        self.assertIsNone(failed)
        self.assertIn("build 25: installed on 1 device(s)", printed)
        self.assertNotIn("build 26", printed)

    def test_only_the_state_and_the_devices_are_asked_for(self):
        self.run_command([self.one_tester("25")])
        params = self.sent.call_args_list[0].kwargs["params"]
        self.assertEqual(params["fields[betaTesters]"], "state")
        self.assertEqual(params["include"], "appDevices")
        self.assertEqual(params["fields[appDevices]"], "appBuildVersion")

    def test_the_form_of_the_build_value_is_printed_masked(self):
        # The proof the lead asked for: one line naming the SHAPE of what
        # Apple sends, a digit shown as 9 and a letter as a, so the real
        # answer can speak from the log without a value or a name in it.
        failed, printed = self.run_command(
            [self.one_tester("25"), self.one_tester("1.2x")]
        )
        self.assertIn(
            "form of the appBuildVersion Apple sends: 9.9a x1, 99 x1", printed
        )
        self.assertNotIn("1.2x", printed)

    def test_the_form_line_says_when_apple_sent_no_value_at_all(self):
        # A device document without an appBuildVersion: the form line must
        # say so out loud instead of keeping an empty answer quiet.
        tester, included = self.one_tester("25")
        for doc in included:
            doc["attributes"] = {"model": "Private iPhone"}
        failed, printed = self.run_command([(tester, included)])
        self.assertIn("no device reports a build", failed)
        self.assertIn("form of the appBuildVersion Apple sends: none was sent", printed)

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
