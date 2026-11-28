from datetime import datetime, timedelta, timezone
import hmac
import math
import os
import secrets
import threading
from typing import Callable, Optional, TypeVar

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database import DB_ENGINE_NAME, SessionLocal, engine
from backend.loyalty import (
    award_points_and_upgrade_on_completion,
    compute_points_for_parking,
    get_loyalty_config,
    get_tier_discount_pct,
    max_redeemable_points_for_amount,
    normalize_tier,
    points_to_inr,
    reserve_points_on_hold,
    restore_redeemed_points,
)
from backend.models import (
    Booking,
    CancellationIncident,
    Checkin,
    LedgerEntry,
    ParkingLot,
    PaymentTransaction,
    User,
)
from backend.schemas import (
    BookingAvailabilityResponse,
    BookingHoldRequest,
    BookingPayRequest,
    BookingRecordResponse,
    CancellationIncidentResponse,
    CancellationPolicySummary,
    CancellationPreviewResponse,
    DriverBookingsListResponse,
    DriverBookingsSummary,
    LedgerEntryResponse,
    OwnerBookingsListResponse,
    OwnerBookingsSummary,
    OwnerIncidentsResponse,
    OwnerLedgerResponse,
    PricingBreakdown,
)

HOLD_TTL_MINUTES = 10
ACTIVE_CAPACITY_STATUSES = ("held", "confirmed", "checked_in")
CONVENIENCE_FEE_RATE = 0.05
CONVENIENCE_FEE_MIN_INR = 10.0
CONVENIENCE_FEE_MAX_INR = 50.0
MAX_SPACES_PER_BOOKING = 20

_SQLITE_BOOKING_LOCK = threading.RLock()
_T = TypeVar("_T")


def _env_int(name: str, default: int, min_val: int, max_val: int) -> int:
    try:
        val = int(os.environ.get(name, str(default)).strip())
        return max(min_val, min(max_val, val))
    except (ValueError, AttributeError):
        return default


def _env_float(name: str, default: float, min_val: float, max_val: float) -> float:
    try:
        val = float(os.environ.get(name, str(default)).strip())
        return max(min_val, min(max_val, val))
    except (ValueError, AttributeError):
        return default


def get_policy_config() -> dict:
    return {
        "free_cancel_minutes": _env_int("PARK_FREE_CANCEL_MINUTES", 30, 0, 1440),
        "late_fee_rate": _env_float("PARK_LATE_CANCEL_FEE_RATE", 0.20, 0.0, 1.0),
        "late_max_fee_inr": _env_float("PARK_LATE_CANCEL_MAX_FEE_INR", 100.0, 0.0, 5000.0),
        "no_show_grace_minutes": _env_int("PARK_NO_SHOW_GRACE_MINUTES", 30, 0, 1440),
        "no_show_fee_rate": _env_float("PARK_NO_SHOW_FEE_RATE", 0.50, 0.0, 1.0),
        "no_show_max_fee_inr": _env_float("PARK_NO_SHOW_MAX_FEE_INR", 250.0, 0.0, 5000.0),
    }


def get_cancellation_policy_summary() -> CancellationPolicySummary:
    cfg = get_policy_config()
    late_pct = int(round(cfg["late_fee_rate"] * 100))
    ns_pct = int(round(cfg["no_show_fee_rate"] * 100))
    return CancellationPolicySummary(
        free_cancellation_minutes_before=cfg["free_cancel_minutes"],
        late_cancellation_fee_rate=round(cfg["late_fee_rate"], 4),
        late_cancellation_fee_pct=late_pct,
        late_cancellation_max_fee_inr=round(cfg["late_max_fee_inr"], 2),
        no_show_grace_minutes=cfg["no_show_grace_minutes"],
        no_show_fee_rate=round(cfg["no_show_fee_rate"], 4),
        no_show_fee_pct=ns_pct,
        no_show_max_fee_inr=round(cfg["no_show_max_fee_inr"], 2),
        policy_summary=(
            f"Free cancellation up to {cfg['free_cancel_minutes']} min before arrival. "
            f"Late cancellations incur {late_pct}% of the parking charge (capped at ₹{cfg['late_max_fee_inr']:.0f}; convenience fee excluded from penalty). "
            f"Owner cancellations always issue a 100% refund. "
            f"No-show applies {cfg['no_show_grace_minutes']} min after scheduled arrival ({ns_pct}% fee, max ₹{cfg['no_show_max_fee_inr']:.0f})."
        ),
    )


def utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_utc_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_booking_datetime(raw: str, field_name: str = "time") -> datetime:
    cleaned = (raw or "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1]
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
            detail=f"Invalid {field_name} format. Use YYYY-MM-DDTHH:MM.",
        ) from exc


def validate_booking_window(start_raw: str, end_raw: str) -> tuple[datetime, datetime, int]:
    start_dt = parse_booking_datetime(start_raw, "start_time")
    end_dt = parse_booking_datetime(end_raw, "end_time")

    if end_dt <= start_dt:
        raise HTTPException(status_code=422, detail="Departure time must be after arrival time.")

    duration_minutes = int(round((end_dt - start_dt).total_seconds() / 60.0))
    if duration_minutes < 15:
        raise HTTPException(status_code=422, detail="Minimum reservation duration is 15 minutes.")
    if duration_minutes > 1440:
        raise HTTPException(status_code=422, detail="Maximum reservation duration is 24 hours (1440 minutes).")

    now_local = datetime.now()
    if start_dt < now_local - timedelta(minutes=15):
        raise HTTPException(status_code=422, detail="Arrival time cannot be in the past.")
    if start_dt > now_local + timedelta(days=30):
        raise HTTPException(status_code=422, detail="Arrival date cannot be more than 30 days ahead.")

    return start_dt, end_dt, duration_minutes


def _hhmm_to_minutes(hhmm: str) -> int:
    parts = hhmm.strip().split(":")
    return int(parts[0]) * 60 + int(parts[1])


def is_window_within_operating_hours(lot: ParkingLot, start_dt: datetime, end_dt: datetime) -> tuple[bool, Optional[str]]:
    if lot.is_24_hours:
        return True, None

    open_m = _hhmm_to_minutes(lot.opening_time)
    close_m = _hhmm_to_minutes(lot.closing_time)
    arr_m = start_dt.hour * 60 + start_dt.minute

    same_day = start_dt.date() == end_dt.date()
    midnight_end = (
        end_dt.date() == start_dt.date() + timedelta(days=1)
        and end_dt.hour == 0
        and end_dt.minute == 0
    )

    if close_m <= open_m:
        return True, None

    if not same_day and not (midnight_end and close_m == 1440):
        return (
            False,
            f"{lot.name} operates {lot.opening_time}–{lot.closing_time} daily and does not support overnight stays.",
        )

    dep_m = 1440 if midnight_end else (end_dt.hour * 60 + end_dt.minute)
    if arr_m < open_m or dep_m > close_m:
        return (
            False,
            f"Requested window falls outside {lot.name} operating hours ({lot.opening_time}–{lot.closing_time}).",
        )
    return True, None


def calculate_pricing_breakdown(
    price_per_hour: float,
    duration_minutes: int,
    spaces_reserved: int,
    *,
    membership_tier: str = "bronze",
    redeem_points: int = 0,
    user_points_balance: Optional[int] = None,
    strict_points: bool = False,
) -> PricingBreakdown:
    cfg = get_loyalty_config()
    norm_tier = normalize_tier(membership_tier)
    discount_pct = get_tier_discount_pct(norm_tier, cfg)

    hours = duration_minutes / 60.0
    base_parking = round(float(price_per_hour) * hours * int(spaces_reserved), 2)
    tier_discount = round(base_parking * (discount_pct / 100.0), 2) if base_parking > 0 and discount_pct > 0 else 0.0
    after_tier_parking = round(max(0.0, base_parking - tier_discount), 2)

    req_points = max(0, int(redeem_points or 0))
    if req_points > 0:
        if strict_points and req_points < cfg["min_redeem_points"]:
            raise HTTPException(
                status_code=422,
                detail=f"Minimum redemption is {cfg['min_redeem_points']} reward points.",
            )
        if strict_points and user_points_balance is not None and req_points > user_points_balance:
            raise HTTPException(
                status_code=409,
                detail=f"Insufficient reward points balance ({user_points_balance} available, {req_points} requested).",
            )
        avail_bal = int(user_points_balance) if user_points_balance is not None else req_points
        max_pts = max_redeemable_points_for_amount(after_tier_parking, avail_bal, cfg)
        if strict_points and req_points > max_pts:
            raise HTTPException(
                status_code=422,
                detail=f"At most {max_pts} points can be redeemed against ₹{after_tier_parking:.2f} parking charges.",
            )
        applied_points = min(req_points, max_pts) if req_points >= cfg["min_redeem_points"] else 0
    else:
        applied_points = 0

    points_discount = min(after_tier_parking, points_to_inr(applied_points, cfg))
    parking_amount = round(max(0.0, after_tier_parking - points_discount), 2)

    if base_parking <= 0:
        convenience_fee = 0.0
    else:
        raw_fee = parking_amount * CONVENIENCE_FEE_RATE
        convenience_fee = round(min(CONVENIENCE_FEE_MAX_INR, max(CONVENIENCE_FEE_MIN_INR, raw_fee)), 2)
    total_amount = round(parking_amount + convenience_fee, 2)
    estimated_earned = compute_points_for_parking(parking_amount, cfg)

    return PricingBreakdown(
        price_per_hour=round(float(price_per_hour), 2),
        duration_minutes=int(duration_minutes),
        spaces_reserved=int(spaces_reserved),
        base_parking_amount_inr=base_parking,
        membership_tier=norm_tier,
        membership_discount_pct=round(discount_pct, 2),
        membership_discount_inr=tier_discount,
        points_redeemed=applied_points,
        points_discount_inr=round(points_discount, 2),
        estimated_points_earned=estimated_earned,
        parking_amount_inr=parking_amount,
        convenience_fee_inr=convenience_fee,
        convenience_fee_label="ParkPulse convenience fee (5%, min ₹10 / max ₹50)",
        total_amount_inr=total_amount,
        owner_payout_inr=parking_amount,
        parkpulse_revenue_inr=convenience_fee,
        currency="INR",
        payment_mode="test_mode",
    )


