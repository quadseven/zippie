import contextlib
import io
import json
import os
import unittest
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
