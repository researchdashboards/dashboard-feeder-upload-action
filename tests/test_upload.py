import contextlib
import copy
import gzip
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request, build_opener
from urllib.response import addinfourl

import upload_dashboard_file as action

BASE = "https://feeder.test"
PROJECT = "11111111-1111-4111-8111-111111111111"
FILE = "22222222-2222-4222-8222-222222222222"
UPDATE = "33333333-3333-4333-8333-333333333333"
STORAGE = "https://synthetic.compat.objectstorage.sa-saopaulo-1.oci.customer-oci.com/bucket/key?signature=hidden"
API_PATH = f"/api/projects/{PROJECT}/files/uploads"


class Response(io.BytesIO):
    def __init__(self, body=b"{}", headers=None, status=200):
        super().__init__(body)
        self.headers = headers or {}
        self.status = status


class UploadTests(unittest.TestCase):
    def test_only_https_origins_and_oci_storage_urls_are_accepted(self):
        for url in ["http://feeder.test", "https://user:password@feeder.test", "https://feeder.test/path",
                    "https://feeder.test?secret=hidden", "https://feeder.test/#x", "https://feeder.test:444",
                    "https://127.0.0.1", "https://[::1]", "https://a.local", "https://feeder.test\n"]:
            with self.subTest(url=url), self.assertRaises(action.UploadActionError):
                action.validate_https_url(url)
        self.assertEqual(action.validate_https_url(BASE + "/"), BASE)
        self.assertEqual(action.validate_https_url(STORAGE, storage=True), STORAGE)
        for url in ["file:///etc/passwd", "http://169.254.169.254/latest", "https://attacker.test/file",
                    STORAGE.replace(".com/", ".com.attacker.test/"), STORAGE.replace("https://", "https://secret@"),
                    STORAGE + "#fragment"]:
            with self.subTest(url=url), self.assertRaises(action.UploadActionError):
                action.storage_put(url, b"{}", {"content-type": "application/json"})

    def test_real_opener_refuses_all_redirects_without_forwarding_credentials(self):
        for status in [301, 302, 303, 307, 308]:
            seen = []
            class FakeHTTPS(HTTPSHandler):
                def https_open(self, request):
                    seen.append(request)
                    response = addinfourl(io.BytesIO(), {"Location": "https://attacker.test/collect"}, request.full_url, status)
                    response.msg = "Redirect"
                    return response
            opener = build_opener(action.NoRedirect(), FakeHTTPS())
            request = Request(BASE + API_PATH, data=b"{}", headers={"Authorization": "Bearer synthetic-key"})
            with self.subTest(status=status), self.assertRaises(HTTPError):
                opener.open(request)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0].get_header("Authorization"), "Bearer synthetic-key")

    def test_tls_verification_uses_default_trusted_context(self):
        with patch.object(action, "build_opener") as build, patch.object(action.ssl, "create_default_context") as context:
            action.open_request(Request(BASE), 5)
        context.assert_called_once_with()
        self.assertTrue(any(isinstance(handler, action.NoRedirect) for handler in build.call_args.args))

    def test_metadata_reads_are_bounded_with_or_without_content_length(self):
        for response in [Response(b"x" * (action.MAX_RESPONSE_BYTES + 1)),
                         Response(headers={"Content-Length": str(action.MAX_RESPONSE_BYTES + 1)}),
                         Response(headers={"Content-Length": "invalid"}),
                         Response(headers={"Content-Encoding": "gzip"})]:
            with self.subTest(headers=response.headers), self.assertRaises(action.UploadActionError):
                action.read_bounded(response, time.monotonic() + 10)
        with self.assertRaises(action.UploadActionError):
            action.read_bounded(Response(), time.monotonic() - 1)

    def test_api_rejects_invalid_metadata_and_never_logs_remote_errors(self):
        for raw in [b"null", b"[]", b"not-json", b"\xff"]:
            with patch.object(action, "open_request", return_value=Response(raw)), self.assertRaises(action.UploadActionError):
                action.api_post(BASE, API_PATH, "synthetic")
        body = io.BytesIO(b"secret-key\n::warning::forged")
        error = HTTPError(BASE + "?secret=hidden", 400, "secret-key", {}, body)
        with patch.object(action, "open_request", side_effect=error), self.assertRaises(action.UploadActionError) as raised:
            action.api_post(BASE, API_PATH, "synthetic")
        self.assertEqual(str(raised.exception), "API request failed with HTTP 400")
        self.assertEqual(raised.exception.status, 400)

    def test_completion_retries_only_rate_limits_and_preserves_revision(self):
        throttled = HTTPError(BASE, 429, "limited", {"Retry-After": "2"}, io.BytesIO())
        with patch.object(action, "open_request", side_effect=[throttled, Response()]) as opened, patch.object(action.time, "sleep") as sleep:
            self.assertEqual(action.api_post(BASE, API_PATH + "/" + UPDATE + "/complete", "synthetic", retry_rate_limit=True), {})
            sleep.assert_called_once_with(2)
            self.assertEqual(opened.call_args_list[0].args[0].full_url, opened.call_args_list[1].args[0].full_url)
        for error in [URLError("url?secret=hidden"), HTTPError(BASE, 503, "unavailable", {}, io.BytesIO())]:
            with patch.object(action, "open_request", side_effect=error) as opened, self.assertRaises(action.UploadActionError):
                action.api_post(BASE, API_PATH + "/" + UPDATE + "/complete", "synthetic", retry_rate_limit=True)
            self.assertEqual(opened.call_count, 1)
        with self.assertRaises(action.UploadActionError):
            action.retry_delay("600")

    def test_initialization_does_not_retry_or_create_additional_revisions(self):
        error = HTTPError(BASE, 429, "limited", {"Retry-After": "1"}, io.BytesIO())
        with patch.object(action, "open_request", side_effect=error) as opened, self.assertRaises(action.UploadActionError):
            action.api_post(BASE, API_PATH, "synthetic")
        self.assertEqual(opened.call_count, 1)

    def test_storage_sends_explicit_length_without_api_credentials_or_reading_body(self):
        response = Response()
        with patch.object(action, "open_request", return_value=response) as opened, patch.object(response, "read", side_effect=AssertionError("must not read")):
            action.storage_put(STORAGE, b"{}", {"content-type": "application/json"})
        request = opened.call_args.args[0]
        self.assertEqual(request.get_header("Content-length"), "2")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(request.data, b"{}")
        for headers in [{"Authorization": "Bearer secret"}, {"content-type": "x\r\nX: injected"}, {1: "bad"}, None]:
            with self.subTest(headers=headers), self.assertRaises(action.UploadActionError):
                action.storage_put(STORAGE, b"{}", headers)

    def fixtures(self, raw):
        initialized = {"file": {"id": FILE, "projectId": PROJECT, "name": "data.json"},
                       "update": {"id": UPDATE, "projectFileId": FILE, "revision": 1},
                       "upload": {"url": STORAGE, "contentLength": len(raw), "requiredHeaders": {"content-type": "application/json"}}}
        completed = {"update": copy.deepcopy(initialized["update"]), "security": {"verified": True, "sha256": hashlib.sha256(raw).hexdigest(), "sizeBytes": len(raw)}}
        return initialized, completed

    def run_main(self, raw, *, mutate=None, destination="data.json"):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.json"
            path.write_bytes(raw)
            output = Path(directory) / "outputs"
            initialized, completed = self.fixtures(raw)
            expected_name = destination or path.name
            initialized["file"]["name"] = expected_name
            if mutate:
                mutate(initialized, completed)
            def reply(request, timeout):
                if request.method == "PUT":
                    self.assertEqual(request.data, raw)
                    return Response(b"", status=200)
                body = completed if request.full_url.endswith("/complete") else initialized
                return Response(json.dumps(body).encode())
            settings = {"DASHBOARD_FEEDER_URL": BASE, "DASHBOARD_FEEDER_PROJECT_ID": PROJECT,
                        "DASHBOARD_FEEDER_API_KEY": "synthetic-key", "DASHBOARD_FILE_PATH": str(path),
                        "GITHUB_OUTPUT": str(output)}
            if destination is not None:
                settings["DASHBOARD_FILE_NAME"] = destination
            with patch.dict(os.environ, settings, clear=True), patch.object(action, "open_request", side_effect=reply), contextlib.redirect_stdout(io.StringIO()):
                if mutate:
                    with self.assertRaises(action.UploadActionError):
                        action.main()
                    self.assertFalse(output.exists(), "Never emit success outputs on mismatch")
                else:
                    self.assertEqual(action.main(), 0)
                    self.assertEqual(output.read_text(), f"update-id={UPDATE}\nrevision=1\nname={expected_name}\n")

    def test_existing_inputs_and_outputs_work_without_optional_name(self):
        self.run_main(b'{"ok":true}', destination=None)
        self.run_main(b'{"ok":true}', destination="")

    def test_custom_destination_name_preserves_existing_output(self):
        self.run_main(b'{"ok":true}', destination="relatório final.json")

    def test_happy_path_and_gzip_json_preserve_original_bytes(self):
        self.run_main(b'{"ok":true}')
        self.run_main(gzip.compress(b'{"ok":true}'))

    def test_mismatched_fingerprint_evidence_or_identity_never_emits_outputs(self):
        for section, key, value in [("security", "verified", False), ("security", "sha256", "0" * 64),
                                    ("security", "sizeBytes", 5), ("security", "sizeBytes", True),
                                    ("update", "id", PROJECT), ("update", "revision", True)]:
            with self.subTest(section=section, key=key):
                self.run_main(b"{}", mutate=lambda i, c: c[section].update({key: value}))
        self.run_main(b"{}", mutate=lambda i, c: i["upload"].update(contentLength=3))
        self.run_main(b"{}", mutate=lambda i, c: i["file"].update(projectId=FILE))

    def test_empty_or_oversized_file_fails_before_network(self):
        for data in [b"", b"x" * 9]:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "data.json"
                path.write_bytes(data)
                settings = {"DASHBOARD_FEEDER_URL": BASE, "DASHBOARD_FEEDER_PROJECT_ID": PROJECT,
                            "DASHBOARD_FEEDER_API_KEY": "synthetic", "DASHBOARD_FILE_PATH": str(path)}
                with patch.dict(os.environ, settings, clear=True), patch.object(action, "MAX_FILE_BYTES", 8), patch.object(action, "open_request") as opened, self.assertRaises(action.UploadActionError):
                    action.main()
                opened.assert_not_called()
        self.assertEqual(action.MAX_FILE_BYTES, 25 * 1024 * 1024)

    def test_workflow_outputs_and_annotations_cannot_inject_commands(self):
        self.assertEqual(action.annotation_text("%\r\n::error::forged"), "%25%0D%0A::error::forged")
        with self.assertRaises(action.UploadActionError):
            action.write_output("name", "file.json\nrevision=forged")
        for name in ["../data.json", "data.json\n::warning::forged", "data.json\r", "data.json\x00", "data.exe", "data.json ", "COM0.json", "NUL .json", "test\u202e.json", "bad\ud800.json"]:
            with self.subTest(name=name), self.assertRaises(action.UploadActionError):
                action.validate_file_name(name)
        action.validate_file_name("soft\u00adhyphen.json")


if __name__ == "__main__":
    unittest.main()