def expire_stale_holds(db: Session, *, lot_id: Optional[int] = None, now_utc: Optional[datetime] = None) -> int:
    current = now_utc or utc_now_naive()
    query = db.query(Booking).filter(
        Booking.status == "held",
        Booking.hold_expires_at.isnot(None),
        Booking.hold_expires_at <= current,
    )
    if lot_id is not None:
        query = query.filter(Booking.lot_id == lot_id)

    expired_rows = query.all()
    if not expired_rows:
        return 0
    for row in expired_rows:
        row.status = "expired"
        row.updated_at = current
        restore_redeemed_points(db, booking=row, reason_label="hold expired", now_utc=current)
    db.flush()
    return len(expired_rows)


def _apply_no_show_transition(
    tx_db: Session,
    booking: Booking,
    lot: Optional[ParkingLot],
    *,
    now_utc: datetime,
    now_local: datetime,
) -> None:
    cfg = get_policy_config()
    parking_amt = round(float(booking.parking_amount_inr), 2)
    raw_fee = round(parking_amt * cfg["no_show_fee_rate"], 2)
    no_show_fee = round(min(parking_amt, cfg["no_show_max_fee_inr"], raw_fee), 2)
    parking_refund = round(max(0.0, parking_amt - no_show_fee), 2)
    refund_amount = parking_refund

    booking.status = "no_show"
    booking.hold_expires_at = None
    booking.no_show_marked_at = now_utc
    booking.cancelled_by = "system"
    booking.cancellation_type = "no_show"
    booking.cancellation_reason = (
        f"Marked as no-show after {cfg['no_show_grace_minutes']}-minute arrival grace period elapsed."
    )
    booking.cancellation_fee_inr = no_show_fee
    booking.refund_amount_inr = refund_amount
    booking.updated_at = now_utc

    latest_charge = (
        tx_db.query(PaymentTransaction)
        .filter(
            PaymentTransaction.booking_id == booking.id,
            PaymentTransaction.transaction_type == "charge",
            PaymentTransaction.status == "simulated_succeeded",
        )
        .order_by(PaymentTransaction.id.desc())
        .first()
    )
    if latest_charge:
        existing_refund = (
            tx_db.query(PaymentTransaction.id)
            .filter(
                PaymentTransaction.booking_id == booking.id,
                PaymentTransaction.transaction_type == "refund",
            )
            .first()
        )
        existing_reversal = (
            tx_db.query(LedgerEntry.id)
            .filter(
                LedgerEntry.booking_id == booking.id,
                LedgerEntry.entry_type.in_(["owner_earning_reversal", "parkpulse_fee_reversal", "no_show_fee"]),
            )
            .first()
        )
        if not existing_refund and not existing_reversal:
            refund_ref = f"TESTREF-{secrets.token_hex(6).upper()}"
            booking.refund_reference = refund_ref
            refund_tx = PaymentTransaction(
                booking_id=booking.id,
                user_id=booking.user_id,
                payment_reference=refund_ref,
                transaction_type="refund",
                parent_payment_id=latest_charge.id,
                payment_mode="test_mode",
                payment_method=latest_charge.payment_method,
                parking_amount_inr=parking_refund,
                convenience_fee_inr=0.0,
                total_amount_inr=refund_amount,
                currency="INR",
                status="simulated_refunded" if refund_amount > 0 else "simulated_zero_refund",
                failure_reason=None,
                is_test_mode=True,
                created_at=now_utc,
            )
            tx_db.add(refund_tx)
            tx_db.flush()

            if parking_amt > 0:
                tx_db.add(
                    LedgerEntry(
                        booking_id=booking.id,
                        payment_id=latest_charge.id,
                        lot_id=booking.lot_id,
                        owner_id=lot.owner_id if lot else None,
                        entry_type="owner_earning_reversal",
                        beneficiary_type="facility_owner",
                        amount_inr=-parking_amt,
                        currency="INR",
                        settlement_mode="test_simulated",
                        description=f"Test-mode parking charge reversal on no-show for {booking.booking_reference}",
                        created_at=now_utc,
                    )
                )
            if no_show_fee > 0:
                tx_db.add(
                    LedgerEntry(
                        booking_id=booking.id,
                        payment_id=latest_charge.id,
                        lot_id=booking.lot_id,
                        owner_id=lot.owner_id if lot else None,
                        entry_type="no_show_fee",
                        beneficiary_type="facility_owner",
                        amount_inr=no_show_fee,
                        currency="INR",
                        settlement_mode="test_simulated",
                        description=f"Test-mode no-show fee ({int(round(cfg['no_show_fee_rate']*100))}%, max ₹{cfg['no_show_max_fee_inr']:.0f}) for {booking.booking_reference}",
                        created_at=now_utc,
                    )
                )
    tx_db.flush()


def process_no_shows(
    db: Session,
    *,
    lot_id: Optional[int] = None,
    now_utc: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
) -> int:
    cfg = get_policy_config()
    cur_utc = now_utc or utc_now_naive()
    cur_local = now_local or datetime.now()
    cutoff_local = cur_local - timedelta(minutes=cfg["no_show_grace_minutes"])

    query = db.query(Booking).filter(
        Booking.status == "confirmed",
        Booking.checked_in_at.is_(None),
        Booking.start_time <= cutoff_local,
    )
    if lot_id is not None:
        query = query.filter(Booking.lot_id == lot_id)

    rows = query.all()
    if not rows:
        return 0
    for row in rows:
        lot = db.query(ParkingLot).filter(ParkingLot.id == row.lot_id).first()
        _apply_no_show_transition(db, row, lot, now_utc=cur_utc, now_local=cur_local)
    return len(rows)


def compute_window_capacity(
    db: Session,
    lot: ParkingLot,
    start_dt: datetime,
    end_dt: datetime,
    *,
    now_utc: Optional[datetime] = None,
) -> dict:
    current_utc = now_utc or utc_now_naive()
    expire_stale_holds(db, lot_id=lot.id, now_utc=current_utc)
    process_no_shows(db, lot_id=lot.id, now_utc=current_utc, now_local=datetime.now())

    overlapping = (
        db.query(Booking)
        .filter(
            Booking.lot_id == lot.id,
            Booking.status.in_(ACTIVE_CAPACITY_STATUSES),
            Booking.start_time < end_dt,
            Booking.end_time > start_dt,
        )
        .all()
    )

    events: list[tuple[datetime, int]] = []
    counted_bookings = 0
    for item in overlapping:
        if item.status == "held" and (item.hold_expires_at is None or item.hold_expires_at <= current_utc):
            continue
        clip_start = max(item.start_time, start_dt)
        clip_end = min(item.end_time, end_dt)
        if clip_start < clip_end:
            counted_bookings += 1
            events.append((clip_start, int(item.spaces_reserved)))
            events.append((clip_end, -int(item.spaces_reserved)))

    # Sort departures (-delta) before arrivals (+delta) at identical timestamps
    events.sort(key=lambda pair: (pair[0], pair[1]))

    active_count = 0
    max_overlapping = 0
    for _ts, delta in events:
        active_count += delta
        if active_count > max_overlapping:
            max_overlapping = active_count

    bookable_cap = max(0, int(lot.bookable_capacity or 0))
    available = max(0, bookable_cap - max_overlapping)
    return {
        "bookable_capacity": bookable_cap,
        "max_overlapping_reserved": max_overlapping,
        "available_bookable_spaces": available,
        "overlapping_active_bookings": counted_bookings,
    }


