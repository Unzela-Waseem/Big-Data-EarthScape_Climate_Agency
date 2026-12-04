# EarthScape Climate Agency

EarthScape is a Flask and MongoDB web portal for the climate analysis completed in the companion notebook. It presents cleaned monthly temperature, CO₂ and ONI records; annual greenhouse-gas data; the saved `v3_direct` forecast model; alerts; and support workflows. Hadoop/HDFS/MapReduce are intentionally outside this approved project scope; the website uses MongoDB and the local pandas/scikit-learn workflow.

## Features and roles

| Capability | Admin | Analyst |
|---|---:|---:|
| Dashboard, historical explorer, analysis, live replay | View | View |
| Generate prediction, view forecast/model performance/alerts | Yes | Yes |
| Submit feedback and see own replies | Yes | Yes |
| Change threshold, manage users, manage all feedback, acknowledge alerts, request retrain | Yes | No |
| System health | Yes | No |

All role restrictions are enforced by Flask route decorators as well as the menu. Passwords use Werkzeug hashes. POST forms use CSRF tokens.

## Technology and folder layout

- Python 3.10+, Flask/Jinja2, PyMongo, MongoDB Atlas
- Bootstrap 5, Chart.js 4, HTML/CSS/JavaScript
- Saved scikit-learn deployment files, loaded once at app import: `model/direct_models.pkl` and `model/metadata.json`
- MongoDB database: `earthscape`
- The website reads the cleaned notebook CSV exports. Normal page loads never retrain the model; an Admin can explicitly run the documented refresh workflow when new data is available.

```text
earthscape_website/
├── app.py, config.py, db.py, alerts.py, model_loader.py
├── model/                         # supplied direct model + metadata
├── scripts/                       # CSV loader, optional source fetch, seed and JSON backup
├── data/cleaned/                  # user-provided notebook CSV exports
├── templates/                     # public home, login, dashboard and app pages
├── static/css/style.css
├── static/js/charts.js
├── requirements.txt
├── .env.example
├── README.md
└── USER_GUIDE.md
```

## Added live-data and monitoring features

- **Live Monitor:** fetches current conditions for Karachi, London and New York from the no-key Open-Meteo API; temperature, feels-like temperature, humidity and wind refresh every 30 seconds with a small comparison chart. This is weather-model output, not a direct live sensor feed. The separate historical replay remains stored monthly climate data.
- **In-app alerts:** newly created or changed WARNING/CRITICAL forecast alerts create per-user notifications. The bell polls every 20 seconds, shows unread counts and toast notices, and supports mark-all-read. Notifications stay inside the app; no email or SMS is sent.
- **Optional source fetch:** run `python scripts/fetch_sources.py` to fetch the prior 30 days of daily model-derived weather for the same cities into `station_daily`. The script also reads `data/source/gistemp_grid.nc` when present, calculates area-weighted monthly anomalies against 1951–1980, inserts missing months and stores supplemental NetCDF values beside existing months without changing the primary model input. If the optional file is absent, it prints a skip message and continues.
- **Admin health:** `/health` and `/api/health_metrics` show CPU, RAM, disk, uptime and average recent request time, plus a rolling CPU/RAM chart. At most 200 metric samples are retained. If `psutil` is unavailable, host measurements display N/A.
- **Model refresh:** Admins can use **Model performance → Refresh model**. The local `scripts/retrain_model.py` pipeline trains the same 12-horizon Ridge/Random Forest/Gradient Boosting ensemble from the cleaned monthly CSV, writes the pickle atomically, and reloads it without a server restart. It has no Hadoop dependency.

To run the optional fetch after installing requirements and setting `.env`:

```bash
python scripts/fetch_sources.py
```

