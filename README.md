# Dashboard Feeder Upload Action

Uploads a local file to Research Dashboards Feeder using a project API key.

## Usage

```yaml
- uses: researchdashboards/dashboard-feeder-upload-action@v1
  with:
    project-id: ${{ vars.DASHBOARD_FEEDER_PROJECT_ID }}
    api-key: ${{ secrets.DASHBOARD_FEEDER_API_KEY }}
    path: output/news.json
    name: news.json
```

`name` is optional and defaults to the basename of `path`.

`feeder-url` is optional and defaults to:

```text
https://dashboard-data-feeder.vercel.app/
```

## Inputs

| Input        | Required | Default                                     | Description                   |
| ------------ | -------: | ------------------------------------------- | ----------------------------- |
| `feeder-url` |       No | `https://dashboard-data-feeder.vercel.app/` | Base URL of the feeder API    |
| `project-id` |      Yes | —                                           | Project ID                    |
| `api-key`    |      Yes | —                                           | Project API key               |
| `path`       |      Yes | —                                           | Local file path to upload     |
| `name`       |       No | basename of `path`                          | Destination logical file name |

## Security and compatibility

`@v1` follows compatible updates automatically on the next workflow run. Existing
workflows keep the same inputs, project API key and outputs; no consumer edit is
required. Version tags such as `@v1.1.0` and commit SHAs stay fixed. Use a commit SHA
if your workflow requires manual review of each update. The Python setup step is
pinned to an official commit. Keep `api-key` in GitHub Actions secrets, and
only expose it to trusted workflows/code. Do not run uploads from untrusted pull
requests with repository secrets. The `feeder-url` input is a trusted configuration
value: it chooses the HTTPS origin that receives the project credential.

The action requires a trusted HTTPS hostname origin (port 443, no URL credentials,
query or base path) and refuses redirects for both API requests and storage PUTs.
Storage URLs must target OCI's S3-compatible hostname form. Only the signed
Content-Type header is accepted from the API; Content-Length is set explicitly
from the file bytes. The project API key is never sent to storage.

Files must be 1 byte–25 MiB with a supported logical extension: JSON, CSV, TXT,
ICS, EML, PNG, JPG/JPEG, GIF, WebP or restricted static SVG. Metadata responses are
bounded to 64 KiB. The backend still performs authoritative content inspection;
local filename/size checks do not establish format safety or malware scanning.
Gzip-encoded JSON remains a `.json` file; original bytes are uploaded and hashed
without decompression or a Content-Encoding header.

Success outputs are written only after the completion response identifies the
same file/revision, confirms content inspection, and matches the local SHA-256 and
exact byte length. Completion retries only HTTP 429, at most four attempts within
120 seconds, respecting numeric Retry-After values up to 30 seconds. Initialization
and ambiguous network/completion failures are not automatically retried. Longer
rate limits fail the action; investigate/retry later rather than creating repeated
revisions to bypass quotas. No signed URLs, remote error bodies or credentials are
logged; workflow outputs reject embedded control characters.

Neither `HEALTH_CHECK_SECRET` nor `INTERNAL_SYNC_SECRET` is needed by this action.
Keep using the existing project API key. Corporate runners must trust their proxy
CA (for example through `SSL_CERT_FILE`); disabling certificate verification is not
supported. Standard runner proxy environment configuration remains supported.

## Tests

Run `python3 -m unittest discover -s tests -v` with Python 3.12 or newer. Tests use
synthetic data and intercepted transport only; they do not upload to production.