def _run_atomic_tx(fn: Callable[[Session], _T]) -> _T:
    if DB_ENGINE_NAME == "sqlite":
        with _SQLITE_BOOKING_LOCK:
            with engine.connect() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                tx_db = Session(bind=conn, expire_on_commit=False)
                try:
                    result = fn(tx_db)
                    tx_db.flush()
                    conn.commit()
                    return result
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    tx_db.close()
    else:
        tx_db = SessionLocal()
        try:
            result = fn(tx_db)
            tx_db.commit()
            return result
        except Exception:
            tx_db.rollback()
            raise
        finally:
            tx_db.close()


def _generate_booking_reference(db: Session) -> str:
    date_part = utc_now_naive().strftime("%Y%m%d")
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(10):
        suffix = "".join(secrets.choice(alphabet) for _ in range(6))
        ref = f"PP-{date_part}-{suffix}"
        exists = db.query(Booking.id).filter(Booking.booking_reference == ref).first()
        if not exists:
            return ref
    return f"PP-{date_part}-{secrets.token_hex(4).upper()}"


def _generate_qr_token(db: Session) -> str:
    for _ in range(5):
        token = f"PPQR_{secrets.token_urlsafe(32)}"
        exists = db.query(Booking.id).filter(Booking.qr_token == token).first()
        if not exists:
            return token
    return f"PPQR_{secrets.token_urlsafe(40)}"


def _display_category_for_driver(booking: Booking, now_local: datetime) -> str:
    if booking.status in {"cancelled", "expired", "failed", "no_show"}:
        return "cancelled"
    if booking.status == "completed":
        return "completed"
    if booking.status in {"held", "checked_in"}:
        return "active"
    # confirmed
    if booking.start_time <= now_local < booking.end_time:
        return "active"
    if booking.start_time > now_local:
        return "upcoming"
    return "upcoming"


def _display_category_for_owner(booking: Booking) -> str:
    if booking.status in {"cancelled", "expired", "failed", "no_show"}:
        return "cancelled"
    if booking.status == "completed":
        return "completed"
    if booking.status == "checked_in":
        return "occupied"
    return "upcoming"


def serialize_booking(
    booking: Booking,
    *,
    lot: Optional[ParkingLot] = None,
    customer: Optional[User] = None,
    latest_payment: Optional[PaymentTransaction] = None,
    for_owner: bool = False,
    include_qr_token: bool = True,
) -> BookingRecordResponse:
    lot_obj = lot or booking.lot
    user_obj = customer or booking.user
    payments = sorted(booking.payments or [], key=lambda p: (p.created_at, p.id))
    charge_tx = latest_payment if (latest_payment and latest_payment.transaction_type == "charge") else None
    if charge_tx is None:
        charge_txs = [p for p in payments if p.transaction_type == "charge"]
        if charge_txs:
            charge_tx = charge_txs[-1]
        elif payments:
            charge_tx = payments[-1]
    refund_txs = [p for p in payments if p.transaction_type == "refund"]
    refund_tx = refund_txs[-1] if refund_txs else None

    now_local = datetime.now()
    cfg = get_policy_config()
    free_deadline = booking.start_time - timedelta(minutes=cfg["free_cancel_minutes"])
    no_show_eligible = booking.start_time + timedelta(minutes=cfg["no_show_grace_minutes"])
    is_free_now = booking.status in {"held", "confirmed"} and (
        booking.status == "held" or now_local <= free_deadline
    )

    category = _display_category_for_owner(booking) if for_owner else _display_category_for_driver(booking, now_local)

    visible_qr = (
        booking.qr_token
        if include_qr_token and booking.status in {"confirmed", "checked_in"}
        else None
    )

    payment_status = charge_tx.status if charge_tx else None
    if refund_tx:
        if float(booking.refund_amount_inr or 0.0) >= float(booking.total_amount_inr or 0.0) - 0.01:
            payment_status = "simulated_refunded"
        elif float(booking.refund_amount_inr or 0.0) > 0:
            payment_status = "simulated_partially_refunded"
        else:
            payment_status = "simulated_retained"

    return BookingRecordResponse(
        id=booking.id,
        booking_reference=booking.booking_reference,
        user_id=booking.user_id,
        customer_name=user_obj.name if user_obj else None,
        customer_email=user_obj.email if user_obj else None,
        lot_id=booking.lot_id,
        lot_name=lot_obj.name if lot_obj else f"Facility #{booking.lot_id}",
        lot_address=lot_obj.address if lot_obj else "",
        lot_area=lot_obj.area if lot_obj else "",
        vehicle_type=booking.vehicle_type,
        vehicle_number=booking.vehicle_number,
        spaces_reserved=int(booking.spaces_reserved),
        start_time=booking.start_time,
        end_time=booking.end_time,
        duration_minutes=int(booking.duration_minutes),
        price_per_hour_snapshot=float(booking.price_per_hour_snapshot),
        base_parking_amount_inr=round(float(booking.base_parking_amount_inr or booking.parking_amount_inr), 2),
        membership_tier_snapshot=normalize_tier(booking.membership_tier_snapshot),
        membership_discount_pct=round(float(booking.membership_discount_pct or 0.0), 2),
        membership_discount_inr=round(float(booking.membership_discount_inr or 0.0), 2),
        points_redeemed=int(booking.points_redeemed or 0),
        points_discount_inr=round(float(booking.points_discount_inr or 0.0), 2),
        points_earned=int(booking.points_earned or 0),
        parking_amount_inr=float(booking.parking_amount_inr),
        convenience_fee_inr=float(booking.convenience_fee_inr),
        total_amount_inr=float(booking.total_amount_inr),
        owner_payout_inr=float(booking.parking_amount_inr),
        parkpulse_revenue_inr=float(booking.convenience_fee_inr),
        status=booking.status,
        display_category=category,
        hold_expires_at=_as_utc_aware(booking.hold_expires_at),
        free_cancellation_deadline=free_deadline,
        no_show_eligible_at=no_show_eligible,
        is_free_cancellation_available=is_free_now,
        qr_token=visible_qr,
        checked_in_at=_as_utc_aware(booking.checked_in_at),
        checked_out_at=_as_utc_aware(booking.checked_out_at),
        cancelled_at=_as_utc_aware(booking.cancelled_at),
        cancellation_reason=booking.cancellation_reason,
        cancelled_by=booking.cancelled_by,
        cancellation_type=booking.cancellation_type,
        cancellation_fee_inr=round(float(booking.cancellation_fee_inr or 0.0), 2),
        refund_amount_inr=round(float(booking.refund_amount_inr or 0.0), 2),
        refund_reference=booking.refund_reference or (refund_tx.payment_reference if refund_tx else None),
        no_show_marked_at=_as_utc_aware(booking.no_show_marked_at),
        payment_mode=charge_tx.payment_mode if charge_tx else "test_mode",
        payment_status=payment_status,
        payment_reference=charge_tx.payment_reference if charge_tx else None,
        created_at=_as_utc_aware(booking.created_at) or utc_now_naive(),
        updated_at=_as_utc_aware(booking.updated_at) or utc_now_naive(),
    )


def _validate_lot_eligibility(
    lot: ParkingLot,
    vehicle_type: str,
    start_dt: datetime,
    end_dt: datetime,
) -> Optional[str]:
    if not lot.is_active:
        return f"{lot.name} is currently paused by the facility owner and unavailable for booking."
    if int(lot.bookable_capacity or 0) <= 0:
        return f"{lot.name} has 0 bookable spaces configured for advance reservations."
    if vehicle_type not in {"car", "bike"}:
        return "Vehicle type must be car or bike."
    if lot.supported_vehicles not in {vehicle_type, "both"}:
        return f"{lot.name} only supports {lot.supported_vehicles} parking."
    within_hours, reason = is_window_within_operating_hours(lot, start_dt, end_dt)
    if not within_hours:
        return reason
    return None


