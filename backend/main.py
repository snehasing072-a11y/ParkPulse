from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import os
from pathlib import Path
import threading
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import desc, func, inspect, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from backend.auth import (
    clear_session_cookie,
    create_access_token,
    get_current_user_optional,
    hash_password,
    require_authenticated_user,
    require_owner_user,
    set_session_cookie,
    verify_password,
)
from backend.bookings import (
    cancel_booking,
    cancel_owner_booking,
    checkout_owner_booking,
    create_booking_hold,
    get_booking_availability,
    get_booking_detail,
    get_cancellation_policy_summary,
    get_cancellation_preview,
    get_owner_dashboard_booking_stats,
    list_driver_bookings,
    list_owner_bookings,
    list_owner_incidents,
    list_owner_ledger,
    mark_owner_no_show,
    process_booking_payment,
    validate_booking_window,
    verify_owner_qr_booking,
)
from backend.database import DATA_DIR, DB_ENGINE_NAME, SessionLocal, engine, get_db, Base, run_atomic_tx
from backend.discovery import run_discovery
from backend.geocoding import InvalidDestinationError
from backend.loyalty import (
    get_customer_loyalty_profile,
    get_loyalty_policy_summary,
    get_owner_retention_analytics,
    sync_user_tier_if_qualified,
)
from backend.ml import (
    EVALUATION_NOTICE,
    build_24h_forecast_curve,
    ensure_models_loaded,
    inspect_historical_dataset,
    predict_for_lot,
)
from backend.models import (
    HistoricalOccupancy,
    OccupancyRecord,
    ParkingFloor,
    ParkingLot,
    ParkingZone,
    Search,
    User,
)
from backend.pipeline import run_data_pipeline
from backend.schemas import (
    AuthResponse,
    BookingAvailabilityResponse,
    BookingCancelRequest,
    BookingHoldRequest,
    BookingPayRequest,
    BookingRecordResponse,
    CancellationPolicySummary,
    CancellationPreviewResponse,
    CustomerLoyaltyProfileResponse,
    DashboardMetricsResponse,
    DiscoverResponse,
    DriverBookingsListResponse,
    FacilityEntrancesUpdateRequest,
    LoginRequest,
    LotZonesExplorerResponse,
    LoyaltyPolicySummary,
    OwnerBookingCancelRequest,
    OwnerBookingStats,
    OwnerBookingsListResponse,
    OwnerDashboardResponse,
    OwnerDashboardSummary,
    OwnerFacilityCreate,
    OwnerFacilityResponse,
    OwnerFacilityStatusUpdate,
    OwnerFacilityUpdate,
    OwnerIncidentsResponse,
    OwnerLedgerResponse,
    OwnerQrVerifyRequest,
    OwnerQrVerifyResponse,
    OwnerRetentionResponse,
    ParkingFloorCreate,
    ParkingFloorUpdate,
    ParkingLotResponse,
    ParkingZoneCreate,
    ParkingZoneUpdate,
    PipelineRunResponse,
    PipelineStatusResponse,
    PredictResponse,
    RegisterRequest,
    SearchCreate,
    SearchResponse,
    SessionResponse,
    UserPublic,
    ZoneAvailabilityToggleRequest,
    ZoneTelemetryIngestRequest,
)
from backend.seed import seed_greater_noida_data
from backend.zones import (
    check_lot_capacity_reduction_allowed,
    create_owner_floor,
    create_owner_zone,
    delete_owner_floor,
    delete_owner_zone,
    evaluate_facility_zones,
    get_owner_facility_structure,
    ingest_zone_telemetry,
    parse_lot_entrances,
    serialize_explorer_response,
    toggle_owner_zone_availability,
    update_owner_facility_entrances,
    update_owner_floor,
    update_owner_zone,
)