Open-Meteo’s model-based weather data is provided under CC BY 4.0; preserve attribution to [Open-Meteo](https://open-meteo.com/).

## Requirements and installation (Windows)

1. Install Python 3.10+ and create a MongoDB Atlas database user with access to the `earthscape` database. Atlas SRV connections use TLS in transit.
2. In PowerShell, enter the `earthscape_website` directory and set up the environment:

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

3. Edit `.env` locally. Set a new `SECRET_KEY`, the rotated Atlas `MONGO_URI`, and unique admin and analyst credentials (at least 12 characters). Never commit `.env` or paste the URI into source code.
4. Copy the saved `direct_models.pkl` and `metadata.json` into `model/` if they are not already there. The provided `v3_direct_20261118_1335` folder contains these two files; they match the model files shipped in `model/`.
5. The supplied NASA, NOAA MLO, and OWID source files are in `data/source/`, and their cleaned exports are already in `data/cleaned/`. To regenerate the exports after replacing a source file, run:

```powershell
   python scripts/prepare_data.py
```

This creates `monthly_climate.csv` (`year,month,temp_anomaly,co2_ppm,oni,is_anomaly,anomaly_method,source`), `annual_ghg.csv`, `arctic_ice.csv`, and `forecast.csv` from the supplied NASA, NOAA MLO, NOAA CPC ONI, OWID, and NSIDC files plus the executed notebook forecast output. ONI is aligned by calendar month and forward-filled by at most three months, matching the supplied notebook. Anomaly flags use robust-z scoring of residuals from the trailing 12-month temperature level, compared with the previous 120 months; no model is retrained. Invalid rows are reported and skipped. The data loader uses natural-key upserts, preserves missing optional values as null, and records each import in the audit collection to invalidate in-memory app caches without expanding the settings schema. See [data/cleaned/README.md](data/cleaned/README.md) for field definitions.

6. Load data and create initial accounts:

```powershell
   python scripts/load_data.py
   python scripts/create_admin.py
```

The first account script creates an Admin from `ADMIN_USERNAME` and `ADMIN_PASSWORD`. It also creates the optional demo Analyst from `ANALYST_USERNAME` and `ANALYST_PASSWORD`. Existing accounts are left unchanged; passwords are not printed.

7. Start the local app:

```powershell
   python app.py
```

Open `http://127.0.0.1:5000`. For production, run Gunicorn behind a TLS reverse proxy, use `FLASK_ENV=production`, and set a strong `SECRET_KEY`.

## MongoDB document schema

| Collection | Natural key / fields |
|---|---|
| `monthly_climate` | One per year+month: `year`, `month`, `date` (`YYYY-MM-01`), `temp_anomaly`, `co2_ppm` (null before 1958), `oni`, `is_anomaly`, `anomaly_method`, `source`; optional separate `gistemp_grid_anomaly`/`gistemp_grid_source` |
| `annual_ghg` | One per country+year: `year`, `country`, `co2_emissions`, `total_ghg`, `methane`, `nitrous_oxide`, `source` |
| `arctic_ice` | One per month: `month`, `extent_million_km2`, `source` |
| `forecast` | One per `month`: `month`, `forecast`, `lower`, `upper`, `model_version`, `generated_at` |
| `alerts` | One per forecast month: `month`, `forecast_value`, `threshold_used`, `level`, `message`, `created_at`, `acknowledged` |
| `users` | `username`, `password_hash`, `role`, `full_name`, `email`, `is_active`, `created_at` |
| `feedback` | `user_id`, `username`, `category`, `subject`, `message`, `status`, `admin_reply`, `created_at` |
| `settings` | One `key: alert_threshold` document with `value`, `updated_by`, `updated_at` |
| `audit` | `username`, `action`, `details`, `timestamp`; includes login, logout, admin actions and request timings |
| `live_weather` | One current weather reading per city/provider timestamp; weather-model based |
| `station_daily` | `city`, `date`, daily mean/max/min temperature, source and fetch time; model-derived, not direct station data |
| `notifications` | `username`, `month`, `level`, `message`, `created_at`, `read`; private to the matching account |
| `metrics` | Up to 200 most recent `{timestamp,cpu,ram}` health samples |
| `analysis_results` | Optional notebook-produced summary document with `key: latest`; the Analysis page uses SRS reference values when this summary is absent |

Indexes cover monthly dates/natural keys, annual country/year, Arctic ice, forecast and alert months, usernames, feedback ownership, audit time, current weather, daily city/date, notifications and health samples. `analysis_results` is optional and read by its key; large Parquet/NetCDF files remain outside MongoDB, which stores only website-ready rows.

## Verified model and forecast

The model is a direct ensemble, one model set per horizon (1–12). Each set averages Ridge, Random Forest and Gradient Boosting outputs. The model stores the feature columns and interval half-widths; the app reads both from the pickle. The horizon-1 evaluation is RMSE 0.101, R² 0.701, skill vs persistence +0.204 and interval coverage 90.6%. The metadata file itself does not contain evaluation metrics; these verified figures come from the supplied SRS.

| Month | Forecast °C | Lower | Upper |
|---|---:|---:|---:|
| 2026-11 | 1.501 | 1.335 | 1.667 |
| 2026-12 | 1.540 | 1.334 | 1.747 |
| 2027-01 | 1.527 | 1.295 | 1.758 |
| 2027-02 | 1.496 | 1.263 | 1.729 |
| 2027-03 | 1.476 | 1.242 | 1.709 |
| 2027-04 | 1.393 | 1.160 | 1.626 |
| 2027-05 | 1.356 | 1.123 | 1.589 |
| 2027-06 | 1.345 | 1.111 | 1.580 |
| 2027-07 | 1.348 | 1.101 | 1.594 |
| 2027-08 | 1.332 | 1.079 | 1.585 |
| 2027-09 | 1.345 | 1.092 | 1.598 |
| 2027-10 | 1.353 | 1.099 | 1.606 |

All temperature values are anomalies in °C on the NASA GISTEMP 1951–1980 baseline. NOAA CO₂ is in ppm. The default alert threshold 1.50 °C on this scale is about 1.73 °C above pre-industrial; the Paris 1.5 °C limit above pre-industrial is about 1.27 °C on this scale.

Alert rule: `F >= T` is CRITICAL; else `F >= 0.9 × T` is WARNING; otherwise OK. At `T=1.50`, expected counts are 3 CRITICAL, 5 WARNING and 4 OK.

## Data and processing assumptions

- NASA GISS monthly temperature is a processed satellite + weather-station tabular product; the website does not claim raw satellite-image processing.
- NOAA Mauna Loa CO₂ and CPC ONI are stored in the monthly climate collection. OWID annual emissions are stored in `annual_ghg`.
- Pandas/scikit-learn and MongoDB are the approved implementation for this project. Hadoop/HDFS/MapReduce/Impala are excluded from scope; no Hadoop installation is required.
- Chart.js provides the Tableau-style dashboard. RStudio is not used; analysis is in Python. JSON and NetCDF-derived tabular exports can be added by extending the loader mapping.
- The Live Monitor fetches current model-based weather separately from replaying stored monthly global climate observations; the replay quarantines a sudden point-to-point jump for demonstration.
- The Admin retrain control executes `scripts/retrain_model.py` against the cleaned CSV, then reloads the deployment model after an atomic write. The original pickle remains intact if retraining fails.
- Nature photography in the landing/dashboard design is loaded from Unsplash URLs; the website remains functional if an image host is unavailable.

## Security, reliability and scaling

- Keep Atlas URI, `SECRET_KEY`, and seed passwords in `.env`; `.env` is git-ignored. The example file contains placeholders only. Never log a password or connection string.
- Atlas provides encryption at rest; its SRV connection uses TLS in transit. Store only account data needed for access and user-owned feedback. Analysts can read only their own feedback; Admin routes are role-protected.
- Use a strong random secret, HTTPS in production, secure session cookies, and unique account passwords. Change seed passwords after first sign-in.
- Target 99% availability during demonstration periods; communicate maintenance in advance. If MongoDB is unavailable, protected pages show a friendly retry message. A missing model disables prediction only.
- On Linux, configure cron to run `scripts/run_backup.sh` once a week; it uses the project virtual environment to run `scripts/export_backup.py` from the project folder.
- Each run saves collection JSON files under `backups/backup_<UTC timestamp>/`; keep copies separately from the application computer.
- Atlas automated snapshots are a paid extra and are not required by the SRS. The reviewed AWS M30 change ($0.51/hour) plus backup storage was cancelled; the project remains on Free with Atlas snapshots off.
- The application uses signed client-side sessions and can run as multiple Flask/Gunicorn instances behind a TLS reverse proxy/load balancer. MongoDB Atlas cluster capacity can be scaled separately.

## SRS traceability

| SRS item | Implementation |
|---|---|
| FR-1 Auth/RBAC/audit | `/login`, `/logout`, `login_required`, `admin_required`, `audit`, hashed users |
| FR-2 Ingestion | `scripts/load_data.py`: CSV validation, row reports, natural-key upserts, source labels |
| FR-3 Storage | MongoDB `earthscape` collections and indexes in `db.py`; HDFS is outside approved scope |
| FR-4 Processing display | `/analysis`: correlation, residual metrics/months, ONI, Arctic/Tropics/sea-ice results; missing values are handled by the loader |
| FR-5 Live data and replay | `/live`, `/api/live_weather` (30-second Open-Meteo current feed), `/api/live_data` (separate stored-month replay and quarantine queue) |
| FR-6 Prediction/models | `/predict`, `/forecast`, `/models`; selected horizon, ensemble + interval, stored fallback, and Admin-triggered local retraining |
| FR-7 Visualization | `/dashboard`, `/api/chart/history`, `/api/chart/forecast`; KPI, history, CO₂, comparison, forecast and annual GHG charts; filters and line/bar toggle |
| FR-8 Alerts and notifications | `alerts.py`, `/alerts`, `/threshold`, `/api/notifications`; changed severe alerts notify active users in-app, bell polling/unread badge/toast/mark-read |
| FR-9 Feedback | `/feedback` user-owned inbox; `/admin/feedback` status filtering/reply/close |
| FR-10 Deliverable support | This README, `USER_GUIDE.md`, test-data description and demo script below |
| NFR-1 Performance | Startup model loading, indexes, paginated explorer, bounded lists, chart JSON APIs, process-local KPI/forecast cache invalidated by data revision and threshold |
| NFR-2 Monitoring | Admin-only `/health` and `/api/health_metrics`; psutil CPU/RAM/disk/uptime, average request timing and bounded rolling CPU/RAM chart |
| NFR-3 Security | Environment-only secrets, password hashes, CSRF, server-side roles, input bounds |
| NFR-4 Reliability | Friendly database/model errors, Atlas backup note, local JSON export script |
| NFR-5 Scalability | Signed stateless sessions, Gunicorn/reverse-proxy and Atlas scale guidance; Hadoop is not used |
| NFR-6 Compliance | Source units/baseline labelled; data loader separated from web routes; Open-Meteo attribution and model-derived data limitation shown |
| NFR-7 Documentation | Installation, assumptions, schema, FAQ/user guide, flows and traceability |
| NFR-8 Usability | Responsive Bootstrap layout, role badge, flash feedback and consistent alert colors |

## Test data and acceptance checklist

The supplied training sources include 1,762 NASA temperature months (1880–2026), 823 NOAA MLO CO₂ observations, and the original OWID file (56,269 rows × 79 columns). The app-ready OWID output contains 44,008 country/year rows with CO₂ or total GHG. CPC ONI supplies 921 months through 2026-09 plus the notebook's one-month forward fill; NSIDC adds 576 Arctic extent months. The model's ONI lag features are populated. Its verified 12-month output is tabulated above. At threshold 1.50, the stored forecast yields 3/5/4 alert counts. The seeded demo usernames are `earthscape_admin` and `earthscape_analyst`; their passwords are read from local `.env` and are never printed by the seed script.

Acceptance walkthrough: Admin sign in → dashboard charts → run horizon prediction → change threshold and inspect regenerated alert counts → acknowledge an alert → reply to feedback → view health → log out → Analyst sign in → submit feedback → attempt `/threshold` and `/users` and receive 403. Also check the stored forecast table, missing-model prediction message and friendly database-disconnected page.

## Demo video outline

1. Sign in as Admin; tour overview and source units.
2. Run a prediction and show the interval, then open the 12-month forecast.
3. Change the threshold; show the new alert levels and counts.
4. Reply to a feedback request and show the health page.
5. Log out; sign in as Analyst; submit feedback and show the blocked threshold page.

Recorded walkthrough: [`deliverables/demo_walkthrough.mp4`](deliverables/demo_walkthrough.mp4). It demonstrates the Admin dashboard, a live prediction, forecast, threshold change and regenerated alerts, analysis/model pages, feedback reply, then the Analyst feedback flow and blocked Admin-only threshold route. The demo threshold and temporary feedback are cleaned up after recording; the stored threshold is restored to 1.50 with 3/5/4 alert counts. The SRS implementation matrix is in [`deliverables/SRS_IMPLEMENTATION_REPORT.md`](deliverables/SRS_IMPLEMENTATION_REPORT.md).

Responsive browser QA: every Admin page was opened at 1440, 1024, 768, and 390 px widths; every Analyst page was opened at 390 px. No horizontal overflow or route failures were found. Dashboard screenshots are in `deliverables/qa/`.

## Flow diagrams

```mermaid
flowchart TD
  A[NASA, NOAA, ONI, OWID sources] --> B[Cleaned notebook CSV outputs]
  B --> C[Validated upsert loader]
  C --> D[(MongoDB Atlas website collections)]
  A --> P[Notebook PySpark and model workflow]
  P --> M[Saved champion v3_direct]
  D --> W[Flask climate portal]
  M --> W
  W --> V[Dashboard, explorer, analysis, prediction, alerts]
  V --> U[Admin and Analyst]
  U --> F[Feedback to Admin]
```

```mermaid
flowchart TD
  A[Open portal] --> B{Signed in?}
  B -- No --> C[Login]
  C --> D[Verify hashed credentials]
  D --> E{Valid and active?}
  E -- No --> C
  E -- Yes --> F[Create signed session]
  F --> G{Role}
  G -- Admin --> H[Full workspace and admin controls]
  G -- Analyst --> I[Read and analyst actions]
  I --> J{Admin-only URL?}
  J -- Yes --> K[403 Access denied]
```

```mermaid
flowchart TD
  A[Select horizon 1–12] --> B{Model loaded?}
  B -- No --> C[Show model error]
  B -- Yes --> D[Read latest temperature and ONI]
  D --> E{Features available?}
  E -- No --> F[Show matching stored forecast]
  E -- Yes --> G[Build direct horizon feature row]
  G --> H[Average Ridge, RF, GB deviations]
  H --> I[Add baseline and interval]
  I --> J[Classify alert and display]
```

```mermaid
flowchart TD
  A[12 stored forecast months] --> B[Read threshold T]
  B --> C{Forecast F ≥ T?}
  C -- Yes --> D[CRITICAL]
  C -- No --> E{F ≥ 0.9 × T?}
  E -- Yes --> F[WARNING]
  E -- No --> G[OK]
  D --> H[Replace alerts by month]
  F --> H
  G --> H
  H --> I[Dashboard and Alerts page]
  I --> J[Admin may acknowledge]
```

```mermaid
flowchart TD
  A[Analyst or Admin submits feedback] --> B[Save as open]
  B --> C[Admin reads inbox]
  C --> D{Reply or close?}
  D -- Reply --> E[Save reply and replied status]
  D -- Close --> F[Save closed status]
  E --> G[Owner sees status and reply]
  F --> G
```

```mermaid
flowchart TD
  A[Admin changes threshold] --> B[Validate positive value]
  B --> C[Save settings]
  C --> D[Regenerate alerts for all months]
  D --> E[Write audit event]
  E --> F[Show updated severity counts]
```

```mermaid
flowchart LR
  Admin[Admin] --> System[EarthScape Climate Analytics]
  Analyst[Analyst] --> System
  Sources[NASA, NOAA, ONI, OWID, NSIDC] --> System
  System --> Mongo[(MongoDB collections)]
  System --> Model[(Saved model files)]
  System --> Admin
  System --> Analyst
  Analyst -->|Feedback| System
```

```mermaid
flowchart TD
  A[Open portal] --> B{Signed in?}
  B -- No --> C[Login with hashed password check]
  C --> D{Valid and active?}
  D -- No --> C
  D -- Yes --> E[Signed session]
  E --> F{Role}
  F -- Admin --> G[All admin and viewer actions]
  F -- Analyst --> H[Viewer and feedback actions]
  H --> I{Admin-only route?}
  I -- Yes --> J[403 Access Denied]
```

```mermaid
flowchart TD
  A[Prediction request] --> B{Model loaded?}
  B -- No --> X[Prediction-only model error]
  B -- Yes --> C[Read latest monthly climate + ONI]
  C --> D{Features available?}
  D -- No --> E[Show matching stored forecast]
  D -- Yes --> F[Read model cols and build feature row]
  F --> G[Average Ridge, RF and GB for horizon]
  G --> H[Add base; apply interval half-width]
  E --> I[Classify using current threshold]
  H --> I
  I --> J[Display forecast and alert level]
```

```mermaid
flowchart TD
  A[12 stored forecast months] --> B[Read alert threshold T]
  B --> C{F >= T?}
  C -- Yes --> D[CRITICAL]
  C -- No --> E{F >= 0.9 x T?}
  E -- Yes --> F[WARNING]
  E -- No --> G[OK]
  D --> H[Replace monthly alerts]
  F --> H
  G --> H
  H --> I[Dashboard and Alerts page; Admin may acknowledge]
```