def get_booking_availability(
    db: Session,
    *,
    lot_id: int,
    start_time_raw: str,
    end_time_raw: str,
    vehicle_type: str,
    spaces_requested: int,
    user: Optional[User] = None,
    redeem_points: int = 0,
) -> BookingAvailabilityResponse:
    lot = db.query(ParkingLot).filter(ParkingLot.id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail=f"Parking facility #{lot_id} was not found.")

    vt = vehicle_type.strip().lower()
    if vt not in {"car", "bike"}:
        raise HTTPException(status_code=422, detail="vehicle_type must be 'car' or 'bike'.")
    if not (1 <= spaces_requested <= MAX_SPACES_PER_BOOKING):
        raise HTTPException(status_code=422, detail=f"spaces must be between 1 and {MAX_SPACES_PER_BOOKING}.")

    start_dt, end_dt, duration_minutes = validate_booking_window(start_time_raw, end_time_raw)
    cap_info = compute_window_capacity(db, lot, start_dt, end_dt)
    db.commit()

    pricing = calculate_pricing_breakdown(
        lot.price_per_hour,
        duration_minutes,
        spaces_requested,
        membership_tier=user.membership_tier if user else "bronze",
        redeem_points=redeem_points if user else 0,
        user_points_balance=int(user.reward_points_balance or 0) if user else 0,
        strict_points=False,
    )
    eligibility_error = _validate_lot_eligibility(lot, vt, start_dt, end_dt)
    available_spaces = cap_info["available_bookable_spaces"]

    unavailable_reason = eligibility_error
    if unavailable_reason is None and available_spaces < spaces_requested:
        unavailable_reason = (
            f"Only {available_spaces} of {cap_info['bookable_capacity']} bookable space(s) remain available "
            f"for this time window ({spaces_requested} requested)."
        )

    policy_summary = get_cancellation_policy_summary()
    cfg = get_policy_config()
    free_deadline = start_dt - timedelta(minutes=cfg["free_cancel_minutes"])

    return BookingAvailabilityResponse(
        lot_id=lot.id,
        lot_name=lot.name,
        lot_address=lot.address,
        lot_area=lot.area,
        supported_vehicles=lot.supported_vehicles,
        opening_time=lot.opening_time,
        closing_time=lot.closing_time,
        is_24_hours=bool(lot.is_24_hours),
        is_active=bool(lot.is_active),
        start_time=start_dt.isoformat(),
        end_time=end_dt.isoformat(),
        duration_minutes=duration_minutes,
        vehicle_type=vt,
        spaces_requested=spaces_requested,
        total_physical_capacity=int(lot.capacity),
        bookable_capacity=cap_info["bookable_capacity"],
        max_overlapping_reserved=cap_info["max_overlapping_reserved"],
        available_bookable_spaces=available_spaces,
        overlapping_active_bookings=cap_info["overlapping_active_bookings"],
        is_bookable=unavailable_reason is None,
        unavailable_reason=unavailable_reason,
        pricing=pricing,
        free_cancellation_deadline=free_deadline.isoformat(),
        cancellation_policy=policy_summary,
    )


def create_booking_hold(user: User, payload: BookingHoldRequest) -> BookingRecordResponse:
    start_dt, end_dt, duration_minutes = validate_booking_window(payload.start_time, payload.end_time)

    def _tx(tx_db: Session) -> BookingRecordResponse:
        lot_query = tx_db.query(ParkingLot).filter(ParkingLot.id == payload.lot_id)
        if DB_ENGINE_NAME != "sqlite":
            lot_query = lot_query.with_for_update()
        lot = lot_query.first()
        if not lot:
            raise HTTPException(status_code=404, detail=f"Parking facility #{payload.lot_id} was not found.")

        user_query = tx_db.query(User).filter(User.id == user.id)
        if DB_ENGINE_NAME != "sqlite":
            user_query = user_query.with_for_update()
        locked_user = user_query.first()
        if not locked_user:
            raise HTTPException(status_code=401, detail="Account no longer exists.")

        eligibility_error = _validate_lot_eligibility(lot, payload.vehicle_type, start_dt, end_dt)
        if eligibility_error:
            raise HTTPException(status_code=422, detail=eligibility_error)

        now_utc = utc_now_naive()
        cap_info = compute_window_capacity(tx_db, lot, start_dt, end_dt, now_utc=now_utc)
        if cap_info["available_bookable_spaces"] < payload.spaces_reserved:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Insufficient bookable capacity for this window: {cap_info['available_bookable_spaces']} space(s) "
                    f"available out of {cap_info['bookable_capacity']}, requested {payload.spaces_reserved}."
                ),
            )

        pricing = calculate_pricing_breakdown(
            lot.price_per_hour,
            duration_minutes,
            payload.spaces_reserved,
            membership_tier=locked_user.membership_tier,
            redeem_points=payload.redeem_points,
            user_points_balance=int(locked_user.reward_points_balance or 0),
            strict_points=True,
        )
        booking = Booking(
            booking_reference=_generate_booking_reference(tx_db),
            user_id=locked_user.id,
            lot_id=lot.id,
            vehicle_type=payload.vehicle_type,
            vehicle_number=payload.vehicle_number,
            spaces_reserved=payload.spaces_reserved,
            start_time=start_dt,
            end_time=end_dt,
            duration_minutes=duration_minutes,
            price_per_hour_snapshot=pricing.price_per_hour,
            base_parking_amount_inr=pricing.base_parking_amount_inr,
            membership_tier_snapshot=pricing.membership_tier,
            membership_discount_pct=pricing.membership_discount_pct,
            membership_discount_inr=pricing.membership_discount_inr,
            points_redeemed=pricing.points_redeemed,
            points_discount_inr=pricing.points_discount_inr,
            points_earned=0,
            parking_amount_inr=pricing.parking_amount_inr,
            convenience_fee_inr=pricing.convenience_fee_inr,
            total_amount_inr=pricing.total_amount_inr,
            status="held",
            hold_expires_at=now_utc + timedelta(minutes=HOLD_TTL_MINUTES),
            qr_token=None,
            created_at=now_utc,
            updated_at=now_utc,
        )
        tx_db.add(booking)
        tx_db.flush()
        if pricing.points_redeemed > 0:
            reserve_points_on_hold(
                tx_db,
                user=locked_user,
                booking=booking,
                redeem_points=pricing.points_redeemed,
                now_utc=now_utc,
            )
        return serialize_booking(booking, lot=lot, customer=locked_user)

    return _run_atomic_tx(_tx)


def process_booking_payment(
    booking_id: int,
    user: User,
    payload: BookingPayRequest,
) -> BookingRecordResponse:
    def _tx(tx_db: Session) -> BookingRecordResponse:
        now_utc = utc_now_naive()
        booking_q = tx_db.query(Booking).filter(Booking.id == booking_id)
        if DB_ENGINE_NAME != "sqlite":
            booking_q = booking_q.with_for_update()
        booking = booking_q.first()
        if not booking:
            raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")
        if booking.user_id != user.id:
            raise HTTPException(status_code=403, detail="You can only pay for your own bookings.")

        lot = tx_db.query(ParkingLot).filter(ParkingLot.id == booking.lot_id).first()
        if not lot:
            raise HTTPException(status_code=404, detail="Associated parking facility no longer exists.")

        if booking.status == "held" and booking.hold_expires_at and booking.hold_expires_at <= now_utc:
            booking.status = "expired"
            booking.updated_at = now_utc
            restore_redeemed_points(tx_db, booking=booking, reason_label="hold expired", now_utc=now_utc)
            tx_db.flush()
            raise HTTPException(
                status_code=410,
                detail="Your temporary booking hold expired. Please check availability and create a new hold.",
            )

        if booking.status != "held":
            raise HTTPException(
                status_code=409,
                detail=f"Booking {booking.booking_reference} cannot be paid in status '{booking.status}'.",
            )

        payment_ref = f"TESTPAY-{secrets.token_hex(6).upper()}"
        if payload.simulate_outcome == "fail":
            payment = PaymentTransaction(
                booking_id=booking.id,
                user_id=user.id,
                payment_reference=payment_ref,
                payment_mode="test_mode",
                payment_method=payload.payment_method,
                parking_amount_inr=booking.parking_amount_inr,
                convenience_fee_inr=booking.convenience_fee_inr,
                total_amount_inr=booking.total_amount_inr,
                currency="INR",
                status="simulated_failed",
                failure_reason="Simulated test-mode payment declined by customer selection.",
                is_test_mode=True,
                created_at=now_utc,
            )
            booking.status = "failed"
            booking.hold_expires_at = None
            booking.updated_at = now_utc
            tx_db.add(payment)
            restore_redeemed_points(tx_db, booking=booking, reason_label="payment failed", now_utc=now_utc)
            tx_db.flush()
            return serialize_booking(booking, lot=lot, customer=user, latest_payment=payment)

        # Success path: re-check facility active & generate unpredictable QR token + dual ledger entries
        if not lot.is_active:
            raise HTTPException(status_code=409, detail="This facility was deactivated before payment completed.")

        qr_token = _generate_qr_token(tx_db)
        payment = PaymentTransaction(
            booking_id=booking.id,
            user_id=user.id,
            payment_reference=payment_ref,
            payment_mode="test_mode",
            payment_method=payload.payment_method,
            parking_amount_inr=booking.parking_amount_inr,
            convenience_fee_inr=booking.convenience_fee_inr,
            total_amount_inr=booking.total_amount_inr,
            currency="INR",
            status="simulated_succeeded",
            failure_reason=None,
            is_test_mode=True,
            created_at=now_utc,
        )
        tx_db.add(payment)
        tx_db.flush()

        booking.status = "confirmed"
        booking.hold_expires_at = None
        booking.qr_token = qr_token
        booking.updated_at = now_utc

        owner_entry = LedgerEntry(
            booking_id=booking.id,
            payment_id=payment.id,
            lot_id=lot.id,
            owner_id=lot.owner_id,
            entry_type="owner_earning",
            beneficiary_type="facility_owner",
            amount_inr=round(float(booking.parking_amount_inr), 2),
            currency="INR",
            settlement_mode="test_simulated",
            description=f"Test-mode parking charges for {booking.booking_reference} ({lot.name})",
            created_at=now_utc,
        )
        fee_entry = LedgerEntry(
            booking_id=booking.id,
            payment_id=payment.id,
            lot_id=lot.id,
            owner_id=lot.owner_id,
            entry_type="parkpulse_convenience_fee",
            beneficiary_type="parkpulse_platform",
            amount_inr=round(float(booking.convenience_fee_inr), 2),
            currency="INR",
            settlement_mode="test_simulated",
            description=f"Test-mode ParkPulse convenience fee for {booking.booking_reference}",
            created_at=now_utc,
        )
        tx_db.add(owner_entry)
        tx_db.add(fee_entry)
        tx_db.flush()
        return serialize_booking(booking, lot=lot, customer=user, latest_payment=payment)

    return _run_atomic_tx(_tx)