def _ensure_schema_upgrades() -> None:
    inspector = inspect(engine)
    if "parking_lots" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("parking_lots")}
    bool_default = "1" if DB_ENGINE_NAME == "sqlite" else "TRUE"
    statements: list[str] = []
    if "owner_id" not in existing_cols:
        statements.append(
            "ALTER TABLE parking_lots ADD COLUMN owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL"
        )
    if "bookable_capacity" not in existing_cols:
        statements.append(
            "ALTER TABLE parking_lots ADD COLUMN bookable_capacity INTEGER NOT NULL DEFAULT 0"
        )
    if "is_active" not in existing_cols:
        statements.append(
            f"ALTER TABLE parking_lots ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT {bool_default}"
        )
    if "entrances_json" not in existing_cols:
        statements.append("ALTER TABLE parking_lots ADD COLUMN entrances_json TEXT")
    if statements:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_parking_lots_owner_id ON parking_lots(owner_id)"))
    # Ensure unowned seeded Greater Noida lots have sensible bookable inventory while preserving owner-configured lots
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE parking_lots "
                "SET bookable_capacity = MAX(10, CAST(ROUND(capacity * 0.35) AS INTEGER)) "
                "WHERE owner_id IS NULL AND bookable_capacity = 0"
            )
            if DB_ENGINE_NAME == "sqlite"
            else text(
                "UPDATE parking_lots "
                "SET bookable_capacity = GREATEST(10, CAST(ROUND(capacity * 0.35) AS INTEGER)) "
                "WHERE owner_id IS NULL AND bookable_capacity = 0"
            )
        )

    table_names = set(inspector.get_table_names())
    ts_type = "DATETIME" if DB_ENGINE_NAME == "sqlite" else "TIMESTAMP"

    if "users" in table_names:
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        user_stmts: list[str] = []
        if "membership_tier" not in user_cols:
            user_stmts.append("ALTER TABLE users ADD COLUMN membership_tier VARCHAR(24) NOT NULL DEFAULT 'bronze'")
        if "reward_points_balance" not in user_cols:
            user_stmts.append("ALTER TABLE users ADD COLUMN reward_points_balance INTEGER NOT NULL DEFAULT 0")
        if "lifetime_points_earned" not in user_cols:
            user_stmts.append("ALTER TABLE users ADD COLUMN lifetime_points_earned INTEGER NOT NULL DEFAULT 0")
        if "lifetime_points_redeemed" not in user_cols:
            user_stmts.append("ALTER TABLE users ADD COLUMN lifetime_points_redeemed INTEGER NOT NULL DEFAULT 0")
        if "membership_upgraded_at" not in user_cols:
            user_stmts.append(f"ALTER TABLE users ADD COLUMN membership_upgraded_at {ts_type}")
        with engine.begin() as conn:
            for stmt in user_stmts:
                conn.execute(text(stmt))
            conn.execute(
                text("UPDATE users SET membership_tier = 'bronze' WHERE membership_tier IS NULL OR TRIM(membership_tier) = ''")
            )

    if "bookings" in table_names:
        booking_cols = {col["name"] for col in inspector.get_columns("bookings")}
        booking_stmts: list[str] = []
        if "cancelled_by" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN cancelled_by VARCHAR(20)")
        if "cancellation_type" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN cancellation_type VARCHAR(40)")
        if "cancellation_fee_inr" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN cancellation_fee_inr FLOAT NOT NULL DEFAULT 0.0")
        if "refund_amount_inr" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN refund_amount_inr FLOAT NOT NULL DEFAULT 0.0")
        if "refund_reference" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN refund_reference VARCHAR(48)")
        if "no_show_marked_at" not in booking_cols:
            booking_stmts.append(f"ALTER TABLE bookings ADD COLUMN no_show_marked_at {ts_type}")
        if "base_parking_amount_inr" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN base_parking_amount_inr FLOAT NOT NULL DEFAULT 0.0")
        if "membership_tier_snapshot" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN membership_tier_snapshot VARCHAR(24) NOT NULL DEFAULT 'bronze'")
        if "membership_discount_pct" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN membership_discount_pct FLOAT NOT NULL DEFAULT 0.0")
        if "membership_discount_inr" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN membership_discount_inr FLOAT NOT NULL DEFAULT 0.0")
        if "points_redeemed" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN points_redeemed INTEGER NOT NULL DEFAULT 0")
        if "points_discount_inr" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN points_discount_inr FLOAT NOT NULL DEFAULT 0.0")
        if "points_earned" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN points_earned INTEGER NOT NULL DEFAULT 0")
        if "floor_id" not in booking_cols:
            booking_stmts.append(
                "ALTER TABLE bookings ADD COLUMN floor_id INTEGER REFERENCES parking_floors(id) ON DELETE SET NULL"
            )
        if "zone_id" not in booking_cols:
            booking_stmts.append(
                "ALTER TABLE bookings ADD COLUMN zone_id INTEGER REFERENCES parking_zones(id) ON DELETE SET NULL"
            )
        if "floor_name_snapshot" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN floor_name_snapshot VARCHAR(120)")
        if "zone_name_snapshot" not in booking_cols:
            booking_stmts.append("ALTER TABLE bookings ADD COLUMN zone_name_snapshot VARCHAR(120)")
        if "allocation_mode" not in booking_cols:
            booking_stmts.append(
                "ALTER TABLE bookings ADD COLUMN allocation_mode VARCHAR(32) NOT NULL DEFAULT 'facility_general'"
            )
        with engine.begin() as conn:
            for stmt in booking_stmts:
                conn.execute(text(stmt))
            conn.execute(
                text(
                    "UPDATE bookings SET base_parking_amount_inr = parking_amount_inr "
                    "WHERE base_parking_amount_inr = 0.0 AND parking_amount_inr > 0.0"
                )
            )
            conn.execute(
                text(
                    "UPDATE bookings SET allocation_mode = 'facility_general' "
                    "WHERE allocation_mode IS NULL OR TRIM(allocation_mode) = ''"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_bookings_zone_status_window "
                    "ON bookings(zone_id, status, start_time, end_time)"
                )
            )

    if "payment_transactions" in table_names:
        pay_cols = {col["name"] for col in inspector.get_columns("payment_transactions")}
        pay_stmts: list[str] = []
        if "transaction_type" not in pay_cols:
            pay_stmts.append("ALTER TABLE payment_transactions ADD COLUMN transaction_type VARCHAR(20) NOT NULL DEFAULT 'charge'")
        if "parent_payment_id" not in pay_cols:
            pay_stmts.append(
                "ALTER TABLE payment_transactions ADD COLUMN parent_payment_id INTEGER REFERENCES payment_transactions(id) ON DELETE SET NULL"
            )
        if pay_stmts:
            with engine.begin() as conn:
                for stmt in pay_stmts:
                    conn.execute(text(stmt))


