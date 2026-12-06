"""
EarthScape Climate Agency — Main Flask Application
All routes, authentication, prediction logic, and admin features.
"""

import csv
import io
import json
import math
import os
import copy
import threading
import time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import g

import numpy as np
import pandas as pd
from bson import ObjectId
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from alerts import classify, regenerate_alerts
from config import Config
from db import close_db, get_db
from model_loader import (
    COLS,
    FEATURE_COLS,
    HALF,
    HS,
    META_READY,
    METADATA,
    MODEL_READY,
    MODELS,
    reload_models,
)
from live_weather import LOCATIONS, fetch_current_weather

try:
    import psutil
except ImportError:  # Optional at runtime; the health page reports N/A without it.
    psutil = None

# Suppress sklearn version warnings
warnings.filterwarnings("ignore")

# ==========================================================================
# App factory
# ==========================================================================
app = Flask(__name__)
if not Config.SECRET_KEY:
    raise RuntimeError("SECRET_KEY must be configured in the environment before starting EarthScape.")
app.secret_key = Config.SECRET_KEY
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_ENV") == "production"
csrf = CSRFProtect(app)

# Small process-local cache for repeated dashboard and forecast reads. The loader
# bumps dataset_revision after each import; threshold is part of the key so a
# threshold change cannot reuse a stale forecast classification.
_MEMORY_CACHE = {}
_MEMORY_CACHE_LOCK = threading.RLock()
_MEMORY_CACHE_LIMIT = 16
_LIVE_WEATHER_CACHE = {}
_LIVE_WEATHER_CACHE_LOCK = threading.RLock()
_LIVE_WEATHER_CACHE_SECONDS = 25
_APP_STARTED_MONOTONIC = time.monotonic()
_RETRAIN_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# Teardown
# ---------------------------------------------------------------------------
@app.teardown_appcontext
def _teardown(exc):  # noqa: ARG001
    pass  # connection pooling — close_db() called at shutdown only


# ==========================================================================
# Helpers / Decorators
# ==========================================================================

def _now():
    return datetime.now(timezone.utc)


def _audit(db, action, user=None, detail=""):
    """Write an audit-log entry."""
    if db is None:
        return
    db.audit.insert_one({
        "username": user or session.get("username", "system"),
        "action": action,
        "details": detail,
        "timestamp": _now(),
    })


def _cached_value(db, key, builder):
    """Return a cached value, evicting old keys when the small cache fills."""
    with _MEMORY_CACHE_LOCK:
        if key in _MEMORY_CACHE:
            return copy.deepcopy(_MEMORY_CACHE[key])
    value = builder()
    with _MEMORY_CACHE_LOCK:
        _MEMORY_CACHE[key] = copy.deepcopy(value)
        while len(_MEMORY_CACHE) > _MEMORY_CACHE_LIMIT:
            _MEMORY_CACHE.pop(next(iter(_MEMORY_CACHE)))
    return value


def _data_revision(db):
    """Read the latest data-load audit time without adding a settings document."""
    revision = db.audit.find_one(
        {"action": "data_load"}, {"_id": 0, "timestamp": 1}, sort=[("timestamp", -1)]
    )
    return revision.get("timestamp", "initial") if revision else "initial"


def _dashboard_data(db, threshold):
    """Cache stable dashboard KPIs and bounded chart data by data generation."""
    key = ("dashboard", _data_revision(db), round(float(threshold), 6))

    def build():
        total_records = db.monthly_climate.count_documents({})
        latest = db.monthly_climate.find_one(sort=[("year", -1), ("month", -1)])
        latest_co2_doc = db.monthly_climate.find_one(
            {"co2_ppm": {"$ne": None}}, sort=[("year", -1), ("month", -1)]
        )
        return {
            "total_records": total_records,
            "latest_anomaly": latest.get("temp_anomaly", "N/A") if latest else "N/A",
            "latest_co2": latest_co2_doc.get("co2_ppm", "N/A") if latest_co2_doc else "N/A",
            "latest_co2_month": (
                f"{latest_co2_doc['year']:04d}-{latest_co2_doc['month']:02d}"
                if latest_co2_doc else ""
            ),
            "forecast_count": db.forecast.count_documents({}),
            "next_forecast": db.forecast.find_one(sort=[("month", 1)]) or {},
            "ghg_records": list(db.annual_ghg.find(
                {"country": "World"}, {"_id": 0}
            ).sort("year", 1).limit(500)),
        }

    return _cached_value(db, key, build)


def _forecast_data(db, threshold):
    """Cache stored forecast rows and their threshold-dependent alert levels."""
    key = ("forecast", _data_revision(db), round(float(threshold), 6))

    def build():
        rows = list(db.forecast.find({}, {"_id": 0}).sort([("month", 1)]))
        for row in rows:
            row["level"] = classify(row.get("forecast", 0), threshold)
        return rows

    return _cached_value(db, key, build)


@app.before_request
def _start_request_timer():
    g.request_started = datetime.now(timezone.utc)


@app.after_request
def _record_request_time(response):
    """Persist route timing for lightweight application-level monitoring."""
    started = getattr(g, "request_started", None)
    if started and request.endpoint not in {"static", "health", "health_metrics"}:
        try:
            db = get_db()
            if db is not None:
                elapsed_ms = round((datetime.now(timezone.utc) - started).total_seconds() * 1000, 2)
                db.audit.insert_one({
                    "username": session.get("username", "anonymous"),
                    "action": "request_timing",
                    "details": {"endpoint": request.endpoint, "method": request.method,
                                "status": response.status_code, "duration_ms": elapsed_ms},
                    "timestamp": _now(),
                })
        except Exception:
            app.logger.exception("Unable to record request timing")
    return response


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "warning")
            return redirect(url_for("login"))
        if session.get("role") != "admin":
            abort(403)
        return f(*args, **kwargs)
    return decorated


def analyst_or_admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "warning")
            return redirect(url_for("login"))
        if session.get("role") not in {"admin", "analyst"}:
            abort(403)
        return f(*args, **kwargs)
    return decorated


# ==========================================================================
# Error Handlers
# ==========================================================================

@app.errorhandler(403)
def forbidden(e):  # noqa: ARG001
    return render_template("403.html"), 403


@app.errorhandler(404)
def not_found(e):  # noqa: ARG001
    return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(e):  # noqa: ARG001
    return render_template("500.html"), 500


def _db_or_error():
    """Return db handle or render a friendly error page and return None."""
    db = get_db()
    if db is None:
        app.logger.error("MongoDB connection unavailable")
        return None
    return db


# ==========================================================================
# AUTH ROUTES
# ==========================================================================

@app.route("/")
def home():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("home.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = _db_or_error()
        if db is None:
            flash("Database connection failed, please try again later.", "danger")
            return render_template("login.html")

        user = db.users.find_one({"username": username})
        pw_hash = user.get("password_hash") if user else None
        is_active = user.get("is_active", False) if user else False
        if user and is_active and pw_hash and check_password_hash(pw_hash, password):
            role = (user.get("role") or "").strip().lower()
            if role not in {"admin", "analyst"}:
                flash("Account disabled, contact Admin", "danger")
                return render_template("login.html")
            session["user_id"] = str(user["_id"])
            session["username"] = user["username"]
            session["role"] = role
            _audit(db, "login", username)
            flash(f"Welcome back, {username}!", "success")
            return redirect(url_for("dashboard"))
        else:
            flash("Invalid username or password.", "danger")
    return render_template("login.html")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    db = get_db()
    username = session.get("username", "unknown")
    if db is not None:
        _audit(db, "logout", username)
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))


# ==========================================================================
# DASHBOARD & DATA ROUTES
# ==========================================================================

@app.route("/dashboard")
@login_required
def dashboard():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    settings = db.settings.find_one({"key": "alert_threshold"}) or {"value": Config.DEFAULT_THRESHOLD}
    threshold = float(settings["value"])
    cached = _dashboard_data(db, threshold)

    # Alert summary
    alert_counts = {"CRITICAL": 0, "WARNING": 0, "OK": 0}
    for a in db.alerts.find({}):
        lvl = a.get("level", "OK")
        alert_counts[lvl] = alert_counts.get(lvl, 0) + 1
    active_critical = db.alerts.count_documents({"level": "CRITICAL", "acknowledged": False})

    recent_alerts = list(db.alerts.find({}).sort([("month", -1)]).limit(5))

    return render_template(
        "dashboard.html",
        total_records=cached["total_records"],
        latest_anomaly=cached["latest_anomaly"],
        latest_co2=cached["latest_co2"],
        latest_co2_month=cached["latest_co2_month"],
        alert_counts=alert_counts,
        active_critical=active_critical,
        forecast_count=cached["forecast_count"],
        next_forecast=cached["next_forecast"],
        threshold=threshold,
        recent_alerts=recent_alerts,
        years=list(range(1880, 2027)),
        ghg_records=cached["ghg_records"],
    )


