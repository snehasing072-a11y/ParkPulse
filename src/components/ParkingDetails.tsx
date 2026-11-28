import { useEffect, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  BarChart3,
  Bike,
  BookmarkCheck,
  CalendarClock,
  Car,
  Clock,
  ExternalLink,
  Footprints,
  Info,
  MapPin,
  Navigation,
} from 'lucide-react';
import { fetchLotDetail, fetchPrediction } from '../api/client';
import type {
  AuthUser,
  DiscoverLotItem,
  LotDetailResponse,
  ParkingLot,
  PredictResponse,
  VehicleType,
} from '../types/parking';
import { BookingCheckoutModal } from './BookingCheckoutModal';
import { ParkingMap, formatDistanceLabel, type UserCoordinates } from './ParkingMap';

export type SelectedLotContext = (ParkingLot | DiscoverLotItem) & {
  distance_m?: number;
  estimated_walking_minutes?: number;
  estimated_total_cost?: number;
  closes_before_departure?: boolean;
  confidence?: number | null;
  lower_bound_free_slots?: number | null;
  upper_bound_free_slots?: number | null;
  high_uncertainty?: boolean;
  uncertainty_warning?: string | null;
  bookable_capacity?: number;
};

interface ParkingDetailsProps {
  lot: SelectedLotContext;
  destinationCoords: UserCoordinates | null;
  authUser: AuthUser | null;
  initialDurationMinutes?: number;
  initialArrivalTime?: string | null;
  initialVehicleType?: VehicleType;
  backLabel: string;
  onBack: () => void;
  onBrowseDirectory: () => void;
  onOpenPredictionDashboard?: (lotId: number, arrivalTime?: string) => void;
  onRequireAuth: () => void;
  onViewMyBookings: () => void;
  onUserLoyaltyRefresh?: () => void;
}

const DURATION_CHOICES = [60, 120, 180, 240, 480];

