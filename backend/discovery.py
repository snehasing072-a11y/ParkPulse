from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.geocoding import InvalidDestinationError, geocode_destination, haversine_meters
from backend.ml import ensure_models_loaded, predict_for_lot
from backend.models import ParkingFloor, ParkingLot, ParkingZone, Search

VALID_VEHICLES = {"car", "bike", "all"}
VALID_PREFERENCES = {"best_match", "cheapest", "nearest", "best_availability"}
VALID_AVAILABILITY_FILTERS = {"all", "high", "moderate"}
VALID_SORT_BY = {"preference", "distance", "price", "availability"}


def _parse_hhmm_minutes(hhmm: str) -> int:
    parts = hhmm.strip().split(":")
    hh = int(parts[0])
    mm = int(parts[1])
    return hh * 60 + mm


def _is_lot_open_at(lot: ParkingLot, arrival_dt: datetime) -> tuple[bool, bool]:
    """Return (is_open_at_arrival, closes_before_departure)."""
    if lot.is_24_hours:
        return True, False
    open_m = _parse_hhmm_minutes(lot.opening_time)
    close_m = _parse_hhmm_minutes(lot.closing_time)
    arrival_m = arrival_dt.hour * 60 + arrival_dt.minute
    if close_m <= open_m:
        # Overnight wrap if ever configured
        is_open = arrival_m >= open_m or arrival_m < close_m
        return is_open, False
    is_open = open_m <= arrival_m < close_m
    return is_open, False


def _closes_during_stay(lot: ParkingLot, arrival_dt: datetime, duration_minutes: int) -> bool:
    if lot.is_24_hours:
        return False
    open_m = _parse_hhmm_minutes(lot.opening_time)
    close_m = _parse_hhmm_minutes(lot.closing_time)
    arrival_m = arrival_dt.hour * 60 + arrival_dt.minute
    if close_m <= open_m:
        return False
    return (arrival_m + duration_minutes) > close_m


def _availability_status(rate: Optional[float]) -> str:
    if rate is None:
        return "unknown"
    if rate < 0.60:
        return "high"
    if rate < 0.85:
        return "moderate"
    return "low"


def _compute_match_score(
    distance_m: int,
    max_distance_m: int,
    price_per_hour: float,
    max_price: float,
    free_slots: Optional[int],
    max_free: int,
    preference: str,
) -> float:
    dist_score = 1.0 - min(1.0, distance_m / max(max_distance_m, 1))
    price_score = 1.0 - min(1.0, price_per_hour / max(max_price, 1.0))
    avail_score = (free_slots / max(max_free, 1)) if free_slots is not None and max_free > 0 else 0.0

    if preference == "nearest":
        return round(0.75 * dist_score + 0.15 * avail_score + 0.10 * price_score, 4)
    if preference == "cheapest":
        return round(0.70 * price_score + 0.20 * dist_score + 0.10 * avail_score, 4)
    if preference == "best_availability":
        return round(0.70 * avail_score + 0.20 * dist_score + 0.10 * price_score, 4)
    # best_match balanced weighting
    return round(0.45 * avail_score + 0.35 * dist_score + 0.20 * price_score, 4)