@app.route("/api/chart/history")
@login_required
def api_chart_history():
    db = _db_or_error()
    if db is None:
        return jsonify({"error": "DB unavailable"}), 503

    start_year = request.args.get("start_year", 1880, type=int)
    end_year = request.args.get("end_year", 2026, type=int)
    if not 1700 <= start_year <= end_year <= 2200:
        return jsonify({"error": "Invalid year range."}), 400

    query = {"year": {"$gte": start_year, "$lte": end_year}}
    docs = list(
        db.monthly_climate.find(query, {"_id": 0})
        .sort([("year", 1), ("month", 1)])
    )

    labels, temps, co2s = [], [], []
    for d in docs:
        labels.append(f"{d.get('year')}-{d.get('month', 1):02d}")
        temps.append(d.get("temp_anomaly"))
        co2s.append(d.get("co2_ppm"))

    return jsonify({
        "labels": labels,
        "temp_anomaly": temps,
        "co2": co2s,
        "co2_ppm": co2s,
        "is_anomaly": [bool(d.get("is_anomaly", False)) for d in docs],
    })


@app.route("/api/chart/forecast")
@login_required
def api_chart_forecast():
    db = _db_or_error()
    if db is None:
        return jsonify({"error": "DB unavailable"}), 503

    # Threshold
    settings = db.settings.find_one({"key": "alert_threshold"})
    threshold = float(settings["value"]) if settings else Config.DEFAULT_THRESHOLD
    forecasts = _forecast_data(db, threshold)

    labels, values, lowers, uppers = [], [], [], []
    for fc in forecasts:
        labels.append(str(fc.get("month", ""))[:7])
        val = float(fc.get("forecast", 0))
        values.append(val)
        lowers.append(float(fc.get("lower", val)))
        uppers.append(float(fc.get("upper", val)))

    return jsonify({
        "labels": labels,
        "forecast": values,
        "lower": lowers,
        "upper": uppers,
        "threshold": threshold,
    })


@app.route("/explorer")
@login_required
def explorer():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    page = request.args.get("page", 1, type=int)
    year_filter = request.args.get("year", None, type=int)

    query = {}
    if year_filter:
        query["year"] = year_filter

    total = db.monthly_climate.count_documents(query)
    total_pages = max(1, math.ceil(total / Config.PAGE_SIZE))
    page = max(1, min(page, total_pages))
    skip = (page - 1) * Config.PAGE_SIZE

    docs = list(
        db.monthly_climate.find(query, {"_id": 0})
        .sort([("year", -1), ("month", -1)])
        .skip(skip)
        .limit(Config.PAGE_SIZE)
    )

    # Distinct years for filter dropdown
    years = sorted(db.monthly_climate.distinct("year"), reverse=True)

    return render_template(
        "explorer.html",
        records=docs,
        page=page,
        total_pages=total_pages,
        year_filter=year_filter,
        years=years,
        total=total,
        total_records=total,
    )


# ==========================================================================
# ANALYSIS & LIVE ROUTES
# ==========================================================================