def _compute_cancellation_financials(
    booking: Booking,
    *,
    actor: str,
    now_local: datetime,
    is_facility_issue: bool = False,
) -> dict:
    cfg = get_policy_config()
    free_deadline = booking.start_time - timedelta(minutes=cfg["free_cancel_minutes"])
    minutes_until_arrival = int(math.floor((booking.start_time - now_local).total_seconds() / 60.0))
    parking_amt = round(float(booking.parking_amount_inr), 2)
    conv_fee = round(float(booking.convenience_fee_inr), 2)
    total_paid = round(float(booking.total_amount_inr), 2) if booking.status == "confirmed" else 0.0

    if booking.status == "held":
        return {
            "is_free": True,
            "free_deadline": free_deadline,
            "minutes_until_arrival": minutes_until_arrival,
            "cancellation_type": "hold_cancelled",
            "parking_amount_inr": parking_amt,
            "convenience_fee_inr": conv_fee,
            "total_paid_inr": 0.0,
            "cancellation_fee_inr": 0.0,
            "parking_refund_inr": 0.0,
            "convenience_fee_refund_inr": 0.0,
            "refund_amount_inr": 0.0,
            "late_fee_rate_pct": int(round(cfg["late_fee_rate"] * 100)),
            "late_fee_max_inr": round(cfg["late_max_fee_inr"], 2),
            "policy_note": "Temporary hold cancelled before payment. Reserved capacity is released immediately with no charge.",
        }

    if actor == "owner":
        return {
            "is_free": True,
            "free_deadline": free_deadline,
            "minutes_until_arrival": minutes_until_arrival,
            "cancellation_type": "facility_unable_to_honour" if is_facility_issue else "owner_cancelled",
            "parking_amount_inr": parking_amt,
            "convenience_fee_inr": conv_fee,
            "total_paid_inr": total_paid,
            "cancellation_fee_inr": 0.0,
            "parking_refund_inr": parking_amt,
            "convenience_fee_refund_inr": conv_fee,
            "refund_amount_inr": round(parking_amt + conv_fee, 2),
            "late_fee_rate_pct": int(round(cfg["late_fee_rate"] * 100)),
            "late_fee_max_inr": round(cfg["late_max_fee_inr"], 2),
            "policy_note": "Owner / facility cancellation issues a 100% simulated test-mode refund with zero customer penalty and records an incident.",
        }

    if now_local <= free_deadline:
        return {
            "is_free": True,
            "free_deadline": free_deadline,
            "minutes_until_arrival": minutes_until_arrival,
            "cancellation_type": "free",
            "parking_amount_inr": parking_amt,
            "convenience_fee_inr": conv_fee,
            "total_paid_inr": total_paid,
            "cancellation_fee_inr": 0.0,
            "parking_refund_inr": parking_amt,
            "convenience_fee_refund_inr": conv_fee,
            "refund_amount_inr": round(parking_amt + conv_fee, 2),
            "late_fee_rate_pct": int(round(cfg["late_fee_rate"] * 100)),
            "late_fee_max_inr": round(cfg["late_max_fee_inr"], 2),
            "policy_note": f"Within free cancellation window (at least {cfg['free_cancel_minutes']} min before arrival). Full simulated test-mode refund applies.",
        }

    raw_penalty = round(parking_amt * cfg["late_fee_rate"], 2)
    penalty = round(min(parking_amt, cfg["late_max_fee_inr"], raw_penalty), 2)
    parking_refund = round(max(0.0, parking_amt - penalty), 2)
    return {
        "is_free": False,
        "free_deadline": free_deadline,
        "minutes_until_arrival": minutes_until_arrival,
        "cancellation_type": "late",
        "parking_amount_inr": parking_amt,
        "convenience_fee_inr": conv_fee,
        "total_paid_inr": total_paid,
        "cancellation_fee_inr": penalty,
        "parking_refund_inr": parking_refund,
        "convenience_fee_refund_inr": 0.0,
        "refund_amount_inr": parking_refund,
        "late_fee_rate_pct": int(round(cfg["late_fee_rate"] * 100)),
        "late_fee_max_inr": round(cfg["late_max_fee_inr"], 2),
        "policy_note": (
            f"Late cancellation (<{cfg['free_cancel_minutes']} min before arrival): "
            f"{int(round(cfg['late_fee_rate']*100))}% fee on parking charge (capped at ₹{cfg['late_max_fee_inr']:.0f}, convenience fee excluded from penalty). "
            f"Simulated test-mode refund only."
        ),
    }


def _record_cancellation_refund_and_ledger(
    tx_db: Session,
    *,
    booking: Booking,
    lot: Optional[ParkingLot],
    fin: dict,
    now_utc: datetime,
) -> Optional[PaymentTransaction]:
    latest_charge = (
        tx_db.query(PaymentTransaction)
        .filter(
            PaymentTransaction.booking_id == booking.id,
            PaymentTransaction.transaction_type == "charge",
            PaymentTransaction.status == "simulated_succeeded",
        )
        .order_by(PaymentTransaction.id.desc())
        .first()
    )
    if not latest_charge:
        return None

    existing_refund = (
        tx_db.query(PaymentTransaction.id)
        .filter(
            PaymentTransaction.booking_id == booking.id,
            PaymentTransaction.transaction_type == "refund",
        )
        .first()
    )
    existing_reversal = (
        tx_db.query(LedgerEntry.id)
        .filter(
            LedgerEntry.booking_id == booking.id,
            LedgerEntry.entry_type.in_(["owner_earning_reversal", "parkpulse_fee_reversal", "late_cancellation_fee", "no_show_fee"]),
        )
        .first()
    )
    if existing_refund or existing_reversal:
        raise HTTPException(
            status_code=409,
            detail=f"Refund or cancellation reversal has already been processed for booking {booking.booking_reference}.",
        )

    refund_ref = f"TESTREF-{secrets.token_hex(6).upper()}"
    booking.refund_reference = refund_ref
    refund_tx = PaymentTransaction(
        booking_id=booking.id,
        user_id=booking.user_id,
        payment_reference=refund_ref,
        transaction_type="refund",
        parent_payment_id=latest_charge.id,
        payment_mode="test_mode",
        payment_method=latest_charge.payment_method,
        parking_amount_inr=fin["parking_refund_inr"],
        convenience_fee_inr=fin["convenience_fee_refund_inr"],
        total_amount_inr=fin["refund_amount_inr"],
        currency="INR",
        status="simulated_refunded" if fin["refund_amount_inr"] > 0 else "simulated_zero_refund",
        failure_reason=None,
        is_test_mode=True,
        created_at=now_utc,
    )
    tx_db.add(refund_tx)
    tx_db.flush()

    parking_amt = round(float(booking.parking_amount_inr), 2)
    if parking_amt > 0:
        tx_db.add(
            LedgerEntry(
                booking_id=booking.id,
                payment_id=latest_charge.id,
                lot_id=booking.lot_id,
                owner_id=lot.owner_id if lot else None,
                entry_type="owner_earning_reversal",
                beneficiary_type="facility_owner",
                amount_inr=-parking_amt,
                currency="INR",
                settlement_mode="test_simulated",
                description=f"Test-mode parking charge reversal ({fin['cancellation_type']}) for {booking.booking_reference}",
                created_at=now_utc,
            )
        )

    if fin["cancellation_fee_inr"] > 0:
        tx_db.add(
            LedgerEntry(
                booking_id=booking.id,
                payment_id=latest_charge.id,
                lot_id=booking.lot_id,
                owner_id=lot.owner_id if lot else None,
                entry_type="late_cancellation_fee",
                beneficiary_type="facility_owner",
                amount_inr=fin["cancellation_fee_inr"],
                currency="INR",
                settlement_mode="test_simulated",
                description=f"Test-mode late cancellation fee ({fin['late_fee_rate_pct']}%, max ₹{fin['late_fee_max_inr']:.0f}) for {booking.booking_reference}",
                created_at=now_utc,
            )
        )

    if fin["convenience_fee_refund_inr"] > 0:
        tx_db.add(
            LedgerEntry(
                booking_id=booking.id,
                payment_id=latest_charge.id,
                lot_id=booking.lot_id,
                owner_id=lot.owner_id if lot else None,
                entry_type="parkpulse_fee_reversal",
                beneficiary_type="parkpulse_platform",
                amount_inr=-fin["convenience_fee_refund_inr"],
                currency="INR",
                settlement_mode="test_simulated",
                description=f"Test-mode fee reversal ({fin['cancellation_type']}) for {booking.booking_reference}",
                created_at=now_utc,
            )
        )

    return latest_charge


