# EarthScape Climate Agency — SRS Implementation Report

## Scope decision

The approved project uses Flask, MongoDB, pandas, scikit-learn and the supplied
climate datasets. Hadoop, HDFS, MapReduce and Impala are excluded from scope;
they are not installed, required or claimed by this implementation.

## Requirement matrix

| SRS area | Implementation evidence | Status |
|---|---|---|
| Authentication and authorization | `/login`, hashed passwords, Admin/Analyst server-side decorators, audit log | Complete |
| Data ingestion | Validated CSV/JSON upload, NASA/NOAA/ONI/OWID/NSIDC loaders, optional NetCDF and daily weather fetch | Complete within approved data sources |
| Data storage | MongoDB `earthscape`, natural-key upserts, indexes, audit and dataset collections | Complete; MongoDB is the approved storage |
| Data processing | pandas cleaning, missing-value handling, residual anomaly method, correlations, ENSO and Arctic summaries | Complete |
| Live/streaming view | Open-Meteo current feed, 30-second browser refresh, stored observation replay and quarantine queue | Complete for the approved model-based live feed |
| Machine learning | 12-horizon direct ensemble, intervals, prediction fallback, model metrics and Admin refresh | Complete |
| Visualization | Responsive dashboard, history/CO₂/GHG/forecast charts, analysis cards and filters | Complete |
| Alerts | Configurable threshold, CRITICAL/WARNING/OK classification, acknowledgement and in-app notifications | Complete |
| Feedback/support | User-owned requests, Admin reply/filter/close workflow | Complete |
| Performance | Indexes, bounded queries, in-memory dashboard/forecast cache and request timing | Complete |
| Security | Environment secrets, password hashes, CSRF, role checks, secure cookies and TLS Atlas URI | Complete for local deployment |
| Reliability and backup | Friendly failure pages, weekly local JSON export, backup instructions | Complete for local deployment |
| Scaling | Gunicorn/reverse-proxy deployment guidance, stateless signed sessions, Atlas scaling guidance | Complete as deployment configuration |
| Documentation | README, user guide, flow diagrams, demo video, this report and QA screenshots | Complete |

## Model refresh workflow

1. Load new cleaned rows with `python scripts/load_data.py`.
2. An Admin selects **Model performance → Refresh model**, or runs
   `scripts/run_retrain.sh` on Linux.
3. `scripts/retrain_model.py` fits Ridge, Random Forest and Gradient Boosting
   for horizons 1–12 using the C_B+ENSO feature contract.
4. The pickle and metadata are written atomically. The Flask process reloads the
   new files only after both writes succeed.

## Verification checklist

- Admin and Analyst login and route restrictions.
- Historical explorer, dashboard charts, forecast intervals and prediction fallback.
- Current weather feed plus historical replay/quarantine behavior.
- Threshold change, alert regeneration, acknowledgement and notification read state.
- Dataset upload preview, validation, confirmation and owner/admin deletion.
- Feedback submission, reply and close workflow.
- Health metrics, cache invalidation after data load, local weekly backup and model refresh.

## Known boundary

Atlas continuous snapshots are a paid infrastructure option and are not an SRS
requirement. The project uses the local scheduled JSON export documented in the
README; no paid Atlas upgrade is needed.