function toArrivalInput(iso?: string | null): string {
  if (iso) return iso.slice(0, 16);
  const dt = new Date(Date.now() + 30 * 60 * 1000);
  dt.setMinutes(Math.ceil(dt.getMinutes() / 15) * 15, 0, 0);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

export function ParkingDetails({
  lot,
  destinationCoords,
  authUser,
  initialDurationMinutes = 120,
  initialArrivalTime,
  initialVehicleType = 'car',
  backLabel,
  onBack,
  onBrowseDirectory,
  onOpenPredictionDashboard,
  onRequireAuth,
  onViewMyBookings,
  onUserLoyaltyRefresh,
}: ParkingDetailsProps) {
  const [durationMinutes, setDurationMinutes] = useState<number>(initialDurationMinutes);
  const [arrivalInput, setArrivalInput] = useState<string>(() => toArrivalInput(initialArrivalTime));
  const [detailData, setDetailData] = useState<LotDetailResponse | null>(null);
  const [loadingHistory, setLoadingHistory] = useState<boolean>(true);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [prediction, setPrediction] = useState<PredictResponse | null>(null);
  const [loadingPrediction, setLoadingPrediction] = useState<boolean>(true);
  const [predictionError, setPredictionError] = useState<string | null>(null);
  const [bookingModalOpen, setBookingModalOpen] = useState<boolean>(false);

  useEffect(() => {
    setDurationMinutes(initialDurationMinutes);
  }, [initialDurationMinutes, lot.id]);

  useEffect(() => {
    if (initialArrivalTime) {
      setArrivalInput(toArrivalInput(initialArrivalTime));
    }
  }, [initialArrivalTime, lot.id]);

  useEffect(() => {
    let active = true;
    setLoadingHistory(true);
    setHistoryError(null);
    fetchLotDetail(lot.id)
      .then((res) => {
        if (active) setDetailData(res);
      })
      .catch((err) => {
        if (active) {
          setHistoryError(err instanceof Error ? err.message : 'Unable to load 24h baseline history.');
        }
      })
      .finally(() => {
        if (active) setLoadingHistory(false);
      });
    return () => {
      active = false;
    };
  }, [lot.id]);

  useEffect(() => {
    let active = true;
    setLoadingPrediction(true);
    setPredictionError(null);
    const isoArg = arrivalInput.length === 16 ? `${arrivalInput}:00` : arrivalInput;
    fetchPrediction(lot.id, isoArg)
      .then((res) => {
        if (active) setPrediction(res);
      })
      .catch((err) => {
        if (active) {
          setPredictionError(err instanceof Error ? err.message : 'Unable to compute availability prediction.');
        }
      })
      .finally(() => {
        if (active) setLoadingPrediction(false);
      });
    return () => {
      active = false;
    };
  }, [lot.id, arrivalInput]);

  const estimatedCost = Number((lot.price_per_hour * (durationMinutes / 60)).toFixed(2));
  const activeFreeSlots = prediction ? prediction.predicted_free_slots : lot.latest_free_slots;
  const activeSource = prediction ? prediction.availability_source : lot.availability_source;
  const activeDataLabel = prediction ? prediction.data_label : lot.data_label;
  const activeUpdated = prediction ? prediction.last_updated : lot.latest_timestamp;
  const occRate = prediction ? prediction.predicted_occupancy_rate : lot.latest_occupancy_rate;
  const statusInfo =
    occRate === null
      ? { label: 'Unknown availability', textClass: 'text-slate-600', dotClass: 'bg-slate-400' }
      : occRate < 0.6
        ? { label: 'High availability', textClass: 'text-[#16A34A]', dotClass: 'bg-[#22C55E]' }
        : occRate < 0.85
          ? { label: 'Moderate availability', textClass: 'text-[#D97706]', dotClass: 'bg-[#F59E0B]' }
          : { label: 'Low availability', textClass: 'text-[#DC2626]', dotClass: 'bg-[#EF4444]' };

  const osmDirectionsUrl = destinationCoords
    ? `https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route=${destinationCoords.lat}%2C${destinationCoords.lng}%3B${lot.latitude}%2C${lot.longitude}`
    : `https://www.openstreetmap.org/?mlat=${lot.latitude}&mlon=${lot.longitude}#map=16/${lot.latitude}/${lot.longitude}`;

  const mapLot: ParkingLot = {
    id: lot.id,
    name: lot.name,
    address: lot.address,
    area: lot.area,
    lot_type: lot.lot_type,
    latitude: lot.latitude,
    longitude: lot.longitude,
    capacity: lot.capacity,
    price_per_hour: lot.price_per_hour,
    supported_vehicles: lot.supported_vehicles,
    opening_time: lot.opening_time,
    closing_time: lot.closing_time,
    is_24_hours: lot.is_24_hours,
    latest_occupied_slots: prediction?.predicted_occupied_slots ?? lot.latest_occupied_slots,
    latest_free_slots: activeFreeSlots,
    latest_occupancy_rate: occRate,
    availability_source: activeSource,
    data_label: activeDataLabel,
    latest_timestamp: activeUpdated,
  };

  return (
    <section className="mx-auto max-w-[1200px] px-6 py-10 sm:py-12">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <button
          type="button"
          onClick={onBack}
          className="inline-flex items-center gap-1.5 text-xs font-semibold text-[#008C99] hover:text-[#101828]"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          {backLabel}
        </button>

        <button
          type="button"
          onClick={onBrowseDirectory}
          className="text-xs font-medium text-slate-500 hover:text-[#101828]"
        >
          View All Greater Noida Lots
        </button>
      </div>

      {/* Header Card */}
      <div className="mt-4 rounded-xl border border-slate-200 bg-white p-6 shadow-xs sm:p-8">
        <div className="flex flex-wrap items-start justify-between gap-6">
          <div className="max-w-2xl">
            <div className="flex flex-wrap items-center gap-2 text-xs text-slate-500">
              <span className="rounded bg-[#F5F7FA] px-2 py-0.5 font-semibold capitalize text-[#101828]">
                {lot.lot_type}
              </span>
              <span>{lot.area}</span>
              {lot.distance_m !== undefined && (
                <span className="inline-flex items-center gap-1 font-mono font-semibold text-[#008C99] tabular-nums">
                  · <Footprints className="h-3.5 w-3.5" />
                  {formatDistanceLabel(lot.distance_m)} (~{lot.estimated_walking_minutes ?? 1} min walk)
                </span>
              )}
            </div>

            <div className="mt-2.5 flex items-center gap-2.5">
              <span
                className={`h-3 w-3 shrink-0 rounded-full ${statusInfo.dotClass}`}
                role="img"
                aria-label={statusInfo.label}
              />
              <h1 className="text-2xl font-bold tracking-tight text-[#101828] sm:text-3xl">
                {lot.name}
              </h1>
            </div>
            <p className="mt-2 flex items-start gap-1.5 text-sm text-slate-600">
              <MapPin className="mt-0.5 h-4 w-4 shrink-0 text-slate-400" />
              <span>{lot.address}</span>
            </p>

            {lot.closes_before_departure && (
              <div className="mt-3 inline-flex items-center gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-3 py-1.5 text-xs font-medium text-amber-900">
                <AlertCircle className="h-4 w-4 text-[#F59E0B]" />
                <span>Facility closes at {lot.closing_time}, before your planned stay ends.</span>
              </div>
            )}
          </div>

          {/* Primary Actions */}
          <div className="flex flex-col gap-2.5 sm:min-w-[230px]">
            <button
              type="button"
              onClick={() => setBookingModalOpen(true)}
              className="inline-flex items-center justify-center gap-2 rounded-lg bg-[#00D4E5] px-4 py-2.5 text-xs font-bold text-[#101828] transition-colors hover:bg-[#00B8C8]"
            >
              <BookmarkCheck className="h-4 w-4" />
              Reserve Parking
            </button>

            <a
              href={osmDirectionsUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center justify-center gap-2 rounded-lg bg-[#101828] px-4 py-2.5 text-xs font-semibold text-white transition-colors hover:bg-[#1D2939]"
            >
              <Navigation className="h-3.5 w-3.5 text-[#00D4E5]" />
              Open Route in OpenStreetMap
              <ExternalLink className="h-3 w-3 opacity-75" />
            </a>
            {onOpenPredictionDashboard && (
              <button
                type="button"
                onClick={() => onOpenPredictionDashboard(lot.id, arrivalInput)}
                className="inline-flex items-center justify-center gap-2 rounded-lg border border-slate-200 bg-white px-4 py-2 text-xs font-semibold text-[#101828] transition-colors hover:border-[#00D4E5]"
              >
                <BarChart3 className="h-3.5 w-3.5 text-[#008C99]" />
                Open AI Prediction Dashboard
              </button>
            )}
            <p className="text-[11px] leading-snug text-slate-500">
              {prediction?.data_source_explanation ||
                'Evaluated on simulated historical parking data. Predictions may differ from actual availability.'}
            </p>
          </div>
        </div>

        {/* Target Arrival Time Selector & High Uncertainty Warning */}
        <div className="mt-6 flex flex-wrap items-center justify-between gap-4 border-t border-slate-100 pt-5">
          <div className="flex flex-wrap items-center gap-3">
            <label htmlFor="details-arrival-time" className="text-xs font-semibold text-slate-600">
              Forecast Arrival Time
            </label>
            <div className="relative flex items-center">
              <CalendarClock className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-slate-400" />
              <input
                id="details-arrival-time"
                type="datetime-local"
                value={arrivalInput}
                onChange={(e) => {
                  if (e.target.value) setArrivalInput(e.target.value);
                }}
                className="rounded-lg border border-slate-200 bg-[#F5F7FA] py-1.5 pl-8 pr-3 font-mono text-xs font-medium text-[#101828] focus:border-[#00B8C8] focus:outline-none"
              />
            </div>
          </div>

          <div className="text-xs text-slate-500">
            Data distinction:{' '}
            <strong className="font-semibold text-[#101828]">{activeSource}</strong> · {activeDataLabel}
          </div>
        </div>

        {prediction?.high_uncertainty && (
          <div className="mt-4 flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-950">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-[#D97706]" />
            <span>
              {prediction.uncertainty_warning ||
                'High forecast uncertainty for this arrival horizon; treat free slot estimates cautiously.'}
            </span>
          </div>
        )}

        {predictionError && (
          <div className="mt-4 rounded-lg border border-red-200 bg-red-50 px-3.5 py-2 text-xs text-red-800">
            {predictionError}
          </div>
        )}

        {/* Key Metrics Grid */}
        <div className="mt-6 grid grid-cols-1 gap-4 border-t border-slate-100 pt-6 sm:grid-cols-2 lg:grid-cols-4">
          <div className="rounded-lg border border-slate-200 bg-[#F5F7FA] p-4">
            <span className="text-xs text-slate-500">
              {activeSource === 'Live' ? 'Live Free Spaces' : 'Predicted Free Spaces'}
            </span>
            <div className={`mt-1 font-mono text-2xl font-bold tabular-nums ${statusInfo.textClass}`}>
              {loadingPrediction
                ? 'Loading...'
                : activeFreeSlots !== null
                  ? `${activeFreeSlots} / ${lot.capacity}`
                  : 'Unknown'}
            </div>
            <p className="mt-1 text-xs font-medium text-slate-700">
              {statusInfo.label} · <span className="font-semibold">{activeSource}</span> ({activeDataLabel})
            </p>
            {prediction && prediction.lower_bound_free_slots !== null && prediction.upper_bound_free_slots !== null && (
              <p className="mt-0.5 font-mono text-[11px] text-slate-600 tabular-nums">
                Range: {prediction.lower_bound_free_slots}–{prediction.upper_bound_free_slots} slots ·{' '}
                {Math.round(prediction.confidence * 100)}% conf
              </p>
            )}
            {activeUpdated && (
              <p className="mt-0.5 font-mono text-[11px] text-slate-500">
                Updated: {new Date(activeUpdated).toLocaleString()}
              </p>
            )}
          </div>

          <div className="rounded-lg border border-slate-200 bg-[#F5F7FA] p-4">
            <span className="text-xs text-slate-500">Capacity &amp; Bookable Pool</span>
            <div className="mt-1 font-mono text-2xl font-bold text-[#101828] tabular-nums">
              {lot.capacity} slots
            </div>
            {detailData?.lot.bookable_capacity !== undefined && (
              <p className="mt-0.5 font-mono text-xs font-semibold text-[#008C99] tabular-nums">
                {detailData.lot.bookable_capacity} owner bookable spaces
              </p>
            )}
            <div className="mt-1.5 flex items-center gap-1.5 text-xs font-semibold text-slate-700">
              {lot.supported_vehicles === 'bike' ? (
                <Bike className="h-3.5 w-3.5 text-[#008C99]" />
              ) : (
                <Car className="h-3.5 w-3.5 text-[#008C99]" />
              )}
              <span>
                {lot.supported_vehicles === 'both'
                  ? 'Car & Bike compatible'
                  : lot.supported_vehicles === 'car'
                    ? 'Car only'
                    : 'Bike (Two-wheeler) only'}
              </span>
            </div>
          </div>

          <div className="rounded-lg border border-slate-200 bg-[#F5F7FA] p-4">
            <span className="text-xs text-slate-500">Operating Hours</span>
            <div className="mt-1 font-mono text-2xl font-bold text-[#101828] tabular-nums">
              {lot.is_24_hours ? '24 Hours' : `${lot.opening_time} – ${lot.closing_time}`}
            </div>
            <p className="mt-1 flex items-center gap-1 text-xs text-slate-600">
              <Clock className="h-3.5 w-3.5 text-slate-400" />
              {lot.is_24_hours ? 'Open round-the-clock' : 'Closes nightly outside listed hours'}
            </p>
          </div>

          <div className="rounded-lg border border-slate-200 bg-[#F5F7FA] p-4">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs text-slate-500">Estimated Total Cost</span>
              <select
                aria-label="Parking duration for cost estimate"
                value={durationMinutes}
                onChange={(e) => setDurationMinutes(Number(e.target.value))}
                className="rounded border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-[#101828]"
              >
                {!DURATION_CHOICES.includes(durationMinutes) && (
                  <option value={durationMinutes}>{durationMinutes} min</option>
                )}
                {DURATION_CHOICES.map((d) => (
                  <option key={d} value={d}>
                    {d / 60} hr{d > 60 ? 's' : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className="mt-1 font-mono text-2xl font-bold text-[#101828] tabular-nums">
              Rs {estimatedCost.toFixed(0)}
            </div>
            <p className="mt-1 font-mono text-xs text-slate-600 tabular-nums">
              Rs {lot.price_per_hour}/hr × {(durationMinutes / 60).toFixed(1)} hr
            </p>
          </div>
        </div>
      </div>

      {/* Location Map & 24h Baseline Table */}
      <div className="mt-6 grid grid-cols-1 gap-6 lg:grid-cols-12">
        <div className="lg:col-span-7">
          <ParkingMap
            lots={[mapLot]}
            userCoords={destinationCoords}
            focusedLotId={lot.id}
            onSelectLot={() => {}}
            onInspectLot={() => {}}
            onRequestLiveGps={() => {}}
            inspectLabel="Selected Facility"
            heightClass="h-[360px] w-full bg-slate-100"
          />
          <p className="mt-2 font-mono text-xs text-slate-500 tabular-nums">
            Coordinates: {lot.latitude.toFixed(5)}, {lot.longitude.toFixed(5)}
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 lg:col-span-5">
          <div className="flex items-start justify-between gap-2">
            <div>
              <h2 className="text-base font-bold text-[#101828]">Recent 24h Occupancy Log</h2>
              <p className="text-xs text-slate-500">
                {detailData
                  ? `${detailData.availability_source} · ${detailData.data_label}`
                  : 'Baseline · Simulated data'}
              </p>
            </div>
            <Info className="h-4 w-4 shrink-0 text-[#008C99]" />
          </div>

          {historyError && (
            <div className="mt-4 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-800">
              {historyError}
            </div>
          )}

          {loadingHistory ? (
            <div className="mt-4 space-y-2">
              {Array.from({ length: 6 }).map((_, idx) => (
                <div key={idx} className="h-7 animate-pulse rounded bg-slate-100" />
              ))}
            </div>
          ) : detailData && detailData.recent_24h.length > 0 ? (
            <div className="mt-4 max-h-[310px] overflow-y-auto">
              <table className="w-full text-left text-xs">
                <thead className="sticky top-0 bg-white">
                  <tr className="border-b border-slate-200 text-slate-500">
                    <th className="py-2 font-semibold">Time</th>
                    <th className="py-2 text-right font-semibold">Free</th>
                    <th className="py-2 text-right font-semibold">Occupied</th>
                    <th className="py-2 text-right font-semibold">Source</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 font-mono tabular-nums">
                  {detailData.recent_24h
                    .slice(-16)
                    .reverse()
                    .map((pt) => (
                      <tr key={pt.timestamp}>
                        <td className="py-1.5 text-slate-700">
                          {new Date(pt.timestamp).toLocaleTimeString([], {
                            hour: '2-digit',
                            minute: '2-digit',
                          })}
                        </td>
                        <td className="py-1.5 text-right font-semibold text-[#16A34A]">
                          {pt.free_slots}
                        </td>
                        <td className="py-1.5 text-right text-[#101828]">
                          {pt.occupied_slots} ({(pt.occupancy_rate * 100).toFixed(0)}%)
                        </td>
                        <td className="py-1.5 text-right capitalize text-slate-500">
                          {pt.source_type}
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="mt-4 text-xs text-slate-500">No historical baseline records available.</p>
          )}
        </div>
      </div>

      {bookingModalOpen && (
        <BookingCheckoutModal
          lot={{
            ...lot,
            bookable_capacity: detailData?.lot.bookable_capacity ?? lot.bookable_capacity,
          }}
          authUser={authUser}
          initialArrivalTime={arrivalInput}
          initialDurationMinutes={durationMinutes}
          initialVehicleType={initialVehicleType}
          onClose={() => setBookingModalOpen(false)}
          onRequireAuth={() => {
            setBookingModalOpen(false);
            onRequireAuth();
          }}
          onBookingConfirmed={() => {
            // Keep confirmed QR modal visible until user closes or navigates
          }}
          onViewMyBookings={() => {
            setBookingModalOpen(false);
            onViewMyBookings();
          }}
          onUserLoyaltyRefresh={onUserLoyaltyRefresh}
        />
      )}
    </section>
  );
}
