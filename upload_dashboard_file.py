import json
import mimetypes
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


DEFAULT_TIMEOUT_SECONDS = 60
UPLOAD_TIMEOUT_SECONDS = 300


class UploadActionError(RuntimeError):
    pass


def fail(message: str) -> None:
    print(f"::error::{message}", file=sys.stderr)
    raise UploadActionError(message)


def require_env(name: str) -> str:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        fail(f"Missing required environment variable: {name}")
    return value.strip()


def write_output(name: str, value: object) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    if not output_path:
        return

    with open(output_path, "a", encoding="utf-8") as file:
        file.write(f"{name}={value}\n")


def read_http_error_body(error: HTTPError) -> str:
    try:
        body = error.read().decode("utf-8", errors="replace")
    except Exception:
        return ""

    body = body.strip()
    if len(body) > 1000:
        return body[:1000] + "..."
    return body


def api_post(base_url: str, path: str, api_key: str, payload: dict | None = None, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> dict:
    url = f"{base_url}{path}"
    body = json.dumps(payload or {}).encode("utf-8")

    request = Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    try:
        with urlopen(request, timeout=timeout) as response:
            response_body = response.read()
    except HTTPError as error:
        error_body = read_http_error_body(error)
        detail = f"API request failed: POST {path} returned HTTP {error.code}"
        if error_body:
            detail += f": {error_body}"
        raise UploadActionError(detail) from error
    except URLError as error:
        raise UploadActionError(f"API request failed: POST {path}: {error}") from error

    if not response_body:
        return {}

    try:
        return json.loads(response_body)
    except json.JSONDecodeError as error:
        raise UploadActionError(f"API returned invalid JSON for POST {path}") from error


def storage_put(upload_url: str, raw: bytes, required_headers: dict, timeout: int = UPLOAD_TIMEOUT_SECONDS) -> None:
    request = Request(
        upload_url,
        data=raw,
        method="PUT",
        headers=required_headers or {},
    )

    try:
        with urlopen(request, timeout=timeout) as response:
            response.read()
    except HTTPError as error:
        error_body = read_http_error_body(error)
        detail = f"Storage upload failed with HTTP {error.code}"
        if error_body:
            detail += f": {error_body}"
        raise UploadActionError(detail) from error
    except URLError as error:
        raise UploadActionError(f"Storage upload failed: {error}") from error


def main() -> int:
    base_url = require_env("DASHBOARD_FEEDER_URL").rstrip("/")
    project_id = require_env("DASHBOARD_FEEDER_PROJECT_ID")
    api_key = require_env("DASHBOARD_FEEDER_API_KEY")

    file_path = Path(require_env("DASHBOARD_FILE_PATH"))
    file_name = os.getenv("DASHBOARD_FILE_NAME", "").strip() or file_path.name

    if not file_path.exists():
        fail(f"File does not exist: {file_path}")

    if not file_path.is_file():
        fail(f"Path is not a file: {file_path}")

    raw = file_path.read_bytes()

    content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"

    project_id_path = quote(project_id, safe="")
    base_path = f"/api/projects/{project_id_path}/files/uploads"

    print(f"Uploading {file_path} as {file_name}")
    print(f"Inferred content type: {content_type}")

    initialized = api_post(
        base_url=base_url,
        path=base_path,
        api_key=api_key,
        payload={
            "name": file_name,
            "sourceFileName": file_path.name,
            "contentType": content_type,
            "sizeBytes": len(raw),
            "sourceModifiedAt": datetime.fromtimestamp(
                file_path.stat().st_mtime,
                timezone.utc,
            ).isoformat(),
        },
    )

    try:
        update_id = initialized["update"]["id"]
        upload = initialized["upload"]
        upload_url = upload["url"]
        required_headers = upload.get("requiredHeaders") or {}
    except KeyError as error:
        raise UploadActionError(f"Upload initialization response is missing expected field: {error}") from error

    try:
        storage_put(upload_url, raw, required_headers)
    except Exception as error:
        reason = "storage_rejected" if isinstance(error.__cause__, HTTPError) else "network_error"

        try:
            payload = {"reason": reason}
            if isinstance(error.__cause__, HTTPError):
                payload["storageStatus"] = error.__cause__.code

            api_post(
                base_url=base_url,
                path=f"{base_path}/{quote(update_id, safe='')}/failed",
                api_key=api_key,
                payload=payload,
            )
        except Exception as report_error:
            print(
                f"Warning: failed to report upload failure to API: {report_error}",
                file=sys.stderr,
            )

        raise

    completed = api_post(
        base_url=base_url,
        path=f"{base_path}/{quote(update_id, safe='')}/complete",
        api_key=api_key,
    )

    try:
        revision = completed["update"]["revision"]
    except KeyError as error:
        raise UploadActionError(f"Upload completion response is missing expected field: {error}") from error

    write_output("update-id", update_id)
    write_output("revision", revision)
    write_output("name", file_name)

    print(f"Uploaded {file_path.name} as {file_name} (revision {revision})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UploadActionError as error:
        print(f"::error::{error}", file=sys.stderr)
        raise SystemExit(1)
    except Exception as error:
        print(f"::error::Unexpected upload action failure: {error}", file=sys.stderr)
        raise SystemExit(1)
