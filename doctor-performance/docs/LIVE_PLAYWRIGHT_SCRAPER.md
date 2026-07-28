# Live Playwright Scraper

Script: [scripts/live_playwright_scraper.py](/opt/performance-docker/doctor-performance/scripts/live_playwright_scraper.py)

## Purpose

Logs into the live EDNS application, captures live `/api/v1/` responses, scrapes rendered number/label pairs from the UI, and exports one combined CSV plus raw JSON files.

## Usage

```bash
cd /opt/performance-docker/doctor-performance

export LIVE_APP_USERNAME='your-username'
export LIVE_APP_PASSWORD='your-password'

python3 scripts/live_playwright_scraper.py \
  --app-url http://192.168.1.111/icthealth/#/ \
  --api-base-url http://192.168.1.111:8444/api/v1 \
  --output-dir verification_exports/live_playwright_scrape
```

Optional:

```bash
python3 scripts/live_playwright_scraper.py \
  --app-url https://192.168.1.111:8443/icthealth/#/ \
  --api-base-url https://192.168.1.111:8443/api/v1 \
  --headless \
  --screenshot
```

## Outputs

- `combined_live_numbers.csv`
  - API-derived rows and rendered UI rows together
- `raw_api/*.json`
  - one raw JSON file per captured API response
- `manifest.json`
  - scrape metadata
- `ui_snapshots/*.png`
  - only when `--screenshot` is used

## Combined CSV columns

- `source_kind`
- `page_name`
- `page_url`
- `api_path`
- `http_status`
- `json_path`
- `field_name`
- `tag`
- `label`
- `row_id`
- `value`
- `value_type`
- `notes`

## Notes

- The script first captures API traffic from the real browser session.
- It then explicitly calls key endpoints after login so the export is not limited to whatever the current UI happened to load.
- UI rows are heuristic rendered-text extracts for visible value/label pairs.
- Credentials are read from flags or environment variables and are not stored in the repo.