def run_discovery(
    db: Session,
    *,
    search_id: Optional[int] = None,
    destination: Optional[str] = None,
    destination_lat: Optional[float] = None,
    destination_lng: Optional[float] = None,
    arrival_date: Optional[str] = None,
    arrival_time: Optional[str] = None,
    vehicle_type: Optional[str] = None,
    max_walking_distance_m: Optional[int] = None,
    duration_minutes: Optional[int] = None,
    preference: Optional[str] = None,
    availability_filter: str = "all",
    sort_by: str = "preference",
) -> dict:
    saved_search: Optional[Search] = None
    if search_id is not None:
        saved_search = db.query(Search).filter(Search.id == search_id).first()
        if not saved_search:
            raise HTTPException(status_code=404, detail=f"Search #{search_id} was not found.")

    resolved_destination = destination if destination is not None else (saved_search.destination if saved_search else None)
    resolved_lat = destination_lat if destination_lat is not None else (
        saved_search.destination_lat if (saved_search and destination is None) else None
    )
    resolved_lng = destination_lng if destination_lng is not None else (
        saved_search.destination_lng if (saved_search and destination is None) else None
    )

    if arrival_date is not None or arrival_time is not None:
        base_dt = saved_search.arrival_time if saved_search else (datetime.now() + timedelta(minutes=30))
        date_str = arrival_date or base_dt.strftime("%Y-%m-%d")
        time_str = arrival_time or base_dt.strftime("%H:%M")
        try:
            resolved_arrival = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="Please provide a valid arrival_date (YYYY-MM-DD) and arrival_time (HH:MM).",
            ) from exc
        if resolved_arrival < datetime.now() - timedelta(minutes=15):
            raise HTTPException(status_code=422, detail="Arrival date and time cannot be in the past.")
        if resolved_arrival > datetime.now() + timedelta(days=30):
            raise HTTPException(status_code=422, detail="Arrival date cannot be more than 30 days ahead.")
    elif saved_search is not None:
        resolved_arrival = saved_search.arrival_time
    else:
        resolved_arrival = (datetime.now() + timedelta(minutes=30)).replace(second=0, microsecond=0)

    resolved_vehicle = (vehicle_type or (saved_search.vehicle_type if saved_search else "car")).strip().lower()
    if resolved_vehicle not in VALID_VEHICLES:
        raise HTTPException(status_code=422, detail="vehicle_type must be 'car', 'bike', or 'all'.")

    resolved_walk = max_walking_distance_m if max_walking_distance_m is not None else (
        saved_search.max_walking_distance_m if saved_search else 800
    )
    if not (100 <= resolved_walk <= 5000):
        raise HTTPException(status_code=422, detail="max_walking_distance_m must be between 100 and 5000.")

    resolved_duration = duration_minutes if duration_minutes is not None else (
        saved_search.duration_minutes if saved_search else 120
    )
    if not (15 <= resolved_duration <= 1440):
        raise HTTPException(status_code=422, detail="duration_minutes must be between 15 and 1440.")

    resolved_preference = (preference or (saved_search.preference if saved_search else "best_match")).strip().lower()
    if resolved_preference not in VALID_PREFERENCES:
        raise HTTPException(
            status_code=422,
            detail="preference must be one of: best_match, cheapest, nearest, best_availability.",
        )

    avail_filter = availability_filter.strip().lower()
    if avail_filter not in VALID_AVAILABILITY_FILTERS:
        raise HTTPException(status_code=422, detail="availability_filter must be 'all', 'high', or 'moderate'.")

    sort_mode = sort_by.strip().lower()
    if sort_mode not in VALID_SORT_BY:
        raise HTTPException(status_code=422, detail="sort_by must be preference, distance, price, or availability.")

    # Geocode destination (or use explicit coordinates)
    try:
        geo = geocode_destination(resolved_destination, lat=resolved_lat, lng=resolved_lng)
    except InvalidDestinationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "message": str(exc),
                "errors": [{"field": "destination", "message": str(exc)}],
            },
        ) from exc

    # Load active lots and prepare trained ML artifacts (never overwrites fresh Live data)
    lots = (
        db.query(ParkingLot)
        .filter(ParkingLot.is_active.is_(True))
        .order_by(ParkingLot.id.asc())
        .all()
    )
    ml_artifacts = ensure_models_loaded(db)

    floor_counts = dict(
        db.query(ParkingFloor.lot_id, func.count(ParkingFloor.id))
        .group_by(ParkingFloor.lot_id)
        .all()
    )
    zone_counts = dict(
        db.query(ParkingZone.lot_id, func.count(ParkingZone.id))
        .group_by(ParkingZone.lot_id)
        .all()
    )

    excluded_vehicle_count = 0
    excluded_closed_count = 0
    excluded_availability_count = 0
    eligible_lots: list[dict] = []

    for lot in lots:
        # 1. Vehicle compatibility check
        if resolved_vehicle in {"car", "bike"} and lot.supported_vehicles not in {resolved_vehicle, "both"}:
            excluded_vehicle_count += 1
            continue

        # 2. Operating hours check at arrival time
        is_open, _ = _is_lot_open_at(lot, resolved_arrival)
        if not is_open:
            excluded_closed_count += 1
            continue

        pred = predict_for_lot(db, lot, resolved_arrival, persist=False, artifacts=ml_artifacts)
        occ_slots = pred["predicted_occupied_slots"]
        free_slots = pred["predicted_free_slots"]
        occ_rate = pred["predicted_occupancy_rate"]
        avail_source = pred["availability_source"]
        data_label = pred["data_label"]
        latest_ts = datetime.fromisoformat(pred["last_updated"]) if pred["last_updated"] else None

        status = _availability_status(occ_rate)
        if avail_filter == "high" and status != "high":
            excluded_availability_count += 1
            continue
        if avail_filter == "moderate" and status not in {"high", "moderate"}:
            excluded_availability_count += 1
            continue

        distance_m = int(
            round(haversine_meters(geo["latitude"], geo["longitude"], lot.latitude, lot.longitude))
        )
        walking_min = max(1, int(round(distance_m / 78.0))) if distance_m > 0 else 1
        est_cost = round(float(lot.price_per_hour) * (resolved_duration / 60.0), 2)
        closes_early = _closes_during_stay(lot, resolved_arrival, resolved_duration)

        eligible_lots.append(
            {
                "id": lot.id,
                "name": lot.name,
                "address": lot.address,
                "area": lot.area,
                "lot_type": lot.lot_type,
                "latitude": lot.latitude,
                "longitude": lot.longitude,
                "capacity": lot.capacity,
                "price_per_hour": lot.price_per_hour,
                "estimated_total_cost": est_cost,
                "supported_vehicles": lot.supported_vehicles,
                "opening_time": lot.opening_time,
                "closing_time": lot.closing_time,
                "is_24_hours": lot.is_24_hours,
                "closes_before_departure": closes_early,
                "distance_m": distance_m,
                "estimated_walking_minutes": walking_min,
                "latest_occupied_slots": occ_slots,
                "latest_free_slots": free_slots,
                "latest_occupancy_rate": occ_rate,
                "availability_status": status,
                "availability_source": avail_source,
                "data_label": data_label,
                "latest_timestamp": latest_ts,
                "confidence": pred["confidence"],
                "lower_bound_free_slots": pred["lower_bound_free_slots"],
                "upper_bound_free_slots": pred["upper_bound_free_slots"],
                "high_uncertainty": pred["high_uncertainty"],
                "uncertainty_warning": pred["uncertainty_warning"],
                "floors_count": int(floor_counts.get(lot.id, 0) or 0),
                "zones_count": int(zone_counts.get(lot.id, 0) or 0),
            }
        )

    # 3. Distance filter with gradual radius expansion
    within_requested = [item for item in eligible_lots if item["distance_m"] <= resolved_walk]
    effective_radius = resolved_walk
    radius_expanded = False
    matched_lots = within_requested

    if not matched_lots and eligible_lots:
        expansion_steps = sorted(
            {
                s
                for s in [
                    int(round(resolved_walk * 1.5)),
                    int(round(resolved_walk * 2.0)),
                    resolved_walk + 1000,
                    3000,
                    5000,
                    10000,
                ]
                if s > resolved_walk
            }
        )
        for step_m in expansion_steps:
            candidates = [item for item in eligible_lots if item["distance_m"] <= step_m]
            if candidates:
                matched_lots = candidates
                effective_radius = step_m
                radius_expanded = True
                break

    # 4. Score & sort matched lots
    if matched_lots:
        max_dist = max(item["distance_m"] for item in matched_lots) or 1
        max_price = max(item["price_per_hour"] for item in matched_lots) or 1.0
        max_free = max((item["latest_free_slots"] or 0) for item in matched_lots)
        for item in matched_lots:
            item["score"] = _compute_match_score(
                distance_m=item["distance_m"],
                max_distance_m=max(effective_radius, max_dist),
                price_per_hour=item["price_per_hour"],
                max_price=max_price,
                free_slots=item["latest_free_slots"],
                max_free=max_free,
                preference=resolved_preference,
            )

        effective_sort = sort_mode
        if effective_sort == "preference":
            if resolved_preference == "nearest":
                effective_sort = "distance"
            elif resolved_preference == "cheapest":
                effective_sort = "price"
            elif resolved_preference == "best_availability":
                effective_sort = "availability"

        if effective_sort == "distance":
            matched_lots.sort(key=lambda x: (x["distance_m"], x["estimated_total_cost"], x["id"]))
        elif effective_sort == "price":
            matched_lots.sort(key=lambda x: (x["estimated_total_cost"], x["distance_m"], x["id"]))
        elif effective_sort == "availability":
            matched_lots.sort(
                key=lambda x: (
                    -(x["latest_free_slots"] if x["latest_free_slots"] is not None else -1),
                    x["distance_m"],
                    x["id"],
                )
            )
        else:
            matched_lots.sort(key=lambda x: (-x["score"], x["distance_m"], x["id"]))

    # 5. Clear human-readable status message
    if not matched_lots:
        message = (
            f"No compatible parking lots are open at {resolved_arrival.strftime('%H:%M')} "
            f"for {resolved_vehicle.upper()} in Greater Noida."
        )
    elif radius_expanded:
        message = (
            f"No eligible parking found within {resolved_walk} m. "
            f"Expanded search radius to {effective_radius:,} m and found {len(matched_lots)} lot(s)."
        )
    else:
        message = (
            f"Found {len(matched_lots)} eligible parking lot(s) within {effective_radius:,} m "
            f"of {geo['display_name']}."
        )

    return {
        "search_id": search_id,
        "query": {
            "destination": geo["query"],
            "arrival_time": resolved_arrival.isoformat(),
            "vehicle_type": resolved_vehicle,
            "duration_minutes": resolved_duration,
            "max_walking_distance_m": resolved_walk,
            "preference": resolved_preference,
            "availability_filter": avail_filter,
            "sort_by": sort_mode,
        },
        "geocoding": geo,
        "radius_expanded": radius_expanded,
        "requested_radius_m": resolved_walk,
        "effective_radius_m": effective_radius,
        "total_results": len(matched_lots),
        "excluded_closed_count": excluded_closed_count,
        "excluded_vehicle_count": excluded_vehicle_count,
        "excluded_availability_count": excluded_availability_count,
        "message": message,
        "results": matched_lots,
    }
