# Dashboard Feeder Upload Action

Uploads a local file to Research Dashboards Feeder using a project API key.

## Usage

```yaml
- uses: your-org/dashboard-feeder-upload-action@v1
  with:
    project-id: ${{ vars.DASHBOARD_FEEDER_PROJECT_ID }}
    api-key: ${{ secrets.DASHBOARD_FEEDER_API_KEY }}
    path: output/news.json
    name: news.json
````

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