def get_cancellation_preview(db: Session, booking_id: int, user: User) -> CancellationPreviewResponse:
    now_utc = utc_now_naive()
    now_local = datetime.now()
    expire_stale_holds(db, now_utc=now_utc)
    process_no_shows(db, now_utc=now_utc, now_local=now_local)
    db.commit()

    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")

    lot = booking.lot
    is_driver = booking.user_id == user.id
    is_owner = user.role == "owner" and lot is not None and lot.owner_id == user.id
    if not is_driver and not is_owner:
        raise HTTPException(status_code=403, detail="You do not have permission to preview cancellation for this booking.")

    actor = "owner" if (is_owner and not is_driver) else "driver"
    fin = _compute_cancellation_financials(booking, actor=actor, now_local=now_local, is_facility_issue=(actor == "owner"))
    can_cancel = booking.status in {"held", "confirmed"}
    cannot_reason = None if can_cancel else f"Booking {booking.booking_reference} cannot be cancelled in status '{booking.status}'."

    return CancellationPreviewResponse(
        booking_id=booking.id,
        booking_reference=booking.booking_reference,
        status=booking.status,
        can_cancel=can_cancel,
        cannot_cancel_reason=cannot_reason,
        is_free_cancellation=fin["is_free"],
        free_cancellation_deadline=fin["free_deadline"],
        minutes_until_arrival=fin["minutes_until_arrival"],
        cancellation_type=fin["cancellation_type"],
        parking_amount_inr=fin["parking_amount_inr"],
        convenience_fee_inr=fin["convenience_fee_inr"],
        total_paid_inr=fin["total_paid_inr"],
        cancellation_fee_inr=fin["cancellation_fee_inr"],
        parking_refund_inr=fin["parking_refund_inr"],
        convenience_fee_refund_inr=fin["convenience_fee_refund_inr"],
        refund_amount_inr=fin["refund_amount_inr"],
        late_fee_rate_pct=fin["late_fee_rate_pct"],
        late_fee_max_inr=fin["late_fee_max_inr"],
        payment_mode="test_mode",
        policy_note=fin["policy_note"],
    )


def cancel_booking(booking_id: int, user: User, reason: Optional[str] = None) -> BookingRecordResponse:
    def _tx(tx_db: Session) -> BookingRecordResponse:
        now_utc = utc_now_naive()
        now_local = datetime.now()
        booking_q = tx_db.query(Booking).filter(Booking.id == booking_id)
        if DB_ENGINE_NAME != "sqlite":
            booking_q = booking_q.with_for_update()
        booking = booking_q.first()
        if not booking:
            raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")
        if booking.user_id != user.id:
            raise HTTPException(status_code=403, detail="You can only cancel your own bookings.")

        expire_stale_holds(tx_db, lot_id=booking.lot_id, now_utc=now_utc)
        process_no_shows(tx_db, lot_id=booking.lot_id, now_utc=now_utc, now_local=now_local)
        tx_db.refresh(booking)

        if booking.status not in {"held", "confirmed"}:
            raise HTTPException(
                status_code=409,
                detail=f"Booking {booking.booking_reference} cannot be cancelled in status '{booking.status}'.",
            )

        lot = tx_db.query(ParkingLot).filter(ParkingLot.id == booking.lot_id).first()
        was_confirmed = booking.status == "confirmed"
        fin = _compute_cancellation_financials(booking, actor="driver", now_local=now_local)

        booking.status = "cancelled"
        booking.hold_expires_at = None
        booking.cancelled_at = now_utc
        booking.cancellation_reason = (reason or "").strip() or "Cancelled by driver"
        booking.cancelled_by = "driver"
        booking.cancellation_type = fin["cancellation_type"]
        booking.cancellation_fee_inr = fin["cancellation_fee_inr"]
        booking.refund_amount_inr = fin["refund_amount_inr"]
        booking.updated_at = now_utc

        latest_charge = None
        if was_confirmed:
            latest_charge = _record_cancellation_refund_and_ledger(
                tx_db,
                booking=booking,
                lot=lot,
                fin=fin,
                now_utc=now_utc,
            )

        restore_redeemed_points(
            tx_db,
            booking=booking,
            reason_label="cancelled by driver",
            now_utc=now_utc,
        )

        tx_db.flush()
        return serialize_booking(booking, lot=lot, customer=user, latest_payment=latest_charge)

    return _run_atomic_tx(_tx)


def cancel_owner_booking(
    owner: User,
    booking_id: int,
    *,
    reason: str,
    is_facility_issue: bool = True,
) -> BookingRecordResponse:
    cleaned_reason = (reason or "").strip()
    if len(cleaned_reason) < 5:
        raise HTTPException(status_code=422, detail="Cancellation reason must be at least 5 characters.")

    def _tx(tx_db: Session) -> BookingRecordResponse:
        now_utc = utc_now_naive()
        now_local = datetime.now()
        booking_q = tx_db.query(Booking).filter(Booking.id == booking_id)
        if DB_ENGINE_NAME != "sqlite":
            booking_q = booking_q.with_for_update()
        booking = booking_q.first()
        if not booking:
            raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")

        lot = tx_db.query(ParkingLot).filter(ParkingLot.id == booking.lot_id).first()
        if not lot or lot.owner_id != owner.id:
            raise HTTPException(
                status_code=403,
                detail="You do not have permission to cancel bookings for this facility.",
            )

        expire_stale_holds(tx_db, lot_id=booking.lot_id, now_utc=now_utc)
        tx_db.refresh(booking)

        if booking.status not in {"held", "confirmed"}:
            raise HTTPException(
                status_code=409,
                detail=f"Booking {booking.booking_reference} cannot be cancelled in status '{booking.status}'.",
            )

        was_confirmed = booking.status == "confirmed"
        fin = _compute_cancellation_financials(
            booking,
            actor="owner",
            now_local=now_local,
            is_facility_issue=is_facility_issue,
        )

        booking.status = "cancelled"
        booking.hold_expires_at = None
        booking.cancelled_at = now_utc
        booking.cancellation_reason = cleaned_reason
        booking.cancelled_by = "owner"
        booking.cancellation_type = fin["cancellation_type"]
        booking.cancellation_fee_inr = 0.0
        booking.refund_amount_inr = fin["refund_amount_inr"]
        booking.updated_at = now_utc

        latest_charge = None
        if was_confirmed:
            latest_charge = _record_cancellation_refund_and_ledger(
                tx_db,
                booking=booking,
                lot=lot,
                fin=fin,
                now_utc=now_utc,
            )

        existing_incident = (
            tx_db.query(CancellationIncident.id)
            .filter(CancellationIncident.booking_id == booking.id)
            .first()
        )
        if not existing_incident:
            tx_db.add(
                CancellationIncident(
                    booking_id=booking.id,
                    lot_id=lot.id,
                    owner_id=owner.id,
                    reported_by_user_id=owner.id,
                    incident_type="facility_unable_to_honour" if is_facility_issue else "owner_cancellation",
                    reason=cleaned_reason,
                    refund_amount_inr=fin["refund_amount_inr"],
                    status="recorded",
                    created_at=now_utc,
                )
            )

        restore_redeemed_points(
            tx_db,
            booking=booking,
            reason_label="cancelled by facility owner",
            now_utc=now_utc,
        )

        tx_db.flush()
        return serialize_booking(
            booking,
            lot=lot,
            latest_payment=latest_charge,
            for_owner=True,
            include_qr_token=False,
        )

    return _run_atomic_tx(_tx)


def mark_owner_no_show(owner: User, booking_id: int) -> BookingRecordResponse:
    def _tx(tx_db: Session) -> BookingRecordResponse:
        now_utc = utc_now_naive()
        now_local = datetime.now()
        cfg = get_policy_config()

        booking_q = tx_db.query(Booking).filter(Booking.id == booking_id)
        if DB_ENGINE_NAME != "sqlite":
            booking_q = booking_q.with_for_update()
        booking = booking_q.first()
        if not booking:
            raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")

        lot = tx_db.query(ParkingLot).filter(ParkingLot.id == booking.lot_id).first()
        if not lot or lot.owner_id != owner.id:
            raise HTTPException(
                status_code=403,
                detail="You do not have permission to update bookings for this facility.",
            )

        expire_stale_holds(tx_db, lot_id=booking.lot_id, now_utc=now_utc)
        tx_db.refresh(booking)

        if booking.status == "checked_in" or booking.checked_in_at is not None:
            raise HTTPException(
                status_code=409,
                detail="Checked-in customers cannot be marked as a no-show.",
            )
        if booking.status != "confirmed":
            raise HTTPException(
                status_code=409,
                detail=f"Only confirmed bookings can be marked as no-show (current status: '{booking.status}').",
            )

        eligible_at = booking.start_time + timedelta(minutes=cfg["no_show_grace_minutes"])
        if now_local < eligible_at:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot mark no-show before scheduled arrival + {cfg['no_show_grace_minutes']} min grace period "
                    f"(eligible at {eligible_at.strftime('%Y-%m-%d %H:%M')})."
                ),
            )

        _apply_no_show_transition(tx_db, booking, lot, now_utc=now_utc, now_local=now_local)
        return serialize_booking(booking, lot=lot, for_owner=True, include_qr_token=False)

    return _run_atomic_tx(_tx)


