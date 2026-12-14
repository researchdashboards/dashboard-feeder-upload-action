import hashlib
import json
import mimetypes
import os
import re
import ssl
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import UUID

DEFAULT_TIMEOUT_SECONDS = 60
UPLOAD_TIMEOUT_SECONDS = 300
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
OCI_HOST = re.compile(r"[a-z0-9]+\.compat\.objectstorage\.[a-z0-9-]+\.oci\.customer-oci\.com\Z")
EXTENSIONS = {"json", "csv", "txt", "ics", "eml", "png", "jpg", "jpeg", "gif", "webp", "svg"}


class UploadActionError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def annotation_text(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def fail(message: str, status: int | None = None) -> None:
    raise UploadActionError(message, status)


def require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        fail(f"Missing required environment variable: {name}")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        fail(f"Invalid control character in {name}")
    return value


def write_output(name: str, value: object) -> None:
    text = str(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        fail("Invalid control character in action output")
    output_path = os.getenv("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as file:
            file.write(f"{name}={text}\n")


def validate_https_url(url: str, *, storage: bool = False) -> str:
    if not isinstance(url, str) or len(url) > 16384 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        fail("Invalid transfer URL")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or
                parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment or
                "\\" in url):
            fail("Transfer URLs must use HTTPS without credentials, fragments or custom ports")
    except ValueError:
        fail("Invalid transfer URL")
    host = parsed.hostname.lower()
    if storage:
        if not OCI_HOST.fullmatch(host) or not parsed.path.startswith("/"):
            fail("Storage URL must target an OCI S3-compatible endpoint")
    elif (parsed.path not in ("", "/") or parsed.query or
          not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host) or
          "." not in host or host.endswith((".localhost", ".local", ".internal")) or
          re.fullmatch(r"[0-9.]+", host)):
        fail("Feeder URL must be a trusted HTTPS hostname origin")
    return url.rstrip("/") if not storage else url


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        # Do not forward project credentials or bytes to a redirected target.
        return None


def open_request(request: Request, timeout: float):
    # TLS authentication is mandatory. SSL_CERT_FILE can supply a corporate CA.
    opener = build_opener(NoRedirect(), HTTPSHandler(context=ssl.create_default_context()))
    return opener.open(request, timeout=timeout)


def read_bounded(response, deadline: float) -> bytes:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        fail("Unexpected HTTP content encoding")
    length = response.headers.get("Content-Length")
    if length is not None and (not length.isdigit() or int(length) > MAX_RESPONSE_BYTES):
        fail("HTTP response exceeds the metadata limit")
    chunks, size = [], 0
    read = getattr(response, "read1", response.read)
    while True:
        if time.monotonic() >= deadline:
            fail("HTTP response exceeded its time budget")
        chunk = read(min(8192, MAX_RESPONSE_BYTES + 1 - size))
        if not chunk:
            break
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            fail("HTTP response exceeds the metadata limit")
        chunks.append(chunk)
    return b"".join(chunks)


def retry_delay(header: str | None) -> int:
    if header and header.isdigit():
        delay = int(header)
        if delay > 30:
            fail("Completion is rate limited; retry this revision later", 429)
        return max(1, delay)
    return 5


def api_post(base_url: str, path: str, api_key: str, payload: dict | None = None,
             timeout: int = DEFAULT_TIMEOUT_SECONDS, *, retry_rate_limit: bool = False) -> dict:
    base_url = validate_https_url(base_url)
    if not path.startswith("/api/projects/") or any(c in path for c in "\r\n?#"):
        fail("Invalid API path")
    body = json.dumps(payload or {}).encode("utf-8")
    if len(body) > 16 * 1024:
        fail("Upload metadata exceeds 16 KiB")
    deadline = time.monotonic() + (120 if retry_rate_limit else timeout)
    for attempt in range(4 if retry_rate_limit else 1):
        remaining = min(timeout, deadline - time.monotonic())
        if remaining <= 0:
            fail("API request exceeded its time budget")
        request = Request(base_url + path, data=body, method="POST", headers={
            "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
            "Accept": "application/json", "Accept-Encoding": "identity",
        })
        try:
            with open_request(request, remaining) as response:
                if not 200 <= response.status < 300:
                    fail("API returned an unexpected HTTP status", response.status)
                response_body = read_bounded(response, min(deadline, time.monotonic() + remaining))
        except HTTPError as error:
            status = error.code
            retry_after = error.headers.get("Retry-After") if error.headers else None
            error.close()  # Never read/log remote bodies, signed URLs or headers.
            if status == 429 and retry_rate_limit and attempt < 3:
                delay = retry_delay(retry_after)
                if time.monotonic() + delay >= deadline:
                    fail("Completion rate-limit retry budget exhausted", status)
                time.sleep(delay)
                continue
            fail(f"API request failed with HTTP {status}", status)
        except (URLError, OSError, TimeoutError):
            fail("API transport failed; check connectivity and certificate trust")
        try:
            result = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            fail("API returned invalid JSON")
        if not isinstance(result, dict):
            fail("API returned an invalid response object")
        return result
    fail("Completion retry budget exhausted", 429)


def storage_put(upload_url: str, raw: bytes, required_headers: dict,
                timeout: int = UPLOAD_TIMEOUT_SECONDS) -> None:
    validate_https_url(upload_url, storage=True)
    if (not isinstance(required_headers, dict) or len(required_headers) != 1 or
            any(not isinstance(key, str) or key.lower() != "content-type" for key in required_headers)):
        fail("Storage response requested unsupported headers")
    headers = {"Content-Length": str(len(raw))}
    for key, value in required_headers.items():
        if (not isinstance(value, str) or len(value) > 256 or
                any(ord(c) < 32 or ord(c) == 127 for c in value)):
            fail("Storage response requested an invalid content type")
        headers[key] = value
    request = Request(upload_url, data=raw, method="PUT", headers=headers)
    try:
        with open_request(request, timeout) as response:
            if not 200 <= response.status < 300:
                fail("Storage returned an unexpected HTTP status", response.status)
            # Successful S3 PUTs need no response body. Do not buffer arbitrary data.
    except HTTPError as error:
        status = error.code
        error.close()
        fail(f"Storage upload failed with HTTP {status}", status)
    except (URLError, OSError, TimeoutError):
        fail("Storage transport failed; check connectivity and certificate trust")


def uuid_value(value: object) -> str:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value.lower():
            fail("Invalid upload identity")
    except (ValueError, AttributeError):
        fail("Invalid upload identity")
    return value


def validate_file_name(name: str) -> None:
    if (not name or name != name.strip() or
            re.search(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff/\\:<>"|?*\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]', name) or
            len(name.encode("utf-8")) > 240 or unicodedata.normalize("NFC", name) != name or
            re.match(r"(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\.|$)", name, re.I) or
            ".." in name or name.endswith((" ", ".")) or
            "." not in name or name.rsplit(".", 1)[-1].lower() not in EXTENSIONS):
        fail("Invalid destination file name or unsupported extension")


def verify_completion(completed: dict, update_id: str, project_file_id: str,
                      revision: int, raw: bytes) -> None:
    update, security = completed.get("update"), completed.get("security")
    if (not isinstance(update, dict) or not isinstance(security, dict) or
            update.get("id") != update_id or update.get("projectFileId") != project_file_id or
            type(update.get("revision")) is not int or update["revision"] != revision or
            security.get("verified") is not True or
            security.get("sha256") != hashlib.sha256(raw).hexdigest() or
            type(security.get("sizeBytes")) is not int or security["sizeBytes"] != len(raw)):
        fail("Completed upload identity or verified fingerprint does not match the local file")


def main() -> int:
    base_url = validate_https_url(require_env("DASHBOARD_FEEDER_URL"))
    project_id = uuid_value(require_env("DASHBOARD_FEEDER_PROJECT_ID"))
    api_key = require_env("DASHBOARD_FEEDER_API_KEY")
    file_path = Path(require_env("DASHBOARD_FILE_PATH"))
    file_name = os.getenv("DASHBOARD_FILE_NAME", "").strip() or file_path.name
    validate_file_name(file_name)
    if not file_path.is_file():
        fail("Upload path must be an existing regular file")
    if not 1 <= file_path.stat().st_size <= MAX_FILE_BYTES:
        fail("File size must be between 1 byte and 25 MiB")
    with file_path.open("rb") as source:
        raw = source.read(MAX_FILE_BYTES + 1)
        modified_at = os.fstat(source.fileno()).st_mtime
    if not 1 <= len(raw) <= MAX_FILE_BYTES:
        fail("File size must be between 1 byte and 25 MiB")
    content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    base_path = f"/api/projects/{quote(project_id, safe='')}/files/uploads"
    print("Initializing upload")
    initialized = api_post(base_url, base_path, api_key, {
        "name": file_name, "sourceFileName": file_path.name, "contentType": content_type,
        "sizeBytes": len(raw),
        "sourceModifiedAt": datetime.fromtimestamp(modified_at, timezone.utc).isoformat(),
    })
    update, upload, file = initialized.get("update"), initialized.get("upload"), initialized.get("file")
    if not all(isinstance(item, dict) for item in (update, upload, file)):
        fail("Upload initialization returned an invalid response")
    update_id = uuid_value(update.get("id"))
    project_file_id = uuid_value(file.get("id"))
    response_project_id = uuid_value(file.get("projectId"))
    revision = update.get("revision")
    if (file.get("name") != file_name or response_project_id.lower() != project_id.lower() or
            update.get("projectFileId") != project_file_id or
            type(revision) is not int or revision < 1 or
            type(upload.get("contentLength")) is not int or upload["contentLength"] != len(raw)):
        fail("Upload initialization identity or declared size does not match")
    try:
        storage_put(upload.get("url"), raw, upload.get("requiredHeaders"))
    except UploadActionError as error:
        payload = {"reason": "storage_rejected" if error.status else "network_error"}
        if error.status:
            payload["storageStatus"] = error.status
        try:
            api_post(base_url, f"{base_path}/{update_id}/failed", api_key, payload)
        except Exception:
            print("Warning: upload failure report could not be sent", file=sys.stderr)
        raise
    # Retry only 429, which is rejected before processing. Never replay ambiguous
    # completion/network failures or create another revision to bypass a quota.
    completed = api_post(base_url, f"{base_path}/{update_id}/complete", api_key, retry_rate_limit=True)
    verify_completion(completed, update_id, project_file_id, revision, raw)
    write_output("update-id", update_id)
    write_output("revision", revision)
    write_output("name", file_name)
    print(f"Upload verified successfully (revision {revision})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UploadActionError as error:
        print(f"::error::{annotation_text(str(error))}", file=sys.stderr)
        raise SystemExit(1)
    except Exception:
        print("::error::Unexpected upload action failure; no success outputs were written", file=sys.stderr)
        raise SystemExit(1)