def _warm_ml_models_background() -> None:
    db = SessionLocal()
    try:
        ensure_models_loaded(db)
    except Exception:
        pass
    finally:
        db.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        Base.metadata.create_all(bind=engine)
        _ensure_schema_upgrades()
        if DB_ENGINE_NAME == "sqlite":
            with engine.begin() as conn:
                conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
                conn.execute(text("PRAGMA journal_mode=DELETE"))
        db = SessionLocal()
        try:
            seed_greater_noida_data(db, force=False)
        finally:
            db.close()
    except DatabaseError:
        if DB_ENGINE_NAME == "sqlite":
            engine.dispose()
            for p in DATA_DIR.glob("parkpulse.db*"):
                p.unlink(missing_ok=True)
            Base.metadata.create_all(bind=engine)
            _ensure_schema_upgrades()
            db = SessionLocal()
            try:
                seed_greater_noida_data(db, force=True)
            finally:
                db.close()
        else:
            raise
    threading.Thread(target=_warm_ml_models_background, daemon=True).start()
    yield


app = FastAPI(
    title="ParkPulse API",
    description="AI-powered parking availability prediction and recommendation backend",
    version="0.3.0",
    lifespan=lifespan,
)

_allowed_origins = [
    origin.strip()
    for origin in [
        os.environ.get("APP_URL", ""),
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = [str(part) for part in err.get("loc", []) if part != "body"]
        field_name = ".".join(loc) if loc else "request"
        errors.append({"field": field_name, "message": err.get("msg", "Invalid input")})
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Please fix the highlighted search inputs.",
            "errors": errors,
        },
    )


@app.exception_handler(InvalidDestinationError)
async def invalid_destination_handler(_request: Request, exc: InvalidDestinationError):
    msg = str(exc)
    return JSONResponse(
        status_code=422,
        content={
            "detail": msg,
            "errors": [{"field": "destination", "message": msg}],
        },
    )


@app.get("/api/health")
def health_check(db: Session = Depends(get_db)):
    lots_count = db.query(func.count(ParkingLot.id)).scalar() or 0
    hist_count = db.query(func.count(HistoricalOccupancy.id)).scalar() or 0
    inspector = inspect(engine)
    return {
        "status": "ok",
        "database_engine": DB_ENGINE_NAME,
        "tables": sorted(inspector.get_table_names()),
        "parking_lots_count": int(lots_count),
        "historical_occupancy_count": int(hist_count),
    }


@app.get("/api/lots", response_model=list[ParkingLotResponse])
def list_parking_lots(
    area: Optional[str] = Query(None),
    vehicle_type: Optional[str] = Query(None),
    lot_type: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    query = db.query(ParkingLot).filter(ParkingLot.is_active.is_(True))
    if area:
        query = query.filter(ParkingLot.area.ilike(f"%{area.strip()}%"))
    if lot_type:
        query = query.filter(ParkingLot.lot_type == lot_type.strip().lower())
    if vehicle_type and vehicle_type.lower() in {"car", "bike"}:
        vt = vehicle_type.lower()
        query = query.filter(ParkingLot.supported_vehicles.in_([vt, "both"]))

    lots = query.order_by(ParkingLot.id.asc()).all()

    # Fetch latest historical simulated reading per lot cleanly
    subq = (
        db.query(
            HistoricalOccupancy.lot_id,
            func.max(HistoricalOccupancy.timestamp).label("max_ts"),
        )
        .group_by(HistoricalOccupancy.lot_id)
        .subquery()
    )
    latest_rows = (
        db.query(HistoricalOccupancy)
        .join(
            subq,
            (HistoricalOccupancy.lot_id == subq.c.lot_id)
            & (HistoricalOccupancy.timestamp == subq.c.max_ts),
        )
        .all()
    )
    latest_by_lot = {row.lot_id: row for row in latest_rows}

    result = []
    for lot in lots:
        latest = latest_by_lot.get(lot.id)
        if latest:
            free_slots = max(0, lot.capacity - latest.occupied_slots)
            source_label = "Baseline"
            data_label = "Simulated data" if latest.source_type == "simulated" else latest.source_type.title()
            occ_slots = latest.occupied_slots
            occ_rate = latest.occupancy_rate
            latest_ts = latest.timestamp
        else:
            free_slots = None
            source_label = "Unknown"
            data_label = "No occupancy data"
            occ_slots = None
            occ_rate = None
            latest_ts = None

        result.append(
            ParkingLotResponse(
                id=lot.id,
                name=lot.name,
                address=lot.address,
                area=lot.area,
                lot_type=lot.lot_type,
                latitude=lot.latitude,
                longitude=lot.longitude,
                capacity=lot.capacity,
                price_per_hour=lot.price_per_hour,
                supported_vehicles=lot.supported_vehicles,
                opening_time=lot.opening_time,
                closing_time=lot.closing_time,
                is_24_hours=lot.is_24_hours,
                latest_occupied_slots=occ_slots,
                latest_free_slots=free_slots,
                latest_occupancy_rate=occ_rate,
                availability_source=source_label,
                data_label=data_label,
                latest_timestamp=latest_ts,
            )
        )
    return result


@app.get("/api/discover", response_model=DiscoverResponse)
def discover_parking_lots(
    search_id: Optional[int] = Query(None, ge=1),
    destination: Optional[str] = Query(None),
    destination_lat: Optional[float] = Query(None, ge=-90.0, le=90.0),
    destination_lng: Optional[float] = Query(None, ge=-180.0, le=180.0),
    arrival_date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    arrival_time: Optional[str] = Query(None, pattern=r"^\d{2}:\d{2}$"),
    vehicle_type: Optional[str] = Query(None),
    max_walking_distance_m: Optional[int] = Query(None, ge=100, le=5000),
    duration_minutes: Optional[int] = Query(None, ge=15, le=1440),
    preference: Optional[str] = Query(None),
    availability_filter: str = Query("all"),
    sort_by: str = Query("preference"),
    db: Session = Depends(get_db),
):
    return run_discovery(
        db,
        search_id=search_id,
        destination=destination,
        destination_lat=destination_lat,
        destination_lng=destination_lng,
        arrival_date=arrival_date,
        arrival_time=arrival_time,
        vehicle_type=vehicle_type,
        max_walking_distance_m=max_walking_distance_m,
        duration_minutes=duration_minutes,
        preference=preference,
        availability_filter=availability_filter,
        sort_by=sort_by,
    )


@app.get("/api/lots/{lot_id}")
def get_parking_lot(lot_id: int, db: Session = Depends(get_db)):
    lot = db.query(ParkingLot).filter(ParkingLot.id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail="Parking lot not found.")

    recent_history = (
        db.query(HistoricalOccupancy)
        .filter(HistoricalOccupancy.lot_id == lot_id)
        .order_by(desc(HistoricalOccupancy.timestamp))
        .limit(96)  # last 24 hours at 15-min intervals
        .all()
    )
    recent_history = list(reversed(recent_history))

    floors_count = (
        db.query(func.count(ParkingFloor.id))
        .filter(ParkingFloor.lot_id == lot_id)
        .scalar()
        or 0
    )
    zones_count = (
        db.query(func.count(ParkingZone.id))
        .filter(ParkingZone.lot_id == lot_id)
        .scalar()
        or 0
    )

    return {
        "lot": {
            "id": lot.id,
            "name": lot.name,
            "address": lot.address,
            "area": lot.area,
            "lot_type": lot.lot_type,
            "latitude": lot.latitude,
            "longitude": lot.longitude,
            "capacity": lot.capacity,
            "bookable_capacity": int(lot.bookable_capacity or 0),
            "price_per_hour": lot.price_per_hour,
            "supported_vehicles": lot.supported_vehicles,
            "opening_time": lot.opening_time,
            "closing_time": lot.closing_time,
            "is_24_hours": lot.is_24_hours,
            "floors_count": int(floors_count),
            "zones_count": int(zones_count),
            "entrances": [e.model_dump() for e in parse_lot_entrances(lot)],
        },
        "availability_source": "Baseline" if recent_history else "Unknown",
        "data_label": "Simulated data",
        "recent_24h": [
            {
                "timestamp": h.timestamp.isoformat(),
                "occupied_slots": h.occupied_slots,
                "free_slots": max(0, lot.capacity - h.occupied_slots),
                "occupancy_rate": h.occupancy_rate,
                "source_type": h.source_type,
            }
            for h in recent_history
        ],
    }


def _parse_target_datetime(arrival_time: Optional[str]) -> datetime:
    if not arrival_time:
        return (datetime.now() + timedelta(minutes=30)).replace(second=0, microsecond=0)
    cleaned = arrival_time.strip().replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(cleaned)
        return parsed.replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="Invalid arrival_time format. Use ISO format such as 2026-11-28T18:00:00.",
        ) from exc