@app.route("/analysis")
@login_required
def analysis():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    # Pull processing results from the analysis collection (or compute on the fly)
    results = db.analysis_results.find_one({"key": "latest"}) or {}

    # Correlations
    docs = list(db.monthly_climate.find(
        {"temp_anomaly": {"$ne": None}, "co2_ppm": {"$ne": None}},
        {"_id": 0, "temp_anomaly": 1, "co2_ppm": 1}
    ))
    corr = None
    if len(docs) > 10:
        temps = [d["temp_anomaly"] for d in docs]
        co2s = [d["co2_ppm"] for d in docs]
        corr = round(float(np.corrcoef(temps, co2s)[0, 1]), 4)

    # Anomaly stats
    anomalies = list(db.monthly_climate.find(
        {"is_anomaly": True}, {"_id": 0, "year": 1, "month": 1, "date": 1,
                               "temp_anomaly": 1, "anomaly_method": 1}
    ).sort([("date", -1)]).limit(100))
    anomaly_count = db.monthly_climate.count_documents({"is_anomaly": True})
    ghg = list(db.annual_ghg.find({"country": "World"}).sort("year", 1))
    ghg_summary = {
        "first_year": ghg[0].get("year") if ghg else None,
        "last_year": ghg[-1].get("year") if ghg else None,
        "first_total": ghg[0].get("total_ghg") if ghg else None,
        "last_total": ghg[-1].get("total_ghg") if ghg else None,
    }

    # ENSO summary
    enso_docs = list(db.monthly_climate.find(
        {"oni": {"$ne": None}},
        {"_id": 0, "oni": 1}
    ).sort([("year", -1), ("month", -1)]).limit(60))
    oni_values = [d["oni"] for d in enso_docs if d.get("oni") is not None]
    enso_summary = {}
    if oni_values:
        enso_summary = {
            "latest_oni": oni_values[0] if oni_values else None,
            "avg_oni_5yr": round(float(np.mean(oni_values)), 3),
            "max_oni_5yr": round(float(max(oni_values)), 3),
            "min_oni_5yr": round(float(min(oni_values)), 3),
            "el_nino_months": sum(1 for v in oni_values if v >= 0.5),
            "la_nina_months": sum(1 for v in oni_values if v <= -0.5),
        }

    # Arctic summary (from SRS FR-4: Arctic 0.656 °C/decade vs Tropics 0.158 °C/decade)
    arctic_summary = results.get("arctic_summary", {
        "arctic_rate": 0.656,
        "tropics_rate": 0.158,
        "sea_ice_skill": 0.53,
    })
    arctic_records = list(db.arctic_ice.find({}, {"_id": 0}).sort("month", 1).limit(1000))

    spark_summary = {
        "total_records": "1,762",
        "date_range": "1880-01 → 2026-10",
        "columns": 12,
        "missing_filled": "Interpolation & spline (0 dropped rows)",
        "sources": "NASA GISS, NOAA CO2, OWID GHG, CPC ONI",
    }

    selected_city = request.args.get("city", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    city_analysis = _get_city_analysis_data(db, selected_city, start_date, end_date)

    return render_template(
        "analysis.html",
        correlation=corr,
        anomaly_count=anomaly_count,
        enso_summary=enso_summary,
        arctic_summary=arctic_summary,
        arctic_records=arctic_records,
        ghg_summary=ghg_summary,
        anomalies=anomalies,
        spark_summary=spark_summary,
        results=results,
        city_analysis=city_analysis,
    )


def _get_city_analysis_data(db, selected_city="", start_date="", end_date=""):
    """Build city-wise statistics, chart series, comparison table, and anomaly flags from uploaded climate_data."""
    cities = sorted(c for c in db.climate_data.distinct("city") if c)
    if not cities:
        return {"has_data": False, "cities": []}

    city = selected_city if selected_city in cities else cities[0]

    # City-wide average temperature (used for the >10 C anomaly rule and comparison table)
    comparison_pipeline = [
        {
            "$group": {
                "_id": "$city",
                "avg_temp": {"$avg": "$temperature"},
                "max_temp": {"$max": "$temperature"},
                "min_temp": {"$min": "$temperature"},
                "total_rainfall": {"$sum": "$rainfall"},
                "avg_humidity": {"$avg": "$humidity"},
                "avg_wind_speed": {"$avg": "$wind_speed"},
                "avg_air_quality": {"$avg": "$air_quality"},
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"_id": 1}},
    ]
    comparison = []
    city_overall_avg = None
    for item in db.climate_data.aggregate(comparison_pipeline):
        avg_t = round(float(item["avg_temp"]), 2)
        if item["_id"] == city:
            city_overall_avg = avg_t
        comparison.append({
            "city": item["_id"],
            "avg_temp": avg_t,
            "max_temp": round(float(item["max_temp"]), 2),
            "min_temp": round(float(item["min_temp"]), 2),
            "total_rainfall": round(float(item["total_rainfall"]), 2),
            "avg_humidity": round(float(item["avg_humidity"]), 2),
            "avg_wind_speed": _rounded_optional(item.get("avg_wind_speed")),
            "avg_air_quality": _rounded_optional(item.get("avg_air_quality")),
            "count": int(item["count"]),
        })

    comparison_chart = {
        "cities": [row["city"] for row in comparison],
        "wind_speeds": [row["avg_wind_speed"] for row in comparison],
        "air_qualities": [row["avg_air_quality"] for row in comparison],
    }

    query = {"city": city}
    date_filter = {}
    if start_date:
        date_filter["$gte"] = start_date
    if end_date:
        date_filter["$lte"] = end_date
    if date_filter:
        query["date"] = date_filter

    raw_rows = list(db.climate_data.find(query, {"_id": 0}).sort("date", 1))
    if not raw_rows:
        return {
            "has_data": True,
            "cities": cities,
            "selected_city": city,
            "start_date": start_date,
            "end_date": end_date,
            "effective_start": start_date or "—",
            "effective_end": end_date or "—",
            "summary": None,
            "rows": [],
            "anomalies": [],
            "comparison": comparison,
            "comparison_chart": comparison_chart,
            "chart": {"dates": [], "temperatures": [], "rainfall": []},
        }

    temps = [float(r["temperature"]) for r in raw_rows]
    hums = [float(r["humidity"]) for r in raw_rows]
    rains = [float(r["rainfall"]) for r in raw_rows]
    winds = [float(r["wind_speed"]) for r in raw_rows if _numeric_optional(r.get("wind_speed")) is not None]
    air_values = [float(r["air_quality"]) for r in raw_rows if _numeric_optional(r.get("air_quality")) is not None]

    avg_temp = round(sum(temps) / len(temps), 2)
    baseline_avg = city_overall_avg if city_overall_avg is not None else avg_temp
    summary = {
        "avg_temp": avg_temp,
        "max_temp": round(max(temps), 2),
        "min_temp": round(min(temps), 2),
        "total_rainfall": round(sum(rains), 2),
        "avg_humidity": round(sum(hums) / len(hums), 2),
        "avg_wind_speed": _rounded_optional(sum(winds) / len(winds) if winds else None),
        "avg_air_quality": _rounded_optional(sum(air_values) / len(air_values) if air_values else None),
        "record_count": len(raw_rows),
    }

    annotated_rows = []
    anomalies = []
    for r in raw_rows:
        temp_val = float(r["temperature"])
        diff = abs(temp_val - baseline_avg)
        is_unusual = diff > 10.0
        row_item = {
            "date": r["date"],
            "city": r["city"],
            "temperature": round(temp_val, 2),
            "humidity": round(float(r["humidity"]), 2),
            "rainfall": round(float(r["rainfall"]), 2),
            "wind_speed": _rounded_optional(r.get("wind_speed")),
            "air_quality": _rounded_optional(r.get("air_quality")),
            "diff_from_avg": round(diff, 2),
            "is_unusual": is_unusual,
            "status": "Unusual Record" if is_unusual else "Normal",
        }
        annotated_rows.append(row_item)
        if is_unusual:
            anomalies.append(row_item)

    return {
        "has_data": True,
        "cities": cities,
        "selected_city": city,
        "start_date": start_date,
        "end_date": end_date,
        "effective_start": raw_rows[0]["date"],
        "effective_end": raw_rows[-1]["date"],
        "baseline_avg": baseline_avg,
        "summary": summary,
        "rows": annotated_rows,
        "anomalies": anomalies,
        "comparison": comparison,
        "comparison_chart": comparison_chart,
        "chart": {
            "dates": [r["date"] for r in annotated_rows],
            "temperatures": [r["temperature"] for r in annotated_rows],
            "rainfall": [r["rainfall"] for r in annotated_rows],
        },
    }


def _numeric_optional(value):
    """Return a finite optional measurement, preserving missing values as None."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _rounded_optional(value):
    number = _numeric_optional(value)
    return round(number, 2) if number is not None else None


def _pdf_optional(value):
    """Format optional values with a PDF-safe em dash for missing measurements."""
    return str(value) if value is not None else chr(0x97)


def _export_report_data():
    db = _db_or_error()
    if db is None:
        return None, (render_template("error.html", message="Database connection failed, please try again later."), 500)
    city = request.args.get("city", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    data = _get_city_analysis_data(db, city, start_date, end_date)
    if not data.get("has_data") or not data.get("summary"):
        flash("No uploaded climate data available for the selected city/date range.", "warning")
        return None, redirect(url_for("analysis"))
    return data, None


@app.route("/analysis/export/csv")
@login_required
def export_analysis_csv():
    data, err_resp = _export_report_data()
    if err_resp is not None:
        return err_resp

    s = data["summary"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["EarthScape Climate Agency - City Analysis Report"])
    writer.writerow(["City", data["selected_city"]])
    writer.writerow(["Date Range", f"{data['effective_start']} to {data['effective_end']}"])
    writer.writerow(["Average Temperature (C)", s["avg_temp"]])
    writer.writerow(["Maximum Temperature (C)", s["max_temp"]])
    writer.writerow(["Minimum Temperature (C)", s["min_temp"]])
    writer.writerow(["Average Humidity (%)", s["avg_humidity"]])
    writer.writerow(["Average Wind Speed", s["avg_wind_speed"] if s["avg_wind_speed"] is not None else "—"])
    writer.writerow(["Average Air Quality", s["avg_air_quality"] if s["avg_air_quality"] is not None else "—"])
    writer.writerow(["Total Rainfall (mm)", s["total_rainfall"]])
    writer.writerow(["Detected Anomalies (>10 C from city avg)", len(data["anomalies"])])
    writer.writerow([])
    writer.writerow(["City Comparison"])
    writer.writerow(["City", "Avg Temperature (C)", "Max Temperature (C)", "Min Temperature (C)", "Total Rainfall (mm)", "Avg Humidity (%)", "Avg Wind Speed", "Avg Air Quality", "Records"])
    for row in data["comparison"]:
        writer.writerow([
            row["city"], row["avg_temp"], row["max_temp"], row["min_temp"],
            row["total_rainfall"], row["avg_humidity"],
            row["avg_wind_speed"] if row["avg_wind_speed"] is not None else "—",
            row["avg_air_quality"] if row["avg_air_quality"] is not None else "—",
            row["count"],
        ])
    writer.writerow([])
    writer.writerow(["Date", "City", "Temperature (C)", "Humidity (%)", "Rainfall (mm)", "Wind Speed", "Air Quality", "Status"])
    for r in data["rows"]:
        writer.writerow([
            r["date"], r["city"], r["temperature"], r["humidity"], r["rainfall"],
            r["wind_speed"] if r["wind_speed"] is not None else "—",
            r["air_quality"] if r["air_quality"] is not None else "—", r["status"],
        ])

    safe_city = secure_filename(data["selected_city"]) or "city"
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={safe_city}_climate_report.csv"},
    )


@app.route("/analysis/export/excel")
@login_required
def export_analysis_excel():
    data, err_resp = _export_report_data()
    if err_resp is not None:
        return err_resp

    import openpyxl

    wb = openpyxl.Workbook()
    ws_sum = wb.active
    ws_sum.title = "Summary"
    s = data["summary"]
    summary_rows = [
        ("EarthScape Climate Agency - City Analysis Report", ""),
        ("City", data["selected_city"]),
        ("Date Range", f"{data['effective_start']} to {data['effective_end']}"),
        ("Average Temperature (C)", s["avg_temp"]),
        ("Maximum Temperature (C)", s["max_temp"]),
        ("Minimum Temperature (C)", s["min_temp"]),
        ("Average Humidity (%)", s["avg_humidity"]),
        ("Average Wind Speed", s["avg_wind_speed"] if s["avg_wind_speed"] is not None else "—"),
        ("Average Air Quality", s["avg_air_quality"] if s["avg_air_quality"] is not None else "—"),
        ("Total Rainfall (mm)", s["total_rainfall"]),
        ("Detected Anomalies (>10 C from city avg)", len(data["anomalies"])),
    ]
    for row in summary_rows:
        ws_sum.append(list(row))

    ws_comparison = wb.create_sheet(title="City Comparison")
    ws_comparison.append(["City", "Avg Temperature (C)", "Max Temperature (C)", "Min Temperature (C)", "Total Rainfall (mm)", "Avg Humidity (%)", "Avg Wind Speed", "Avg Air Quality", "Records"])
    for row in data["comparison"]:
        ws_comparison.append([
            row["city"], row["avg_temp"], row["max_temp"], row["min_temp"],
            row["total_rainfall"], row["avg_humidity"],
            row["avg_wind_speed"] if row["avg_wind_speed"] is not None else "—",
            row["avg_air_quality"] if row["avg_air_quality"] is not None else "—",
            row["count"],
        ])

    ws_rows = wb.create_sheet(title="Records")
    ws_rows.append(["Date", "City", "Temperature (C)", "Humidity (%)", "Rainfall (mm)", "Wind Speed", "Air Quality", "Status"])
    for r in data["rows"]:
        ws_rows.append([
            r["date"], r["city"], r["temperature"], r["humidity"], r["rainfall"],
            r["wind_speed"] if r["wind_speed"] is not None else "—",
            r["air_quality"] if r["air_quality"] is not None else "—", r["status"],
        ])

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    safe_city = secure_filename(data["selected_city"]) or "city"
    return send_file(
        out,
        as_attachment=True,
        download_name=f"{safe_city}_climate_report.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/analysis/export/pdf")
@login_required
def export_analysis_pdf():
    data, err_resp = _export_report_data()
    if err_resp is not None:
        return err_resp

    from fpdf import FPDF

    s = data["summary"]
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "EarthScape Climate Agency - City Report", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(0, 7, f"City: {data['selected_city']}   |   Date Range: {data['effective_start']} to {data['effective_end']}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 8, "Summary Statistics", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    metrics = [
        f"Average Temperature: {s['avg_temp']} C",
        f"Maximum Temperature: {s['max_temp']} C",
        f"Minimum Temperature: {s['min_temp']} C",
        f"Average Humidity: {s['avg_humidity']} %",
        f"Average Wind Speed: {_pdf_optional(s['avg_wind_speed'])}",
        f"Average Air Quality: {_pdf_optional(s['avg_air_quality'])}",
        f"Total Rainfall: {s['total_rainfall']} mm",
    ]
    for line in metrics:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 8, "City Comparison", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 7)
    comparison_widths = [23, 25, 22, 22, 22, 22, 22, 22, 10]
    comparison_headers = ["City", "Avg Temp", "Max Temp", "Min Temp", "Rainfall", "Humidity", "Wind Speed", "Air Quality", "Records"]
    for width, header in zip(comparison_widths, comparison_headers):
        pdf.cell(width, 6, header, border=1)
    pdf.ln()
    pdf.set_font("Helvetica", "", 7)
    for row in data["comparison"]:
        values = [
            row["city"], row["avg_temp"], row["max_temp"], row["min_temp"], row["total_rainfall"],
            row["avg_humidity"], _pdf_optional(row["avg_wind_speed"]),
            _pdf_optional(row["avg_air_quality"]), row["count"],
        ]
        for width, value in zip(comparison_widths, values):
            pdf.cell(width, 6, str(value)[:15], border=1)
        pdf.ln()
    pdf.ln(3)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 8, "Detected Anomalies (>10 C from city average)", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    if data["anomalies"]:
        for a in data["anomalies"]:
            pdf.cell(
                0,
                6,
                f"Unusual Record: {a['date']} | {a['city']} | {a['temperature']} C ({a['diff_from_avg']} C from avg {data['baseline_avg']} C)",
                new_x="LMARGIN",
                new_y="NEXT",
            )
    else:
        pdf.cell(0, 6, "No unusual records detected.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 8, "Observations", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 9)
    col_widths = [23, 25, 22, 22, 22, 22, 22, 22]
    headers = ["Date", "City", "Temp (C)", "Humidity (%)", "Rain (mm)", "Wind", "Air", "Status"]
    for w, h in zip(col_widths, headers):
        pdf.cell(w, 7, h, border=1)
    pdf.ln()

    pdf.set_font("Helvetica", "", 9)
    for r in data["rows"]:
        vals = [
            r["date"], r["city"], str(r["temperature"]), str(r["humidity"]), str(r["rainfall"]),
            _pdf_optional(r["wind_speed"]), _pdf_optional(r["air_quality"]), r["status"],
        ]
        for w, v in zip(col_widths, vals):
            pdf.cell(w, 6, v[:20], border=1)
        pdf.ln()

    pdf_bytes = bytes(pdf.output())
    safe_city = secure_filename(data["selected_city"]) or "city"
    return send_file(
        io.BytesIO(pdf_bytes),
        as_attachment=True,
        download_name=f"{safe_city}_climate_report.pdf",
        mimetype="application/pdf",
    )


@app.route("/live")
@login_required
def live():
    return render_template("live.html")


@app.route("/api/live_data")
@login_required
def live_data():
    db = _db_or_error()
    if db is None:
        return jsonify({"records": []})
    recent = list(db.monthly_climate.find({}, {"_id": 0}).sort([("year", -1), ("month", -1)]).limit(36))
    recent.reverse()
    return jsonify({"records": recent})


@app.route("/api/live_weather")
@login_required
def live_weather():
    """Return and store the latest available current-weather observation."""
    city = request.args.get("city", "karachi").strip().lower()
    if city not in LOCATIONS:
        return jsonify({"error": "Choose a supported location."}), 400

    now = time.monotonic()
    with _LIVE_WEATHER_CACHE_LOCK:
        cached = _LIVE_WEATHER_CACHE.get(city)
        if cached and now - cached["cached_at"] < _LIVE_WEATHER_CACHE_SECONDS:
            return jsonify({**cached["data"], "status": "cached"})

    db = get_db()
    try:
        observation = fetch_current_weather(city)
        observation["fetched_at_utc"] = _now()
        if db is not None:
            try:
                db.live_weather.update_one(
                    {"city": city, "observed_at": observation["observed_at"]},
                    {"$set": observation},
                    upsert=True,
                )
            except Exception as exc:  # noqa: BLE001
                app.logger.warning("Current weather could not be stored (%s).", type(exc).__name__)
        with _LIVE_WEATHER_CACHE_LOCK:
            _LIVE_WEATHER_CACHE[city] = {"data": observation, "cached_at": time.monotonic()}
        return jsonify({**observation, "status": "live"})
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("Current weather refresh failed (%s).", type(exc).__name__)
        if db is not None:
            try:
                previous = db.live_weather.find_one({"city": city}, {"_id": 0}, sort=[("fetched_at_utc", -1)])
                if previous:
                    previous["status"] = "stale"
                    return jsonify(previous), 200
            except Exception as db_exc:  # noqa: BLE001
                app.logger.warning("Saved weather reading unavailable (%s).", type(db_exc).__name__)
        return jsonify({"error": "Current weather is temporarily unavailable. Try again later."}), 503


@app.route("/api/notifications")
@login_required
def notifications_api():
    """Return the signed-in user's recent in-app notifications."""
    db = _db_or_error()
    if db is None:
        return jsonify({"notifications": [], "unread_count": 0}), 503
    username = session.get("username", "")
    records = list(db.notifications.find(
        {"username": username},
        {"_id": 1, "month": 1, "level": 1, "message": 1, "created_at": 1, "read": 1},
    ).sort("created_at", -1).limit(30))
    unread_count = db.notifications.count_documents({"username": username, "read": False})
    for item in records:
        item["id"] = str(item.pop("_id"))
        created = item.get("created_at")
        item["created_at"] = created.isoformat() if hasattr(created, "isoformat") else str(created or "")
        item["month"] = str(item.get("month", ""))[:7]
    return jsonify({"notifications": records, "unread_count": unread_count})


@app.route("/api/notifications/read-all", methods=["POST"])
@login_required
def notifications_read_all():
    db = _db_or_error()
    if db is None:
        return jsonify({"error": "Database is temporarily unavailable."}), 503
    result = db.notifications.update_many(
        {"username": session.get("username", ""), "read": False},
        {"$set": {"read": True}},
    )
    return jsonify({"updated": result.modified_count})


def _health_snapshot(db):
    """Collect best-effort host and recent request metrics without failing the page."""
    metrics = {
        "cpu_percent": None, "ram_percent": None, "ram_used_mb": None, "ram_total_mb": None,
        "disk_percent": None, "disk_used_gb": None, "disk_total_gb": None,
        "uptime_seconds": round(time.monotonic() - _APP_STARTED_MONOTONIC),
        "avg_request_ms": None,
    }
    if psutil is not None:
        try:
            memory = psutil.virtual_memory()
            disk = psutil.disk_usage(os.path.abspath(os.sep))
            metrics.update({
                "cpu_percent": psutil.cpu_percent(interval=0.1),
                "ram_percent": memory.percent,
                "ram_used_mb": round(memory.used / (1024 ** 2), 1),
                "ram_total_mb": round(memory.total / (1024 ** 2), 1),
                "disk_percent": disk.percent,
                "disk_used_gb": round(disk.used / (1024 ** 3), 2),
                "disk_total_gb": round(disk.total / (1024 ** 3), 2),
            })
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("Host metrics unavailable (%s).", type(exc).__name__)
    if db is not None:
        try:
            timings = db.audit.find(
                {"action": "request_timing", "details.duration_ms": {"$type": "number"}},
                {"_id": 0, "details.duration_ms": 1},
            ).sort("timestamp", -1).limit(500)
            durations = [float(row["details"]["duration_ms"]) for row in timings]
            if durations:
                metrics["avg_request_ms"] = round(sum(durations) / len(durations), 2)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("Request timing metrics unavailable (%s).", type(exc).__name__)
    return metrics


def _save_health_sample(db, metrics):
    if db is None:
        return
    sample = {
        "timestamp": _now(),
        "cpu": metrics.get("cpu_percent"),
        "ram": metrics.get("ram_percent"),
    }
    try:
        db.metrics.insert_one(sample)
        excess = db.metrics.count_documents({}) - 200
        if excess > 0:
            oldest = list(db.metrics.find({}, {"_id": 1}).sort("timestamp", 1).limit(excess))
            if oldest:
                db.metrics.delete_many({"_id": {"$in": [row["_id"] for row in oldest]}})
        return sample
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("Health sample could not be stored (%s).", type(exc).__name__)
        return None


@app.route("/api/health_metrics")
@admin_required
def health_metrics():
    db = get_db()
    metrics = _health_snapshot(db)
    _save_health_sample(db, metrics)
    history = []
    if db is not None:
        history = list(db.metrics.find({}, {"_id": 0}).sort("timestamp", -1).limit(200))
        history.reverse()
    for point in history:
        if hasattr(point.get("timestamp"), "isoformat"):
            point["timestamp"] = point["timestamp"].isoformat()
    return jsonify({"metrics": metrics, "history": history, "sampled_at": _now().isoformat(),
                    "psutil_available": psutil is not None})


# ==========================================================================
# ML & PREDICTION ROUTES
# ==========================================================================

def _build_features(db, horizon):
    """
    Build the feature row for a given forecast horizon using the EXACT
    recipe:
      base = mean of temp_anomaly over 12 months ending last month
      dev_lagk = temp_anomaly shifted k − base
      dev_roll3/6 = shifted rolling mean − base
      vol12 = shift(1) rolling-12 std
      ONI features: lags 3,4,6; oni_chg = ONI_shift3 − ONI_shift6
      Add m_sin, m_cos of TARGET month
    """
    # Use a bounded, indexed time window; the latest row feeds the selected horizon.
    docs = list(
        db.monthly_climate.find(
            {"temp_anomaly": {"$ne": None}},
            {"_id": 0, "year": 1, "month": 1, "temp_anomaly": 1, "oni": 1},
        )
        .sort([("year", 1), ("month", 1)])
    )

    if len(docs) < 25 or not any(d.get("oni") is not None for d in docs):
        return None, None

    df = pd.DataFrame(docs)
    df["date"] = pd.to_datetime(
        df["year"].astype(str) + "-" + df["month"].astype(str).str.zfill(2) + "-01"
    )
    df = df.set_index("date").sort_index()

    ta = df["temp_anomaly"].astype(float)
    oni = pd.to_numeric(df["oni"], errors="coerce")
    last_observed = ta.index[-1]
    target_date = last_observed + pd.DateOffset(months=horizon)
    # Mirror notebook make_forecast/direct_xy: each target uses feature row t-(h-1).
    feature_date = target_date - pd.DateOffset(months=horizon - 1)
    full_index = pd.date_range(ta.index[0], target_date, freq="MS")
    ta = ta.reindex(full_index)
    oni = oni.reindex(full_index).ffill(limit=15)

    base = ta.shift(1).rolling(12).mean()
    features = pd.DataFrame({"dev_lag1": ta.shift(1) - base,
                             "dev_lag2": ta.shift(2) - base,
                             "dev_lag3": ta.shift(3) - base,
                             "dev_lag6": ta.shift(6) - base,
                             "dev_lag12": ta.shift(12) - base,
                             "dev_roll3": ta.shift(1).rolling(3).mean() - base,
                             "dev_roll6": ta.shift(1).rolling(6).mean() - base,
                             "vol12": ta.shift(1).rolling(12).std(),
                             "oni_l3": oni.shift(3),
                             "oni_l4": oni.shift(4),
                             "oni_l6": oni.shift(6),
                             "oni_chg": oni.shift(3) - oni.shift(6)}, index=full_index)
    row = features.loc[[feature_date]].copy()
    if row.empty or row.isna().any(axis=None):
        return None, None
    # Seasonal columns are keyed to the forecast target, exactly as direct_xy.
    row["m_sin"] = np.sin(2 * np.pi * target_date.month / 12)
    row["m_cos"] = np.cos(2 * np.pi * target_date.month / 12)
    expected_cols = list(COLS) + ["m_sin", "m_cos"]
    if any(column not in row.columns for column in expected_cols):
        return None, None
    return row[expected_cols], target_date, float(base.loc[feature_date])


_REQUIRED_UPLOAD_COLS = ("date", "city", "temperature", "humidity", "rainfall")
_OPTIONAL_UPLOAD_COLS = ("wind_speed", "air_quality", "co2")
_UPLOAD_COL_LABELS = {
    "date": "Date",
    "city": "City",
    "temperature": "Temperature",
    "humidity": "Humidity",
    "rainfall": "Rainfall",
    "wind_speed": "Wind Speed",
    "air_quality": "Air Quality",
    "co2": "CO2",
}


def _normalize_col_name(col):
    return str(col).strip().lower().replace("-", "_").replace(" ", "_")


def _parse_optional_float(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", "na", "n/a"}:
        return None
    try:
        num = float(text)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_required_float(value):
    num = _parse_optional_float(value)
    return num


_PENDING_UPLOAD_TTL_SECONDS = 30 * 60


def _save_pending_upload(db, payload, username):
    """Store a validated preview in MongoDB so confirm works across instances."""
    token = uuid.uuid4().hex
    created_at = _now()
    db.pending_uploads.create_index([("token", 1)], unique=True, background=True)
    db.pending_uploads.create_index(
        [("expires_at", 1)], expireAfterSeconds=0, name="pending_uploads_ttl", background=True
    )
    db.pending_uploads.insert_one({
        "token": token,
        "username": username or "unknown",
        "rows": payload,
        "created_at": created_at,
        "expires_at": created_at + timedelta(seconds=_PENDING_UPLOAD_TTL_SECONDS),
    })
    return token


def _load_pending_upload(db, token, username, remove=False):
    """Read a non-expired preview owned by the current session user."""
    if not token or not isinstance(token, str):
        return None
    query = {
        "token": token,
        "username": username or "unknown",
        "expires_at": {"$gt": _now()},
    }
    if remove:
        document = db.pending_uploads.find_one_and_delete(query)
    else:
        document = db.pending_uploads.find_one(query, {"_id": 0, "rows": 1})
    return document.get("rows") if document else None


def _parse_uploaded_dataset(file_storage, db):
    """Validate and parse an uploaded CSV or JSON climate dataset."""
    raw_name = file_storage.filename or ""
    filename = secure_filename(raw_name)
    if not filename:
        return None, "Please choose a CSV or JSON file to upload."

    ext = os.path.splitext(filename)[1].lower()
    if ext not in {".csv", ".json"}:
        return None, "Unsupported file format. Please upload a .csv or .json file."

    raw_bytes = file_storage.read()
    if not raw_bytes:
        return None, "The uploaded file is empty."

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw_bytes.decode("latin-1")
        except UnicodeDecodeError:
            return None, "Unable to decode file text. Please save the file as UTF-8."

    try:
        if ext == ".csv":
            df = pd.read_csv(io.StringIO(text))
        else:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                for wrapper_key in ("data", "records", "rows"):
                    if isinstance(parsed.get(wrapper_key), list):
                        parsed = parsed[wrapper_key]
                        break
            if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
                return None, "JSON file must contain a list of row objects."
            df = pd.DataFrame(parsed)
    except Exception as exc:  # noqa: BLE001
        return None, f"Could not parse {ext.upper()} file: {exc}"

    if df.empty and len(df.columns) == 0:
        return None, "The uploaded file contains no columns or data."

    col_map = {}
    for col in df.columns:
        norm = _normalize_col_name(col)
        if norm in _REQUIRED_UPLOAD_COLS or norm in _OPTIONAL_UPLOAD_COLS:
            col_map.setdefault(norm, col)

    missing_cols = [
        _UPLOAD_COL_LABELS[col] for col in _REQUIRED_UPLOAD_COLS if col not in col_map
    ]
    if missing_cols:
        return None, f"Missing required column(s): {', '.join(missing_cols)}. Nothing was saved."

    if len(df) == 0:
        return None, "The uploaded file has headers but no data rows."

    existing_keys = {
        (doc.get("date"), doc.get("city"))
        for doc in db.climate_data.find({}, {"_id": 0, "date": 1, "city": 1})
    }

    seen_in_file = set()
    valid_rows = []
    sample_rows = []
    skipped_rows = 0
    duplicate_rows = 0
    has_optional = {opt: (opt in col_map) for opt in _OPTIONAL_UPLOAD_COLS}

    for _, raw_row in df.iterrows():
        raw_date = raw_row[col_map["date"]]
        raw_city = raw_row[col_map["city"]]

        if pd.isna(raw_date) or pd.isna(raw_city):
            skipped_rows += 1
            continue

        city_str = str(raw_city).strip()
        if not city_str or city_str.lower() in {"nan", "none", "null"}:
            skipped_rows += 1
            continue

        parsed_dt = pd.to_datetime(raw_date, errors="coerce")
        if pd.isna(parsed_dt):
            skipped_rows += 1
            continue
        date_str = parsed_dt.strftime("%Y-%m-%d")

        temp_val = _parse_required_float(raw_row[col_map["temperature"]])
        hum_val = _parse_required_float(raw_row[col_map["humidity"]])
        rain_val = _parse_required_float(raw_row[col_map["rainfall"]])
        if temp_val is None or hum_val is None or rain_val is None:
            skipped_rows += 1
            continue

        row_doc = {
            "date": date_str,
            "city": city_str,
            "temperature": temp_val,
            "humidity": hum_val,
            "rainfall": rain_val,
            "wind_speed": _parse_optional_float(raw_row[col_map["wind_speed"]]) if has_optional["wind_speed"] else None,
            "air_quality": _parse_optional_float(raw_row[col_map["air_quality"]]) if has_optional["air_quality"] else None,
            "co2": _parse_optional_float(raw_row[col_map["co2"]]) if has_optional["co2"] else None,
        }
        if len(sample_rows) < 10:
            sample_rows.append(row_doc)

        key = (date_str, city_str)
        if key in seen_in_file or key in existing_keys:
            duplicate_rows += 1
            continue

        seen_in_file.add(key)
        valid_rows.append(row_doc)

    preview_rows = valid_rows[:10] if valid_rows else sample_rows[:10]
    payload = {
        "filename": filename,
        "total_rows": int(len(df)),
        "saved_rows": len(valid_rows),
        "skipped_rows": skipped_rows,
        "duplicate_rows": duplicate_rows,
        "has_optional": has_optional,
        "preview_rows": preview_rows,
        "valid_rows": valid_rows,
    }
    return payload, None


@app.route("/upload", methods=["GET", "POST"])
@analyst_or_admin_required
def upload():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    if request.method == "POST":
        file_storage = request.files.get("file")
        if file_storage is None or not file_storage.filename:
            flash("Please select a CSV or JSON file to upload.", "danger")
            return redirect(url_for("upload"))

        payload, error_msg = _parse_uploaded_dataset(file_storage, db)
        if error_msg:
            flash(error_msg, "danger")
            return redirect(url_for("upload"))

        old_token = session.pop("pending_upload_token", None)
        if old_token:
            _load_pending_upload(db, old_token, session.get("username"), remove=True)

        session["pending_upload_token"] = _save_pending_upload(
            db, payload, session.get("username")
        )
        return redirect(url_for("upload"))

    pending_preview = None
    token = session.get("pending_upload_token")
    if token:
        pending_data = _load_pending_upload(db, token, session.get("username"), remove=False)
        if pending_data is not None:
            pending_preview = {
                "filename": pending_data["filename"],
                "total_rows": pending_data["total_rows"],
                "saved_rows": pending_data["saved_rows"],
                "skipped_rows": pending_data["skipped_rows"],
                "duplicate_rows": pending_data["duplicate_rows"],
                "has_optional": pending_data.get("has_optional", {}),
                "preview_rows": pending_data.get("preview_rows", []),
            }
        else:
            session.pop("pending_upload_token", None)

    datasets = list(db.datasets.find().sort("uploaded_at", -1))
    return render_template("upload.html", preview=pending_preview, datasets=datasets)


@app.route("/upload/confirm", methods=["POST"])
@analyst_or_admin_required
def upload_confirm():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    token = session.pop("pending_upload_token", None)
    payload = (
        _load_pending_upload(db, token, session.get("username"), remove=True)
        if token else None
    )
    if payload is None:
        flash("No pending upload found to confirm. Please upload your file again.", "warning")
        return redirect(url_for("upload"))

    existing_keys = {
        (doc.get("date"), doc.get("city"))
        for doc in db.climate_data.find({}, {"_id": 0, "date": 1, "city": 1})
    }

    duplicate_count = payload.get("duplicate_rows", 0)
    rows_to_insert = []
    for row in payload.get("valid_rows", []):
        key = (row["date"], row["city"])
        if key in existing_keys:
            duplicate_count += 1
            continue
        existing_keys.add(key)
        rows_to_insert.append(row)

    dataset_doc = {
        "filename": payload["filename"],
        "uploaded_by": session.get("username", "unknown"),
        "uploaded_at": _now(),
        "total_rows": payload["total_rows"],
        "saved_rows": len(rows_to_insert),
        "skipped_rows": payload["skipped_rows"],
        "duplicate_rows": duplicate_count,
    }
    insert_res = db.datasets.insert_one(dataset_doc)
    dataset_id = insert_res.inserted_id

    if rows_to_insert:
        docs_with_id = [{**row, "dataset_id": dataset_id} for row in rows_to_insert]
        db.climate_data.insert_many(docs_with_id)

    _audit(
        db,
        "dataset_upload",
        detail=f"Uploaded {payload['filename']}: {len(rows_to_insert)} saved, {payload['skipped_rows']} skipped, {duplicate_count} duplicates.",
    )
    flash(
        f"{len(rows_to_insert)} rows saved from {payload['filename']} "
        f"({payload['skipped_rows']} skipped, {duplicate_count} duplicate(s) skipped).",
        "success" if rows_to_insert else "info",
    )
    return redirect(url_for("upload"))


@app.route("/upload/cancel", methods=["POST"])
@analyst_or_admin_required
def upload_cancel():
    token = session.pop("pending_upload_token", None)
    if token:
        db = _db_or_error()
        if db is not None:
            _load_pending_upload(db, token, session.get("username"), remove=True)
    flash("Pending upload cancelled.", "info")
    return redirect(url_for("upload"))


@app.route("/upload/<dataset_id>/delete", methods=["POST"])
@analyst_or_admin_required
def delete_dataset(dataset_id):
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    if not ObjectId.is_valid(dataset_id):
        abort(404)

    oid = ObjectId(dataset_id)
    dataset = db.datasets.find_one({"_id": oid})
    if dataset is None:
        abort(404)

    if session.get("role") != "admin" and dataset.get("uploaded_by") != session.get("username"):
        abort(403)

    deleted_rows = db.climate_data.delete_many({"dataset_id": oid}).deleted_count
    db.datasets.delete_one({"_id": oid})
    _audit(
        db,
        "dataset_delete",
        detail=f"Deleted dataset {dataset.get('filename', dataset_id)} ({deleted_rows} climate_data rows).",
    )
    flash(f"Deleted dataset '{dataset.get('filename', '')}' and {deleted_rows} climate data row(s).", "success")
    return redirect(url_for("upload"))


@app.route("/predict", methods=["GET", "POST"])
@analyst_or_admin_required
def predict():
    if not MODEL_READY:
        return render_template(
            "predict.html",
            error="Model files not available. Prediction is disabled.",
            result=None,
            model_ready=False,
        )

    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    result = None
    if request.method == "POST":
        horizon = request.form.get("horizon", 1, type=int)
        horizon = max(1, min(horizon, 12))

        built = _build_features(db, horizon)
        features, target_date, base = built if built[0] is not None else (None, None, None)

        if features is None:
            # Fallback to stored forecast
            stored = list(db.forecast.find({}).sort("month", 1))
            stored = stored[horizon - 1] if len(stored) >= horizon else None
            if stored:
                settings = db.settings.find_one({"key": "alert_threshold"})
                threshold = float(settings["value"]) if settings else Config.DEFAULT_THRESHOLD
                result = {
                    "horizon": horizon,
                    "forecast": stored.get("forecast"),
                    "lower": stored.get("lower"),
                    "upper": stored.get("upper"),
                    "level": classify(stored.get("forecast", 0), threshold),
                    "source": "stored_forecast",
                    "target_date": str(stored.get("month", ""))[:7],
                    "model_version": stored.get("model_version", "v3_direct"),
                }
            else:
                result = {"error": "ONI data missing and no stored forecast available."}
        else:
            # Run ensemble: Ridge, RF, GB → average
            model_set = MODELS.get(horizon, {})
            preds = []
            for name in ["Ridge", "RF", "GB"]:
                m = model_set.get(name)
                if m is not None:
                    preds.append(float(m.predict(features.values)[0]))

            if not preds:
                result = {"error": f"No models found for horizon {horizon}."}
            else:
                forecast_val = round(base + float(np.mean(preds)), 4)
                half_width = HALF.get(horizon, 0)
                settings = db.settings.find_one({"key": "alert_threshold"})
                threshold = float(settings["value"]) if settings else Config.DEFAULT_THRESHOLD
                level = classify(forecast_val, threshold)

                result = {
                    "horizon": horizon,
                    "forecast": forecast_val,
                    "lower": round(forecast_val - half_width, 4),
                    "upper": round(forecast_val + half_width, 4),
                    "level": level,
                    "source": "live_prediction",
                    "target_date": target_date.strftime("%Y-%m") if target_date else "N/A",
                    "model_version": "v3_direct",
                    "generated_at": _now().isoformat(),
                }

    return render_template("predict.html", result=result, horizons=list(range(1, 13)), model_ready=True)


@app.route("/forecast")
@login_required
def forecast():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    settings = db.settings.find_one({"key": "alert_threshold"})
    threshold = float(settings["value"]) if settings else Config.DEFAULT_THRESHOLD
    forecasts = _forecast_data(db, threshold)
    chart_data = {
        "labels": [str(f.get("month", ""))[:7] for f in forecasts],
        "forecast": [f.get("forecast") for f in forecasts],
        "lower": [f.get("lower") for f in forecasts],
        "upper": [f.get("upper") for f in forecasts],
        "threshold": threshold,
    }
    return render_template("forecast.html", forecasts=forecasts, threshold=threshold, forecast_chart_data=chart_data)


@app.route("/models")
@login_required
def models_page():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    champion = {"version": "v3_direct", "name": "Direct Ensemble (Ridge + Random Forest + Gradient Boosting)"}
    metrics = {"rmse": 0.101, "r2": 0.701, "skill_vs_persistence": 0.204, "interval_coverage": 0.906}
    description = "A direct multi-horizon ensemble with one set of three fitted models for each horizon (1–12 months)."
    feature_set = METADATA.get("feature_set", "C_B+ENSO") if META_READY else "N/A"
    recent_actions = list(db.audit.find({}).sort("timestamp", -1).limit(10))

    # Notebook comparison scores are historical test-set results; live predictions use v3_direct only.
    comparison = [
        {"name": "Ridge", "rmse": 0.1054, "r2": 0.6990, "skill": 0.1411},
        {"name": "Random Forest", "rmse": 0.1048, "r2": 0.7024, "skill": 0.1506},
        {"name": "Gradient Boosting", "rmse": 0.1074, "r2": 0.6877, "skill": 0.1089},
        {"name": "LSTM", "rmse": 0.1127, "r2": 0.6560, "skill": 0.0183},
        {"name": "Ensemble", "rmse": 0.1050, "r2": 0.7012, "skill": 0.1474},
    ]

    return render_template(
        "models.html",
        model_ready=MODEL_READY,
        meta_ready=META_READY,
        champion=champion,
        metrics=metrics,
        description=description,
        feature_set=feature_set,
        comparison=comparison,
        anomaly_metrics={"precision": 0.89, "recall": 0.82, "f1": 0.84},
        trained_until=METADATA.get("trained_until", "unknown"),
        recent_actions=recent_actions,
        is_admin=session.get("role") == "admin",
    )


@app.route("/models/retrain", methods=["POST"])
@admin_required
def retrain():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")
    if not _RETRAIN_LOCK.acquire(blocking=False):
        flash("A model refresh is already running. Please wait for it to finish.", "warning")
        return redirect(url_for("models_page"))
    try:
        # The refresh workflow is deliberately local and reproducible: it uses
        # the cleaned CSVs and scikit-learn, with no Hadoop dependency.
        from scripts.retrain_model import retrain_from_csv

        result = retrain_from_csv()
        reload_models()
        # ``from model_loader import ...`` binds names at import time, so
        # refresh the app's bindings after a successful atomic replacement.
        global MODEL_READY, MODELS, COLS, HALF, HS, METADATA, META_READY
        from model_loader import COLS as fresh_cols, HALF as fresh_half, HS as fresh_hs
        from model_loader import METADATA as fresh_metadata, META_READY as fresh_meta_ready
        from model_loader import MODEL_READY as fresh_model_ready, MODELS as fresh_models
        MODEL_READY, MODELS, COLS, HALF, HS = fresh_model_ready, fresh_models, fresh_cols, fresh_half, fresh_hs
        METADATA, META_READY = fresh_metadata, fresh_meta_ready
        _audit(db, "model_retrain_complete", detail={"trained_until": result["trained_until"], "rows": result["rows"]})
        flash(f"Model refreshed successfully through {result['trained_until']} using {sum(result['rows'].values())} training rows.", "success")
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("Model refresh failed")
        _audit(db, "model_retrain_failed", detail=type(exc).__name__)
        flash("Model refresh failed; the previous model is still active. Check the server log for details.", "danger")
    finally:
        _RETRAIN_LOCK.release()
    return redirect(url_for("models_page"))


# ==========================================================================
# ALERTS & THRESHOLD ROUTES
# ==========================================================================

@app.route("/alerts")
@login_required
def alerts_page():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    alerts_list = list(db.alerts.find({}).sort([("month", 1)]).limit(500))
    # Convert ObjectId to string for templates
    for a in alerts_list:
        a["_id"] = str(a["_id"])
        a["id"] = a["_id"]
    counts = {level: db.alerts.count_documents({"level": level}) for level in ("CRITICAL", "WARNING", "OK")}

    return render_template(
        "alerts.html",
        alerts=alerts_list,
        alert_counts=counts,
        is_admin=session.get("role") == "admin",
    )


@app.route("/alerts/<alert_id>/ack", methods=["POST"], endpoint="ack_alert")
@app.route("/alerts/<alert_id>/acknowledge", methods=["POST"], endpoint="acknowledge_alert")
@admin_required
def ack_alert(alert_id):
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    db.alerts.update_one(
        {"_id": ObjectId(alert_id)},
        {"$set": {
            "acknowledged": True,
        }},
    )
    _audit(db, "alert_acknowledge", detail=f"Acknowledged alert {alert_id}")
    flash("Alert acknowledged.", "success")
    return redirect(url_for("alerts_page"))


@app.route("/threshold", methods=["GET", "POST"])
@admin_required
def threshold():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    if request.method == "POST":
        new_val = request.form.get("threshold", request.form.get("new_threshold"), type=float)
        if new_val is not None and new_val > 0:
            db.settings.update_one(
                {"key": "alert_threshold"},
                {"$set": {"value": new_val, "updated_by": session["username"], "updated_at": _now()}},
                upsert=True,
            )
            result = regenerate_alerts(db, new_val)
            _audit(
                db, "threshold_change",
            detail={"new_threshold": new_val, "counts": result},
            )
            flash(
                f"Threshold updated to {new_val:.2f}. "
                f"Alerts regenerated: {result['critical']} Critical, "
                f"{result['warning']} Warning, {result['ok']} OK.",
                "success",
            )
        else:
            flash("Invalid threshold value.", "danger")

    settings = db.settings.find_one({"key": "alert_threshold"})
    current = float(settings["value"]) if settings else Config.DEFAULT_THRESHOLD

    counts = {level: db.alerts.count_documents({"level": level}) for level in ("CRITICAL", "WARNING", "OK")}
    return render_template("threshold.html", threshold=current, alert_counts=counts)


# ==========================================================================
# USER MANAGEMENT
# ==========================================================================

@app.route("/users")
@admin_required
def users():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")
    users_list = list(db.users.find({}, {"password_hash": 0, "password": 0}).sort("username", 1))
    for u in users_list:
        u["_id"] = str(u["_id"])

    return render_template("users.html", users=users_list)


# ==========================================================================
# FEEDBACK
# ==========================================================================

@app.route("/users/create", methods=["POST"])
@admin_required
def create_user():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "analyst").strip().lower()
    full_name = request.form.get("full_name", "").strip()[:120]
    email = request.form.get("email", "").strip()[:254]
    if not username or role not in {"admin", "analyst"}:
        flash("Enter a username and choose a valid role.", "danger")
    elif len(password) < 12:
        flash("Use a password with at least 12 characters.", "danger")
    elif db.users.find_one({"username": username}):
        flash(f"User '{username}' already exists.", "warning")
    else:
        db.users.insert_one({
            "username": username,
            "password_hash": generate_password_hash(password),
            "role": role,
            "full_name": full_name,
            "email": email,
            "is_active": True,
            "created_at": _now(),
        })
        _audit(db, "user_create", detail={"username": username, "role": role})
        flash(f"User '{username}' created as {role}.", "success")
    return redirect(url_for("users"))


@app.route("/users/<user_id>/role", methods=["POST"])
@admin_required
def change_role(user_id):
    db = _db_or_error()
    if db is not None:
        new_role = request.form.get("role", "analyst").strip().lower()
        if not ObjectId.is_valid(user_id):
            abort(404)
        if new_role not in {"admin", "analyst"}:
            flash("Role must be Admin or Analyst.", "danger")
        elif user_id == session.get("user_id") and new_role != "admin":
            flash("You cannot remove your own Admin role.", "danger")
        else:
            db.users.update_one({"_id": ObjectId(user_id)}, {"$set": {"role": new_role}})
            _audit(db, "user_role_change", detail={"user_id": user_id, "role": new_role})
            flash("Role updated.", "success")
    return redirect(url_for("users"))


@app.route("/users/<user_id>/deactivate", methods=["POST"])
@admin_required
def deactivate_user(user_id):
    db = _db_or_error()
    if db is not None:
        if not ObjectId.is_valid(user_id):
            abort(404)
        if user_id == session.get("user_id"):
            flash("You cannot deactivate your own account.", "danger")
        else:
            db.users.update_one({"_id": ObjectId(user_id)}, {"$set": {"is_active": False}})
            _audit(db, "user_deactivate", detail=f"Deactivated user {user_id}")
            flash("User deactivated.", "success")
    return redirect(url_for("users"))


@app.route("/users/<user_id>/activate", methods=["POST"])
@admin_required
def activate_user(user_id):
    db = _db_or_error()
    if db is not None:
        if not ObjectId.is_valid(user_id):
            abort(404)
        db.users.update_one({"_id": ObjectId(user_id)}, {"$set": {"is_active": True}})
        _audit(db, "user_activate", detail=f"Activated user {user_id}")
        flash("User activated.", "success")
    return redirect(url_for("users"))


@app.route("/admin/feedback/<feedback_id>/reply", methods=["POST"])
@admin_required
def reply_feedback(feedback_id):
    db = _db_or_error()
    if db is not None:
        reply_text = request.form.get("reply", "").strip()
        if reply_text:
            db.feedback.update_one(
                {"_id": ObjectId(feedback_id)},
                {"$set": {"admin_reply": reply_text, "status": "replied"}},
            )
            _audit(db, "feedback_reply", detail={"feedback_id": feedback_id})
            flash("Reply sent.", "success")
    return redirect(url_for("admin_feedback"))


@app.route("/admin/feedback/<feedback_id>/close", methods=["POST"])
@admin_required
def close_feedback(feedback_id):
    db = _db_or_error()
    if db is not None:
        db.feedback.update_one(
            {"_id": ObjectId(feedback_id)},
            {"$set": {"status": "closed"}},
        )
        _audit(db, "feedback_close", detail={"feedback_id": feedback_id})
        flash("Feedback closed.", "success")
    return redirect(url_for("admin_feedback"))


@app.route("/feedback", methods=["GET", "POST"])
@login_required
def feedback():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    if request.method == "POST":
        subject = request.form.get("subject", "").strip()[:160]
        message = request.form.get("message", "").strip()[:5000]
        category = request.form.get("category", "feedback").strip().lower()
        if subject and message and category in {"support", "issue", "feedback"}:
            db.feedback.insert_one({
                "user_id": session["user_id"],
                "username": session["username"],
                "category": category,
                "subject": subject,
                "message": message,
                "status": "open",
                "admin_reply": None,
                "created_at": _now(),
            })
            _audit(db, "feedback_submit", detail={"category": category})
            flash("Feedback submitted. Thank you!", "success")
        else:
            flash("Choose a valid category and enter a subject and message.", "danger")

    my_feedback = list(
        db.feedback.find({"user_id": session["user_id"]}).sort([("created_at", -1)])
    )
    for fb in my_feedback:
        fb["_id"] = str(fb["_id"])

    return render_template("feedback.html", feedbacks=my_feedback)


@app.route("/admin/feedback", methods=["GET", "POST"])
@admin_required
def admin_feedback():
    db = _db_or_error()
    if db is None:
        return render_template("error.html", message="Database connection failed, please try again later.")

    if request.method == "POST":
        fb_id = request.form.get("feedback_id")
        action = request.form.get("action", "reply")

        if action == "reply":
            reply_text = request.form.get("reply", "").strip()
            if reply_text:
                db.feedback.update_one(
                    {"_id": ObjectId(fb_id)},
                    {"$set": {"admin_reply": reply_text, "status": "replied"}},
                )
                _audit(db, "feedback_reply", detail={"feedback_id": fb_id})
                flash("Reply sent.", "success")

        elif action == "close":
            db.feedback.update_one(
                {"_id": ObjectId(fb_id)},
                {"$set": {"status": "closed"}},
            )
            _audit(db, "feedback_close", detail={"feedback_id": fb_id})
            flash("Feedback closed.", "success")

    status_filter = request.args.get("status", "")
    feedback_query = {"status": status_filter} if status_filter in {"open", "replied", "closed"} else {}
    all_feedback = list(db.feedback.find(feedback_query).sort([("created_at", -1)]).limit(500))
    for fb in all_feedback:
        fb["_id"] = str(fb["_id"])
        fb["id"] = fb["_id"]

    return render_template("admin_feedback.html", feedbacks=all_feedback)


# ==========================================================================
# HEALTH CHECK
# ==========================================================================

@app.route("/health")
@admin_required
def health():
    db = get_db()
    db_status = "connected" if db is not None else "disconnected"

    model_status = "loaded" if MODEL_READY else "not loaded"
    meta_status = "loaded" if META_READY else "not loaded"

    info = {
        "app": "EarthScape Climate Agency",
        "status": "running",
        "db_status": db_status,
        "model_status": model_status,
        "meta_status": meta_status,
        "timestamp": _now().isoformat(),
    }
    info["metrics"] = _health_snapshot(db)
    if db is not None:
        _save_health_sample(db, info["metrics"])

    if db is not None:
        info["collections"] = {
            "monthly_climate": db.monthly_climate.count_documents({}),
            "annual_ghg": db.annual_ghg.count_documents({}),
            "arctic_ice": db.arctic_ice.count_documents({}),
            "forecast": db.forecast.count_documents({}),
            "alerts": db.alerts.count_documents({}),
            "users": db.users.count_documents({}),
            "feedback": db.feedback.count_documents({}),
            "settings": db.settings.count_documents({}),
            "audit": db.audit.count_documents({}),
            "analysis_results": db.analysis_results.count_documents({}),
            "live_weather": db.live_weather.count_documents({}),
            "station_daily": db.station_daily.count_documents({}),
            "notifications": db.notifications.count_documents({}),
            "metrics": db.metrics.count_documents({}),
        }

    return render_template("health.html", info=info)


# ==========================================================================
# MAIN
# ==========================================================================

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=os.environ.get("FLASK_DEBUG") == "1")