def list_driver_bookings(db: Session, user: User) -> DriverBookingsListResponse:
    now_utc = utc_now_naive()
    expire_stale_holds(db, now_utc=now_utc)
    process_no_shows(db, now_utc=now_utc, now_local=datetime.now())
    db.commit()

    rows = (
        db.query(Booking)
        .filter(Booking.user_id == user.id)
        .order_by(Booking.created_at.desc(), Booking.id.desc())
        .all()
    )
    items = [serialize_booking(row, customer=user, for_owner=False) for row in rows]

    active_count = sum(1 for item in items if item.display_category == "active")
    upcoming_count = sum(1 for item in items if item.display_category == "upcoming")
    completed_count = sum(1 for item in items if item.display_category == "completed")
    cancelled_count = sum(1 for item in items if item.display_category == "cancelled")
    no_show_count = sum(1 for item in items if item.status == "no_show")
    total_spent = round(
        sum(
            item.total_amount_inr
            if item.status in {"confirmed", "checked_in", "completed"}
            else (
                max(0.0, item.total_amount_inr - item.refund_amount_inr)
                if item.status in {"cancelled", "no_show"} and item.payment_reference is not None
                else 0.0
            )
            for item in items
        ),
        2,
    )
    total_refunded = round(sum(item.refund_amount_inr for item in items), 2)

    return DriverBookingsListResponse(
        summary=DriverBookingsSummary(
            active_count=active_count,
            upcoming_count=upcoming_count,
            completed_count=completed_count,
            cancelled_count=cancelled_count,
            no_show_count=no_show_count,
            total_spent_inr=total_spent,
            total_refunded_inr=total_refunded,
        ),
        policy=get_cancellation_policy_summary(),
        bookings=items,
    )


def get_booking_detail(db: Session, booking_id: int, user: User) -> BookingRecordResponse:
    now_utc = utc_now_naive()
    expire_stale_holds(db, now_utc=now_utc)
    process_no_shows(db, now_utc=now_utc, now_local=datetime.now())
    db.commit()

    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")
    lot = booking.lot
    is_driver = booking.user_id == user.id
    is_facility_owner = user.role == "owner" and lot is not None and lot.owner_id == user.id
    if not is_driver and not is_facility_owner:
        raise HTTPException(status_code=403, detail="You do not have permission to view this booking.")

    return serialize_booking(booking, lot=lot, for_owner=is_facility_owner and not is_driver)


def _compute_owner_ledger_totals(db: Session, owner_id: int) -> tuple[float, float]:
    owned_lot_ids = [r[0] for r in db.query(ParkingLot.id).filter(ParkingLot.owner_id == owner_id).all()]
    if not owned_lot_ids:
        return 0.0, 0.0

    owner_sum = (
        db.query(func.coalesce(func.sum(LedgerEntry.amount_inr), 0.0))
        .filter(
            LedgerEntry.lot_id.in_(owned_lot_ids),
            LedgerEntry.beneficiary_type == "facility_owner",
        )
        .scalar()
        or 0.0
    )
    fee_sum = (
        db.query(func.coalesce(func.sum(LedgerEntry.amount_inr), 0.0))
        .filter(
            LedgerEntry.lot_id.in_(owned_lot_ids),
            LedgerEntry.beneficiary_type == "parkpulse_platform",
        )
        .scalar()
        or 0.0
    )
    return round(float(owner_sum), 2), round(float(fee_sum), 2)


def get_owner_dashboard_booking_stats(db: Session, owner_id: int) -> dict:
    now_utc = utc_now_naive()
    expire_stale_holds(db, now_utc=now_utc)
    process_no_shows(db, now_utc=now_utc, now_local=datetime.now())
    db.commit()

    owned_lot_ids = [r[0] for r in db.query(ParkingLot.id).filter(ParkingLot.owner_id == owner_id).all()]
    if not owned_lot_ids:
        return {
            "status": "active",
            "total_bookings": 0,
            "active_reservations": 0,
            "upcoming_bookings": 0,
            "occupied_spaces": 0,
            "completed_bookings": 0,
            "total_revenue_inr": 0.0,
            "platform_fees_inr": 0.0,
            "empty_state_message": "Add a parking facility and configure bookable capacity to start receiving driver reservations.",
        }

    bookings = db.query(Booking).filter(Booking.lot_id.in_(owned_lot_ids)).all()
    confirmed_or_later = [b for b in bookings if b.status in {"confirmed", "checked_in", "completed"}]
    active_holds_or_checked = [
        b
        for b in bookings
        if b.status == "checked_in"
        or (b.status == "held" and b.hold_expires_at and b.hold_expires_at > now_utc)
    ]
    upcoming = [b for b in bookings if b.status == "confirmed"]
    occupied_spaces = sum(int(b.spaces_reserved) for b in bookings if b.status == "checked_in")
    completed = sum(1 for b in bookings if b.status == "completed")
    owner_earnings, platform_fees = _compute_owner_ledger_totals(db, owner_id)

    msg = (
        "Live reservation metrics and test-mode ledger totals across your listed facilities."
        if bookings
        else "No reservations yet. Driver bookings, temporary holds, and test-mode ledger earnings will appear here once drivers book your facilities."
    )

    return {
        "status": "active",
        "total_bookings": len(confirmed_or_later),
        "active_reservations": len(active_holds_or_checked),
        "upcoming_bookings": len(upcoming),
        "occupied_spaces": occupied_spaces,
        "completed_bookings": completed,
        "total_revenue_inr": owner_earnings,
        "platform_fees_inr": platform_fees,
        "empty_state_message": msg,
    }


def list_owner_bookings(db: Session, owner: User, lot_id: Optional[int] = None) -> OwnerBookingsListResponse:
    now_utc = utc_now_naive()
    expire_stale_holds(db, now_utc=now_utc)
    process_no_shows(db, now_utc=now_utc, now_local=datetime.now())
    db.commit()

    lots_q = db.query(ParkingLot).filter(ParkingLot.owner_id == owner.id)
    if lot_id is not None:
        lots_q = lots_q.filter(ParkingLot.id == lot_id)
    owned_lots = lots_q.all()
    owned_lot_ids = [lot.id for lot in owned_lots]

    if lot_id is not None and not owned_lots:
        target_lot = db.query(ParkingLot).filter(ParkingLot.id == lot_id).first()
        if not target_lot:
            raise HTTPException(status_code=404, detail=f"Parking facility #{lot_id} was not found.")
        raise HTTPException(status_code=403, detail="You do not have permission to view bookings for this facility.")

    policy_summary = get_cancellation_policy_summary()
    if not owned_lot_ids:
        return OwnerBookingsListResponse(
            summary=OwnerBookingsSummary(
                upcoming_count=0,
                occupied_count=0,
                occupied_spaces=0,
                completed_count=0,
                cancelled_count=0,
                no_show_count=0,
                incident_count=0,
                owner_earnings_inr=0.0,
                parkpulse_fees_inr=0.0,
                total_gross_inr=0.0,
            ),
            policy=policy_summary,
            bookings=[],
        )

    rows = (
        db.query(Booking)
        .filter(Booking.lot_id.in_(owned_lot_ids))
        .order_by(Booking.start_time.asc(), Booking.id.desc())
        .all()
    )
    items = [serialize_booking(row, for_owner=True, include_qr_token=False) for row in rows]

    owner_earnings, platform_fees = _compute_owner_ledger_totals(db, owner.id)
    upcoming_count = sum(1 for item in items if item.display_category == "upcoming")
    occupied_items = [item for item in items if item.display_category == "occupied"]
    occupied_spaces = sum(item.spaces_reserved for item in occupied_items)
    completed_count = sum(1 for item in items if item.display_category == "completed")
    cancelled_count = sum(1 for item in items if item.display_category == "cancelled")
    no_show_count = sum(1 for item in items if item.status == "no_show")
    incident_count = (
        db.query(func.count(CancellationIncident.id))
        .filter(CancellationIncident.lot_id.in_(owned_lot_ids))
        .scalar()
        or 0
    )

    return OwnerBookingsListResponse(
        summary=OwnerBookingsSummary(
            upcoming_count=upcoming_count,
            occupied_count=len(occupied_items),
            occupied_spaces=occupied_spaces,
            completed_count=completed_count,
            cancelled_count=cancelled_count,
            no_show_count=no_show_count,
            incident_count=int(incident_count),
            owner_earnings_inr=owner_earnings,
            parkpulse_fees_inr=platform_fees,
            total_gross_inr=round(owner_earnings + platform_fees, 2),
        ),
        policy=policy_summary,
        bookings=items,
    )


