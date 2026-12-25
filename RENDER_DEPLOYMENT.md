# Render deployment and persistent storage

Keep the existing Render service and URL. The `Procfile` uses Gunicorn's threaded worker so independent 8 MiB chunk requests can be handled concurrently; final assembly and CSV inspection run as a background job and are polled by the browser.

## Large dataset storage and request handling

- The application maximum is fixed at 4096 MiB. The browser uploads one 8 MiB chunk per authenticated request with a SHA-256 checksum; it never sends a single 4 GiB HTTP request.
- Each active 4 GiB upload temporarily needs about 8 GiB of free disk space: received chunks plus the assembled file. Configure at least 12 GiB of persistent disk for one maximum-size upload, plus space for the database, existing uploads, dashboards, and growth. Allow roughly another 8 GiB for each concurrent 4 GiB upload. The API checks/reserves free space before accepting a new upload.
- Attach a persistent disk under **Settings → Disks**, mounted at `/var/data`, and set `GW_DATA_DIR=/var/data`. The SQLite database, assembled files, and temporary chunks must remain on this disk. Do not use an ephemeral filesystem, multiple service instances, or multiple Gunicorn worker processes with this SQLite deployment.
- The resumable request path needs the hosting proxy to accept an individual chunk request of roughly 9 MiB including multipart overhead, and the hosting plan needs enough disk capacity and sustained I/O for the configured retention/concurrency. The Procfile gives Gunicorn a 3600-second worker timeout; the final assembly request returns promptly while a background thread verifies and processes the dataset.
- A 4 GiB CSV is inspected with pandas in 1000-row chunks; browser dashboards use a bounded preview (up to 10,000 rows and 1,000,000 cells) while the full file remains stored. XLS/XLSX files above 64 MiB can be stored, but are intentionally not opened in-process; oversized/complex workbooks receive an explanatory preview error and should be converted to CSV or split. This is a processing safeguard, not a smaller upload-size limit.
- I cannot verify the limits of your specific Render plan/service or its active proxy/disk configuration from this repository. Before claiming production readiness, confirm the plan permits a persistent disk with the required free capacity, that each 8 MiB request is accepted, and that your service remains available during long background processing. The app setting alone does not establish those hosting guarantees.

## Render environment

Set these values in the existing service's environment settings (never commit secret values):

- `GW_DATA_DIR=/var/data` — places `gw_smart_analytics2.db` and the default private upload directory under the persistent mount.
- `GW_UPLOAD_CHUNK_EXPIRATION_HOURS=72` — removes abandoned temporary chunks after this many hours.
- `GW_COOKIE_SECURE=1` — required for the HTTPS session cookie.
- `PUBLIC_BASE_URL=https://<your-existing-render-host>` and `GW_PUBLIC_BASE_URL` — public HTTPS origin used for Cashfree return and webhook URLs.
- `CASHFREE_ENV=sandbox` while validating, then `production` after Cashfree production approval.
- `CASHFREE_API_VERSION=2025-01-01` to match the current documented order and verification API version.
- `CASHFREE_CLIENT_ID`, `CASHFREE_CLIENT_SECRET`, and `CASHFREE_WEBHOOK_SECRET` — enter them in Render's secret environment settings. The legacy `CASHFREE_APP_ID` and `CASHFREE_SECRET_KEY` aliases are also supported. Never commit `.env`.
- `CASHFREE_INTERNATIONAL_ENABLED=1` only after the merchant account is approved and configured for USD/international payments; otherwise leave it `0`.
- `GW_ADMIN_EMAIL=<email of an existing account>` to grant the admin role to that account.
- `FLASK_SECRET_KEY` — set a long random value and keep it stable between deployments.

Configure the Cashfree webhook to `https://<your-existing-render-host>/api/cashfree/webhook` and subscribe to `PAYMENT_LINK_EVENT` for per-dashboard links. The existing `/api/dashboard-payments/webhook` path remains as a compatibility alias. Keep order payment events enabled only if the legacy shared-plan order API remains in use. The deployment uses SQLite and local private file storage; both must stay on the same persistent disk. Do not run multiple app instances against this SQLite database or place uploads on Render's ephemeral filesystem. Before attaching `/var/data` to an existing service, migrate the current database and upload directory into the disk once, preserving file ownership and verifying the copied data. A newly mounted disk starts empty.

`hh.py` remains the Streamlit analytics application and `server.py` is the current Flask web/API entry point. The `app.py` module and Procfile continue to launch Flask; this deployment guide does not replace the existing framework or change the service URL. If the separate Streamlit process is part of the live Render setup, retain its current service and set `GW_STREAMLIT_URL` to its reachable URL; the Flask bridge defaults to localhost for local development.

## Local smoke checks

1. In PowerShell, run `py -m venv .venv`, then `.\.venv\Scripts\Activate.ps1`, then `python -m pip install -r requirements.txt`.
2. Run `Copy-Item .env.example .env` and set a local `FLASK_SECRET_KEY`, `GW_DATA_DIR`, `GW_PUBLIC_BASE_URL=http://127.0.0.1:5000`, and Cashfree sandbox credentials in `.env`.
3. Start the server with `python server.py` and open `http://127.0.0.1:5000/up.html` or `http://127.0.0.1:5000/peyment.html`.
4. Sign in, upload CSV/XLS/XLSX, interrupt and resume a chunked upload, and verify the resulting owned upload and preview through the authenticated UI.
5. Test Cashfree sandbox checkout separately. A return/redirect is not proof of payment; `payment.html` and the existing dashboard payment APIs continue to verify payment server-side.
6. Do not treat metadata-only 10 MiB–4 GiB boundary tests as proof of transferring a real 4 GiB file. A production qualification run must upload actual files at the target sizes, verify byte count/checksum, confirm persistent disk capacity, and exercise an interrupted upload and Cashfree verification on the deployed service.