@app.get("/api/predict", response_model=PredictResponse)
def predict_parking_availability(
    lot_id: int = Query(..., ge=1),
    arrival_time: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    lot = db.query(ParkingLot).filter(ParkingLot.id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail=f"Parking lot #{lot_id} was not found.")
    target_dt = _parse_target_datetime(arrival_time)
    if target_dt < datetime.now() - timedelta(days=7):
        raise HTTPException(status_code=422, detail="arrival_time cannot be more than 7 days in the past.")
    if target_dt > datetime.now() + timedelta(days=30):
        raise HTTPException(status_code=422, detail="arrival_time cannot be more than 30 days ahead.")
    return predict_for_lot(db, lot, target_dt, persist=True)


@app.get("/api/dashboard/metrics", response_model=DashboardMetricsResponse)
def get_prediction_dashboard_metrics(
    lot_id: int = Query(1, ge=1),
    arrival_time: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    lots = db.query(ParkingLot).order_by(ParkingLot.id.asc()).all()
    if not lots:
        raise HTTPException(status_code=404, detail="No parking lots available.")
    lot = next((item for item in lots if item.id == lot_id), None)
    if not lot:
        raise HTTPException(status_code=404, detail=f"Parking lot #{lot_id} was not found.")

    target_dt = _parse_target_datetime(arrival_time)
    artifacts = ensure_models_loaded(db)
    dataset_quality = inspect_historical_dataset(db)
    selected_prediction = predict_for_lot(db, lot, target_dt, persist=False, artifacts=artifacts)
    forecast_24h = build_24h_forecast_curve(db, lot, target_dt, artifacts=artifacts)

    return {
        "evaluation_notice": EVALUATION_NOTICE,
        "lot": {
            "id": lot.id,
            "name": lot.name,
            "area": lot.area,
            "lot_type": lot.lot_type,
            "capacity": lot.capacity,
        },
        "all_lots": [
            {
                "id": item.id,
                "name": item.name,
                "area": item.area,
                "lot_type": item.lot_type,
                "capacity": item.capacity,
            }
            for item in lots
        ],
        "dataset_quality": dataset_quality,
        "model_metrics": artifacts.metrics,
        "selected_prediction": selected_prediction,
        "forecast_24h": forecast_24h,
        "actual_vs_predicted": artifacts.lot_test_series.get(lot.id, []),
        "daily_pattern": artifacts.lot_daily_pattern.get(lot.id, []),
    }


@app.post("/api/searches", response_model=SearchResponse, status_code=201)
def create_search(payload: SearchCreate, db: Session = Depends(get_db)):
    try:
        arrival_dt = payload.parsed_arrival_datetime()
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    search_row = Search(
        user_id=None,
        destination=payload.destination,
        destination_lat=payload.destination_lat,
        destination_lng=payload.destination_lng,
        arrival_time=arrival_dt,
        vehicle_type=payload.vehicle_type,
        duration_minutes=payload.duration_minutes,
        max_walking_distance_m=payload.max_walking_distance_m,
        preference=payload.preference,
    )
    db.add(search_row)
    db.commit()
    db.refresh(search_row)
    return search_row


@app.get("/api/searches", response_model=list[SearchResponse])
def list_recent_searches(limit: int = Query(10, ge=1, le=50), db: Session = Depends(get_db)):
    return db.query(Search).order_by(desc(Search.created_at)).limit(limit).all()


@app.post("/api/pipeline/run", response_model=PipelineRunResponse)
def trigger_data_pipeline(
    reprocess_all: bool = Query(False),
    db: Session = Depends(get_db),
):
    result = run_data_pipeline(db, reprocess_all=reprocess_all)
    return PipelineRunResponse(**result)


@app.get("/api/pipeline/status", response_model=PipelineStatusResponse)
def get_pipeline_status(db: Session = Depends(get_db)):
    inspector = inspect(engine)
    total_lots = db.query(func.count(ParkingLot.id)).scalar() or 0
    total_raw = db.query(func.count(OccupancyRecord.id)).scalar() or 0
    unprocessed = (
        db.query(func.count(OccupancyRecord.id))
        .filter(OccupancyRecord.is_processed.is_(False))
        .scalar()
        or 0
    )
    total_hist = db.query(func.count(HistoricalOccupancy.id)).scalar() or 0
    sim_count = (
        db.query(func.count(HistoricalOccupancy.id))
        .filter(HistoricalOccupancy.source_type == "simulated")
        .scalar()
        or 0
    )
    live_count = (
        db.query(func.count(HistoricalOccupancy.id))
        .filter(HistoricalOccupancy.source_type == "live")
        .scalar()
        or 0
    )
    min_ts, max_ts = db.query(
        func.min(HistoricalOccupancy.timestamp),
        func.max(HistoricalOccupancy.timestamp),
    ).first()

    return PipelineStatusResponse(
        database_engine=DB_ENGINE_NAME,
        total_lots=int(total_lots),
        total_raw_occupancy_records=int(total_raw),
        unprocessed_occupancy_records=int(unprocessed),
        total_historical_records=int(total_hist),
        simulated_records=int(sim_count),
        live_records=int(live_count),
        earliest_timestamp=min_ts,
        latest_timestamp=max_ts,
        tables=sorted(inspector.get_table_names()),
    )


@app.post("/api/seed")
def seed_endpoint(force: bool = Query(False), db: Session = Depends(get_db)):
    return seed_greater_noida_data(db, force=force)


# --- Phase 3: Authentication & Owner Facility Management ---


@app.post("/api/auth/register", response_model=AuthResponse, status_code=201)
def register_user(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    existing = db.query(User).filter(func.lower(User.email) == payload.email).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists.",
        )

    user = User(
        name=payload.name,
        email=payload.email,
        password_hash=hash_password(payload.password),
        role=payload.role,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = create_access_token(user)
    set_session_cookie(response, request, token)
    return AuthResponse(
        access_token=token,
        user=UserPublic.model_validate(user),
    )


@app.post("/api/auth/login", response_model=AuthResponse)
def login_user(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(func.lower(User.email) == payload.email).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    sync_user_tier_if_qualified(db, user)
    token = create_access_token(user)
    set_session_cookie(response, request, token)
    return AuthResponse(
        access_token=token,
        user=UserPublic.model_validate(user),
    )


@app.post("/api/auth/logout")
def logout_user(request: Request, response: Response):
    clear_session_cookie(response, request)
    return {"ok": True, "message": "Signed out successfully."}


@app.get("/api/auth/session", response_model=SessionResponse)
def get_auth_session(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not current_user:
        return SessionResponse(authenticated=False, access_token=None, user=None)
    sync_user_tier_if_qualified(db, current_user)
    return SessionResponse(
        authenticated=True,
        access_token=create_access_token(current_user),
        user=UserPublic.model_validate(current_user),
    )


@app.get("/api/auth/me", response_model=UserPublic)
def get_current_profile(
    current_user: User = Depends(require_authenticated_user),
    db: Session = Depends(get_db),
):
    sync_user_tier_if_qualified(db, current_user)
    return UserPublic.model_validate(current_user)


def _get_owned_lot_or_error(db: Session, lot_id: int, owner_id: int) -> ParkingLot:
    lot = db.query(ParkingLot).filter(ParkingLot.id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail=f"Parking facility #{lot_id} was not found.")
    if lot.owner_id != owner_id:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to manage this parking facility.",
        )
    return lot


def _serialize_owner_facilities(
    db: Session,
    facilities: list[ParkingLot],
) -> tuple[list[OwnerFacilityResponse], int, int]:
    lot_ids = [item.id for item in facilities]
    floor_counts: dict[int, int] = {}
    zone_counts: dict[int, int] = {}
    if lot_ids:
        floor_counts = {
            int(lid): int(cnt or 0)
            for lid, cnt in db.query(ParkingFloor.lot_id, func.count(ParkingFloor.id))
            .filter(ParkingFloor.lot_id.in_(lot_ids))
            .group_by(ParkingFloor.lot_id)
            .all()
        }
        zone_counts = {
            int(lid): int(cnt or 0)
            for lid, cnt in db.query(ParkingZone.lot_id, func.count(ParkingZone.id))
            .filter(ParkingZone.lot_id.in_(lot_ids))
            .group_by(ParkingZone.lot_id)
            .all()
        }

    serialized: list[OwnerFacilityResponse] = []
    for item in facilities:
        base = OwnerFacilityResponse.model_validate(item)
        base.floors_count = floor_counts.get(item.id, 0)
        base.zones_count = zone_counts.get(item.id, 0)
        serialized.append(base)
    return serialized, sum(floor_counts.values()), sum(zone_counts.values())


@app.get("/api/owner/dashboard", response_model=OwnerDashboardResponse)
def get_owner_dashboard(
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    facilities = (
        db.query(ParkingLot)
        .filter(ParkingLot.owner_id == owner.id)
        .order_by(ParkingLot.created_at.desc(), ParkingLot.id.desc())
        .all()
    )
    total_facilities = len(facilities)
    active_facilities = sum(1 for item in facilities if item.is_active)
    inactive_facilities = total_facilities - active_facilities
    total_capacity = sum(int(item.capacity) for item in facilities)
    total_bookable = sum(int(item.bookable_capacity) for item in facilities)
    serialized_facilities, total_floors, total_zones = _serialize_owner_facilities(db, facilities)

    booking_stats_dict = get_owner_dashboard_booking_stats(db, owner.id)

    summary = OwnerDashboardSummary(
        total_facilities=total_facilities,
        active_facilities=active_facilities,
        inactive_facilities=inactive_facilities,
        total_capacity=total_capacity,
        total_bookable_capacity=total_bookable,
        total_floors=total_floors,
        total_zones=total_zones,
        booking_stats=OwnerBookingStats(**booking_stats_dict),
    )
    return OwnerDashboardResponse(
        owner=UserPublic.model_validate(owner),
        summary=summary,
        facilities=serialized_facilities,
    )


@app.get("/api/owner/facilities", response_model=list[OwnerFacilityResponse])
def list_owner_facilities(
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    facilities = (
        db.query(ParkingLot)
        .filter(ParkingLot.owner_id == owner.id)
        .order_by(ParkingLot.created_at.desc(), ParkingLot.id.desc())
        .all()
    )
    serialized_facilities, _tf, _tz = _serialize_owner_facilities(db, facilities)
    return serialized_facilities


@app.post("/api/owner/facilities", response_model=OwnerFacilityResponse, status_code=201)
def create_owner_facility(
    payload: OwnerFacilityCreate,
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    try:
        payload.validate_business_rules()
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    duplicate = (
        db.query(ParkingLot)
        .filter(func.lower(ParkingLot.name) == payload.name.lower())
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=409,
            detail="A parking facility with this name already exists.",
        )

    opening = "00:00" if payload.is_24_hours else payload.opening_time
    closing = "24:00" if payload.is_24_hours else payload.closing_time

    lot = ParkingLot(
        owner_id=owner.id,
        name=payload.name,
        address=payload.address,
        area=payload.area,
        lot_type=payload.lot_type,
        latitude=round(float(payload.latitude), 6),
        longitude=round(float(payload.longitude), 6),
        capacity=payload.capacity,
        bookable_capacity=payload.bookable_capacity,
        price_per_hour=round(float(payload.price_per_hour), 2),
        supported_vehicles=payload.supported_vehicles,
        opening_time=opening,
        closing_time=closing,
        is_24_hours=payload.is_24_hours,
        is_active=payload.is_active,
    )
    db.add(lot)
    db.commit()
    db.refresh(lot)
    return OwnerFacilityResponse.model_validate(lot)


@app.put("/api/owner/facilities/{lot_id}", response_model=OwnerFacilityResponse)
def update_owner_facility(
    lot_id: int,
    payload: OwnerFacilityUpdate,
    owner: User = Depends(require_owner_user),
):
    try:
        payload.validate_business_rules()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _tx(tx_db: Session) -> OwnerFacilityResponse:
        lot = _get_owned_lot_or_error(tx_db, lot_id, owner.id)
        duplicate = (
            tx_db.query(ParkingLot)
            .filter(
                func.lower(ParkingLot.name) == payload.name.lower(),
                ParkingLot.id != lot_id,
            )
            .first()
        )
        if duplicate:
            raise HTTPException(
                status_code=409,
                detail="Another parking facility already uses this name.",
            )

        check_lot_capacity_reduction_allowed(tx_db, lot, payload.capacity, payload.bookable_capacity)

        lot.name = payload.name
        lot.address = payload.address
        lot.area = payload.area
        lot.lot_type = payload.lot_type
        lot.latitude = round(float(payload.latitude), 6)
        lot.longitude = round(float(payload.longitude), 6)
        lot.capacity = payload.capacity
        lot.bookable_capacity = payload.bookable_capacity
        lot.price_per_hour = round(float(payload.price_per_hour), 2)
        lot.supported_vehicles = payload.supported_vehicles
        lot.is_24_hours = payload.is_24_hours
        lot.opening_time = "00:00" if payload.is_24_hours else payload.opening_time
        lot.closing_time = "24:00" if payload.is_24_hours else payload.closing_time
        lot.is_active = payload.is_active

        tx_db.flush()
        tx_db.refresh(lot)
        serialized, _tf, _tz = _serialize_owner_facilities(tx_db, [lot])
        return serialized[0]

    return run_atomic_tx(_tx)


@app.patch("/api/owner/facilities/{lot_id}/status", response_model=OwnerFacilityResponse)
def update_owner_facility_status(
    lot_id: int,
    payload: OwnerFacilityStatusUpdate,
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    lot = _get_owned_lot_or_error(db, lot_id, owner.id)
    lot.is_active = payload.is_active
    db.commit()
    db.refresh(lot)
    return OwnerFacilityResponse.model_validate(lot)


# --- Phase 4: Smart Booking, Temporary Holds, Test-Mode Payment, Ledger & QR Verification ---


@app.get("/api/bookings/policy", response_model=CancellationPolicySummary)
def get_booking_cancellation_policy_endpoint():
    return get_cancellation_policy_summary()


@app.get("/api/bookings/availability", response_model=BookingAvailabilityResponse)
def check_booking_availability_endpoint(
    lot_id: int = Query(..., ge=1),
    start_time: str = Query(..., min_length=10, max_length=40),
    end_time: str = Query(..., min_length=10, max_length=40),
    vehicle_type: str = Query("car"),
    spaces: int = Query(1, ge=1, le=20),
    redeem_points: int = Query(0, ge=0, le=100000),
    floor_id: Optional[int] = Query(None, ge=1),
    zone_id: Optional[int] = Query(None, ge=1),
    preference: str = Query("best_match"),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    return get_booking_availability(
        db,
        lot_id=lot_id,
        start_time_raw=start_time,
        end_time_raw=end_time,
        vehicle_type=vehicle_type,
        spaces_requested=spaces,
        user=current_user,
        redeem_points=redeem_points,
        floor_id=floor_id,
        zone_id=zone_id,
        preference=preference,
    )


@app.post("/api/bookings/hold", response_model=BookingRecordResponse, status_code=201)
def create_booking_hold_endpoint(
    payload: BookingHoldRequest,
    current_user: User = Depends(require_authenticated_user),
):
    return create_booking_hold(current_user, payload)


@app.post("/api/bookings/{booking_id}/pay", response_model=BookingRecordResponse)
def pay_booking_endpoint(
    booking_id: int,
    payload: BookingPayRequest,
    current_user: User = Depends(require_authenticated_user),
):
    return process_booking_payment(booking_id, current_user, payload)


@app.get("/api/bookings/{booking_id}/cancellation-preview", response_model=CancellationPreviewResponse)
def get_cancellation_preview_endpoint(
    booking_id: int,
    current_user: User = Depends(require_authenticated_user),
    db: Session = Depends(get_db),
):
    return get_cancellation_preview(db, booking_id, current_user)


@app.post("/api/bookings/{booking_id}/cancel", response_model=BookingRecordResponse)
def cancel_booking_endpoint(
    booking_id: int,
    payload: Optional[BookingCancelRequest] = None,
    current_user: User = Depends(require_authenticated_user),
):
    return cancel_booking(booking_id, current_user, reason=payload.reason if payload else None)


@app.get("/api/bookings/my", response_model=DriverBookingsListResponse)
def list_my_bookings_endpoint(
    current_user: User = Depends(require_authenticated_user),
    db: Session = Depends(get_db),
):
    return list_driver_bookings(db, current_user)


@app.get("/api/bookings/{booking_id}", response_model=BookingRecordResponse)
def get_booking_detail_endpoint(
    booking_id: int,
    current_user: User = Depends(require_authenticated_user),
    db: Session = Depends(get_db),
):
    return get_booking_detail(db, booking_id, current_user)


@app.get("/api/owner/bookings", response_model=OwnerBookingsListResponse)
def list_owner_bookings_endpoint(
    lot_id: Optional[int] = Query(None, ge=1),
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    return list_owner_bookings(db, owner, lot_id=lot_id)


@app.get("/api/owner/incidents", response_model=OwnerIncidentsResponse)
def list_owner_incidents_endpoint(
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    return list_owner_incidents(db, owner)


@app.get("/api/owner/ledger", response_model=OwnerLedgerResponse)
def list_owner_ledger_endpoint(
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    return list_owner_ledger(db, owner)


@app.post("/api/owner/bookings/verify-qr", response_model=OwnerQrVerifyResponse)
def verify_owner_qr_endpoint(
    payload: OwnerQrVerifyRequest,
    owner: User = Depends(require_owner_user),
):
    return verify_owner_qr_booking(owner, payload.qr_token, action=payload.action)


@app.post("/api/owner/bookings/{booking_id}/cancel", response_model=BookingRecordResponse)
def cancel_owner_booking_endpoint(
    booking_id: int,
    payload: OwnerBookingCancelRequest,
    owner: User = Depends(require_owner_user),
):
    return cancel_owner_booking(
        owner,
        booking_id,
        reason=payload.reason,
        is_facility_issue=payload.is_facility_issue,
    )


@app.post("/api/owner/bookings/{booking_id}/no-show", response_model=BookingRecordResponse)
def mark_owner_no_show_endpoint(
    booking_id: int,
    owner: User = Depends(require_owner_user),
):
    return mark_owner_no_show(owner, booking_id)


@app.post("/api/owner/bookings/{booking_id}/check-out", response_model=BookingRecordResponse)
def checkout_owner_booking_endpoint(
    booking_id: int,
    owner: User = Depends(require_owner_user),
):
    return checkout_owner_booking(owner, booking_id)


# --- Phase 5: Rewards, Loyalty Points, Membership Tiers & Customer Retention ---


@app.get("/api/loyalty/policy", response_model=LoyaltyPolicySummary)
def get_loyalty_policy_endpoint():
    return get_loyalty_policy_summary()


@app.get("/api/loyalty/me", response_model=CustomerLoyaltyProfileResponse)
def get_my_loyalty_profile_endpoint(
    current_user: User = Depends(require_authenticated_user),
    db: Session = Depends(get_db),
):
    return get_customer_loyalty_profile(db, current_user)


@app.get("/api/owner/retention", response_model=OwnerRetentionResponse)
def get_owner_retention_endpoint(
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    return get_owner_retention_analytics(db, owner)


# --- Phase 6: Multi-Level Floors, Zones, Smart Recommendations & Zone Telemetry ---


@app.get("/api/lots/{lot_id}/zones", response_model=LotZonesExplorerResponse)
def get_lot_zones_explorer_endpoint(
    lot_id: int,
    start_time: Optional[str] = Query(None, min_length=10, max_length=40),
    end_time: Optional[str] = Query(None, min_length=10, max_length=40),
    vehicle_type: str = Query("car"),
    spaces: int = Query(1, ge=1, le=20),
    preference: str = Query("best_match"),
    entrance: Optional[str] = Query(None, max_length=120),
    db: Session = Depends(get_db),
):
    lot = db.query(ParkingLot).filter(ParkingLot.id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail=f"Parking facility #{lot_id} was not found.")

    vt = vehicle_type.strip().lower()
    if vt not in {"car", "bike", "all"}:
        raise HTTPException(status_code=422, detail="vehicle_type must be 'car', 'bike', or 'all'.")
    pref = preference.strip().lower()
    if pref not in {"best_match", "cheapest", "nearest", "best_availability"}:
        raise HTTPException(
            status_code=422,
            detail="preference must be one of: best_match, cheapest, nearest, best_availability.",
        )

    start_dt: Optional[datetime] = None
    end_dt: Optional[datetime] = None
    if start_time or end_time:
        if not (start_time and end_time):
            raise HTTPException(
                status_code=422,
                detail="Provide both start_time and end_time when checking zone window availability.",
            )
        start_dt, end_dt, _dur = validate_booking_window(start_time, end_time)

    evaluated = evaluate_facility_zones(
        db,
        lot,
        start_dt=start_dt,
        end_dt=end_dt,
        vehicle_type=vt,
        spaces=spaces,
        preference=pref,
        entrance=entrance,
    )
    return serialize_explorer_response(evaluated)


@app.get("/api/owner/facilities/{lot_id}/structure", response_model=LotZonesExplorerResponse)
def get_owner_facility_structure_endpoint(
    lot_id: int,
    owner: User = Depends(require_owner_user),
    db: Session = Depends(get_db),
):
    return get_owner_facility_structure(db, owner, lot_id)


@app.put("/api/owner/facilities/{lot_id}/entrances", response_model=LotZonesExplorerResponse)
def update_owner_facility_entrances_endpoint(
    lot_id: int,
    payload: FacilityEntrancesUpdateRequest,
    owner: User = Depends(require_owner_user),
):
    return update_owner_facility_entrances(owner, lot_id, payload)


@app.post("/api/owner/facilities/{lot_id}/floors", response_model=LotZonesExplorerResponse, status_code=201)
def create_owner_floor_endpoint(
    lot_id: int,
    payload: ParkingFloorCreate,
    owner: User = Depends(require_owner_user),
):
    return create_owner_floor(owner, lot_id, payload)


@app.put("/api/owner/floors/{floor_id}", response_model=LotZonesExplorerResponse)
def update_owner_floor_endpoint(
    floor_id: int,
    payload: ParkingFloorUpdate,
    owner: User = Depends(require_owner_user),
):
    return update_owner_floor(owner, floor_id, payload)


@app.delete("/api/owner/floors/{floor_id}", response_model=LotZonesExplorerResponse)
def delete_owner_floor_endpoint(
    floor_id: int,
    owner: User = Depends(require_owner_user),
):
    return delete_owner_floor(owner, floor_id)


@app.post("/api/owner/floors/{floor_id}/zones", response_model=LotZonesExplorerResponse, status_code=201)
def create_owner_zone_endpoint(
    floor_id: int,
    payload: ParkingZoneCreate,
    owner: User = Depends(require_owner_user),
):
    return create_owner_zone(owner, floor_id, payload)


@app.put("/api/owner/zones/{zone_id}", response_model=LotZonesExplorerResponse)
def update_owner_zone_endpoint(
    zone_id: int,
    payload: ParkingZoneUpdate,
    owner: User = Depends(require_owner_user),
):
    return update_owner_zone(owner, zone_id, payload)


@app.patch("/api/owner/zones/{zone_id}/availability", response_model=LotZonesExplorerResponse)
def toggle_owner_zone_availability_endpoint(
    zone_id: int,
    payload: ZoneAvailabilityToggleRequest,
    owner: User = Depends(require_owner_user),
):
    return toggle_owner_zone_availability(owner, zone_id, payload)


@app.delete("/api/owner/zones/{zone_id}", response_model=LotZonesExplorerResponse)
def delete_owner_zone_endpoint(
    zone_id: int,
    owner: User = Depends(require_owner_user),
):
    return delete_owner_zone(owner, zone_id)


@app.post("/api/owner/zones/{zone_id}/telemetry")
def ingest_zone_telemetry_endpoint(
    zone_id: int,
    payload: ZoneTelemetryIngestRequest,
    owner: User = Depends(require_owner_user),
):
    return ingest_zone_telemetry(owner, zone_id, payload)


# Serve built Vite SPA in production when dist/ exists
DIST_DIR = Path(__file__).resolve().parent.parent / "dist"
if DIST_DIR.exists():
    assets_dir = DIST_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API route not found")
        target = DIST_DIR / full_path
        if full_path and target.is_file():
            return FileResponse(str(target))
        return FileResponse(str(DIST_DIR / "index.html"))
