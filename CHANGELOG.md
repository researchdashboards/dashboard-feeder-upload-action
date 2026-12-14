# Changelog

## v1.1.0

- Preserve all existing action inputs, defaults and outputs. Workflows using
  `researchdashboards/dashboard-feeder-upload-action@v1` receive this update
  automatically on their next run, using their existing project API key.
- Verify the completed upload's identity, content inspection, SHA-256 and byte
  length before reporting success. Preserve original gzip JSON bytes.
- Restrict credentials to the configured HTTPS API origin, refuse redirects,
  restrict storage targets to OCI and bind the PUT to its exact byte length.
- Bound metadata, file sizes and completion rate-limit retries; avoid exposing
  credentials, signed URLs and remote error bodies in logs.
- Pin Python setup and test the uploader on every main-branch push and pull
  request. Supported file formats and limits follow the current Feeder backend.

`v1` is the moving compatibility tag. `v1.1.0` is fixed. Existing commit-SHA or
fixed-version references do not update automatically.