def list_owner_incidents(db: Session, owner: User) -> OwnerIncidentsResponse:
    owned_lots = db.query(ParkingLot).filter(ParkingLot.owner_id == owner.id).all()
    lot_map = {lot.id: lot.name for lot in owned_lots}
    owned_ids = list(lot_map.keys())
    if not owned_ids:
        return OwnerIncidentsResponse(total_incidents=0, incidents=[])

    rows = (
        db.query(CancellationIncident)
        .filter(CancellationIncident.lot_id.in_(owned_ids))
        .order_by(CancellationIncident.created_at.desc(), CancellationIncident.id.desc())
        .limit(100)
        .all()
    )
    items = [
        CancellationIncidentResponse(
            id=row.id,
            booking_id=row.booking_id,
            booking_reference=row.booking.booking_reference if row.booking else None,
            lot_id=row.lot_id,
            lot_name=lot_map.get(row.lot_id),
            owner_id=row.owner_id,
            incident_type=row.incident_type,
            reason=row.reason,
            refund_amount_inr=round(float(row.refund_amount_inr), 2),
            status=row.status,
            created_at=_as_utc_aware(row.created_at) or utc_now_naive(),
        )
        for row in rows
    ]
    return OwnerIncidentsResponse(total_incidents=len(items), incidents=items)


def list_owner_ledger(db: Session, owner: User) -> OwnerLedgerResponse:
    owned_lots = db.query(ParkingLot).filter(ParkingLot.owner_id == owner.id).all()
    lot_map = {lot.id: lot.name for lot in owned_lots}
    owned_ids = list(lot_map.keys())
    if not owned_ids:
        return OwnerLedgerResponse(
            owner_earnings_inr=0.0,
            parkpulse_fees_inr=0.0,
            total_gross_inr=0.0,
            settlement_notice="All amounts shown reflect simulated test-mode transactions only; no real settlement has occurred.",
            entries=[],
        )

    rows = (
        db.query(LedgerEntry)
        .filter(LedgerEntry.lot_id.in_(owned_ids))
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .limit(200)
        .all()
    )
    owner_earnings, platform_fees = _compute_owner_ledger_totals(db, owner.id)

    entries = [
        LedgerEntryResponse(
            id=row.id,
            booking_id=row.booking_id,
            booking_reference=row.booking.booking_reference if row.booking else None,
            payment_id=row.payment_id,
            lot_id=row.lot_id,
            lot_name=lot_map.get(row.lot_id),
            owner_id=row.owner_id,
            entry_type=row.entry_type,
            beneficiary_type=row.beneficiary_type,
            amount_inr=round(float(row.amount_inr), 2),
            currency=row.currency,
            settlement_mode=row.settlement_mode,
            description=row.description,
            created_at=_as_utc_aware(row.created_at) or utc_now_naive(),
        )
        for row in rows
    ]

    return OwnerLedgerResponse(
        owner_earnings_inr=owner_earnings,
        parkpulse_fees_inr=platform_fees,
        total_gross_inr=round(owner_earnings + platform_fees, 2),
        settlement_notice="All amounts shown reflect simulated test-mode transactions only; no real settlement has occurred.",
        entries=entries,
    )


def verify_owner_qr_booking(owner: User, qr_token: str, action: str = "check_in") -> dict:
    cleaned_token = qr_token.strip()

    def _tx(tx_db: Session) -> dict:
        now_utc = utc_now_naive()
        expire_stale_holds(tx_db, now_utc=now_utc)

        booking_q = tx_db.query(Booking).filter(Booking.qr_token == cleaned_token)
        if DB_ENGINE_NAME != "sqlite":
            booking_q = booking_q.with_for_update()
        booking = booking_q.first()

        if not booking or not booking.qr_token or not hmac.compare_digest(booking.qr_token, cleaned_token):
            raise HTTPException(status_code=404, detail="Invalid or unrecognized QR booking token.")

        lot = tx_db.query(ParkingLot).filter(ParkingLot.id == booking.lot_id).first()
        if not lot or lot.owner_id != owner.id:
            raise HTTPException(
                status_code=403,
                detail="This QR pass belongs to a parking facility you do not manage.",
            )

        if action == "preview":
            return {
                "verified": booking.status in {"confirmed", "checked_in"},
                "action": "preview",
                "message": f"Verified QR token for {booking.booking_reference} (status: {booking.status}).",
                "booking": serialize_booking(booking, lot=lot, for_owner=True, include_qr_token=False),
            }

        if action == "check_in":
            if booking.status == "checked_in":
                raise HTTPException(
                    status_code=409,
                    detail=f"Booking {booking.booking_reference} is already checked in.",
                )
            if booking.status != "confirmed":
                raise HTTPException(
                    status_code=409,
                    detail=f"Cannot check in booking {booking.booking_reference} with status '{booking.status}'.",
                )

            booking.status = "checked_in"
            booking.checked_in_at = now_utc
            booking.updated_at = now_utc
            tx_db.add(
                Checkin(
                    user_id=booking.user_id,
                    lot_id=booking.lot_id,
                    vehicle_type=booking.vehicle_type,
                    checkin_time=now_utc,
                    duration_minutes=booking.duration_minutes,
                    verification_status="verified",
                    created_at=now_utc,
                )
            )
            tx_db.flush()
            return {
                "verified": True,
                "action": "check_in",
                "message": f"Check-in verified for {booking.booking_reference} ({booking.spaces_reserved} {booking.vehicle_type} space(s)).",
                "booking": serialize_booking(booking, lot=lot, for_owner=True, include_qr_token=False),
            }

        if action == "check_out":
            if booking.status == "completed":
                raise HTTPException(
                    status_code=409,
                    detail=f"Booking {booking.booking_reference} is already completed.",
                )
            if booking.status != "checked_in":
                raise HTTPException(
                    status_code=409,
                    detail=f"Only checked-in reservations can be checked out (current status: '{booking.status}').",
                )
            booking.status = "completed"
            booking.checked_out_at = now_utc
            booking.updated_at = now_utc
            latest_checkin = (
                tx_db.query(Checkin)
                .filter(
                    Checkin.lot_id == booking.lot_id,
                    Checkin.user_id == booking.user_id,
                    Checkin.checkout_time.is_(None),
                )
                .order_by(Checkin.id.desc())
                .first()
            )
            if latest_checkin:
                latest_checkin.checkout_time = now_utc
            award_points_and_upgrade_on_completion(tx_db, booking=booking, now_utc=now_utc)
            tx_db.flush()
            return {
                "verified": True,
                "action": "check_out",
                "message": f"Check-out completed for {booking.booking_reference}. Reserved capacity has been released.",
                "booking": serialize_booking(booking, lot=lot, for_owner=True, include_qr_token=False),
            }

        raise HTTPException(status_code=422, detail="Unsupported QR verification action.")

    return _run_atomic_tx(_tx)


def checkout_owner_booking(owner: User, booking_id: int) -> BookingRecordResponse:
    def _tx(tx_db: Session) -> BookingRecordResponse:
        now_utc = utc_now_naive()
        booking_q = tx_db.query(Booking).filter(Booking.id == booking_id)
        if DB_ENGINE_NAME != "sqlite":
            booking_q = booking_q.with_for_update()
        booking = booking_q.first()
        if not booking:
            raise HTTPException(status_code=404, detail=f"Booking #{booking_id} was not found.")

        lot = tx_db.query(ParkingLot).filter(ParkingLot.id == booking.lot_id).first()
        if not lot or lot.owner_id != owner.id:
            raise HTTPException(
                status_code=403,
                detail="You do not have permission to check out bookings for this facility.",
            )
        if booking.status != "checked_in":
            raise HTTPException(
                status_code=409,
                detail=f"Booking {booking.booking_reference} must be checked in before checkout (status: '{booking.status}').",
            )
        booking.status = "completed"
        booking.checked_out_at = now_utc
        booking.updated_at = now_utc
        latest_checkin = (
            tx_db.query(Checkin)
            .filter(
                Checkin.lot_id == booking.lot_id,
                Checkin.user_id == booking.user_id,
                Checkin.checkout_time.is_(None),
            )
            .order_by(Checkin.id.desc())
            .first()
        )
        if latest_checkin:
            latest_checkin.checkout_time = now_utc
        award_points_and_upgrade_on_completion(tx_db, booking=booking, now_utc=now_utc)
        tx_db.flush()
        return serialize_booking(booking, lot=lot, for_owner=True, include_qr_token=False)

    return _run_atomic_tx(_tx)
