import { useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  LogOut,
  QrCode,
  ReceiptIndianRupee,
  RefreshCw,
  ShieldCheck,
  UserX,
  X,
  XCircle,
} from 'lucide-react';
import {
  cancelOwnerBooking,
  checkoutOwnerBooking,
  fetchOwnerBookings,
  fetchOwnerIncidents,
  fetchOwnerLedger,
  markOwnerBookingNoShow,
  verifyOwnerQrBooking,
} from '../api/client';
import type {
  BookingRecord,
  OwnerBookingsListResponse,
  OwnerFacility,
  OwnerIncidentsResponse,
  OwnerLedgerResponse,
  OwnerQrVerifyResponse,
  QrActionType,
} from '../types/parking';

interface OwnerBookingsPanelProps {
  mode: 'reservations' | 'ledger';
  facilities: OwnerFacility[];
  onBookingsUpdated?: () => void;
}

const OWNER_STATUS_STYLE: Record<string, { label: string; badgeClass: string }> = {
  held: { label: 'Hold Active', badgeClass: 'border-amber-300 bg-amber-50 text-amber-900' },
  confirmed: { label: 'Upcoming', badgeClass: 'border-cyan-300 bg-cyan-50 text-[#008C99]' },
  checked_in: { label: 'Currently Occupied', badgeClass: 'border-emerald-300 bg-emerald-50 text-[#16A34A]' },
  completed: { label: 'Completed', badgeClass: 'border-slate-200 bg-slate-100 text-slate-700' },
  cancelled: { label: 'Cancelled', badgeClass: 'border-slate-200 bg-slate-100 text-slate-600' },
  no_show: { label: 'No-Show', badgeClass: 'border-rose-300 bg-rose-50 text-rose-800' },
  expired: { label: 'Expired Hold', badgeClass: 'border-slate-200 bg-slate-100 text-slate-600' },
  failed: { label: 'Payment Failed', badgeClass: 'border-red-200 bg-red-50 text-red-700' },
};

const LEDGER_ENTRY_LABEL: Record<string, string> = {
  owner_earning: 'Owner Earning',
  parkpulse_convenience_fee: 'ParkPulse Fee',
  owner_earning_reversal: 'Charge Reversal',
  parkpulse_fee_reversal: 'Fee Reversal',
  late_cancellation_fee: 'Late Cancel Fee',
  no_show_fee: 'No-Show Fee',
};

export function OwnerBookingsPanel({
  mode,
  facilities,
  onBookingsUpdated,
}: OwnerBookingsPanelProps) {
  const [bookingsData, setBookingsData] = useState<OwnerBookingsListResponse | null>(null);
  const [ledgerData, setLedgerData] = useState<OwnerLedgerResponse | null>(null);
  const [incidentsData, setIncidentsData] = useState<OwnerIncidentsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [selectedLotId, setSelectedLotId] = useState<number | 'all'>('all');
  const [categoryTab, setCategoryTab] = useState<
    'all' | 'upcoming' | 'occupied' | 'completed' | 'cancelled'
  >('all');

  const [qrInput, setQrInput] = useState('');
  const [qrLoading, setQrLoading] = useState(false);
  const [qrResult, setQrResult] = useState<OwnerQrVerifyResponse | null>(null);
  const [qrError, setQrError] = useState<string | null>(null);
  const [actionBusyId, setActionBusyId] = useState<number | null>(null);

  // Facility-side cancellation modal state
  const [ownerCancelTarget, setOwnerCancelTarget] = useState<BookingRecord | null>(null);
  const [ownerCancelReason, setOwnerCancelReason] = useState('');
  const [ownerCancelError, setOwnerCancelError] = useState<string | null>(null);
  const [ownerCancelBusy, setOwnerCancelBusy] = useState(false);

  async function loadData() {
    setLoading(true);
    setError(null);
    try {
      const [bRes, lRes, iRes] = await Promise.all([
        fetchOwnerBookings(selectedLotId === 'all' ? undefined : selectedLotId),
        fetchOwnerLedger(),
        fetchOwnerIncidents(),
      ]);
      setBookingsData(bRes);
      setLedgerData(lRes);
      setIncidentsData(iRes);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to load owner reservation data.');
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadData();
  }, [selectedLotId]);

  const filteredBookings = useMemo(() => {
    const rows = bookingsData?.bookings ?? [];
    if (categoryTab === 'all') return rows;
    return rows.filter((b) => b.display_category === categoryTab);
  }, [bookingsData, categoryTab]);

  async function handleQrAction(action: QrActionType) {
    const token = qrInput.trim();
    if (token.length < 8) {
      setQrError('Paste or scan a valid driver QR booking token (starts with PPQR_).');
      return;
    }
    setQrLoading(true);
    setQrError(null);
    setQrResult(null);
    try {
      const res = await verifyOwnerQrBooking({ qr_token: token, action });
      setQrResult(res);
      await loadData();
      onBookingsUpdated?.();
    } catch (err) {
      setQrError(err instanceof Error ? err.message : 'QR verification failed.');
    } finally {
      setQrLoading(false);
    }
  }

  async function handleCheckOut(bookingId: number) {
    setActionBusyId(bookingId);
    setError(null);
    try {
      await checkoutOwnerBooking(bookingId);
      await loadData();
      onBookingsUpdated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to check out reservation.');
    } finally {
      setActionBusyId(null);
    }
  }

  async function handleMarkNoShow(bookingId: number) {
    setActionBusyId(bookingId);
    setError(null);
    try {
      await markOwnerBookingNoShow(bookingId);
      await loadData();
      onBookingsUpdated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to mark booking as no-show.');
    } finally {
      setActionBusyId(null);
    }
  }

  async function handleOwnerCancelSubmit() {
    if (!ownerCancelTarget) return;
    const cleaned = ownerCancelReason.trim();
    if (cleaned.length < 5) {
      setOwnerCancelError('Please enter a facility cancellation reason (at least 5 characters).');
      return;
    }
    setOwnerCancelBusy(true);
    setOwnerCancelError(null);
    try {
      await cancelOwnerBooking(ownerCancelTarget.id, cleaned, true);
      setOwnerCancelTarget(null);
      setOwnerCancelReason('');
      await loadData();
      onBookingsUpdated?.();
    } catch (err) {
      setOwnerCancelError(err instanceof Error ? err.message : 'Unable to cancel reservation.');
    } finally {
      setOwnerCancelBusy(false);
    }
  }

  if (mode === 'ledger') {
    return (
      <div className="mt-6 space-y-6">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium text-slate-500">Facility Owner Net Earnings</p>
            <p className="mt-2 font-mono text-2xl font-bold tabular-nums text-[#16A34A]">
              ₹{(ledgerData?.owner_earnings_inr ?? 0).toFixed(2)}
            </p>
            <p className="mt-1 text-xs text-slate-500">
              Parking charges plus late-cancel &amp; no-show fees minus reversals
            </p>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium text-slate-500">ParkPulse Convenience Fees</p>
            <p className="mt-2 font-mono text-2xl font-bold tabular-nums text-[#008C99]">
              ₹{(ledgerData?.parkpulse_fees_inr ?? 0).toFixed(2)}
            </p>
            <p className="mt-1 text-xs text-slate-500">Separate platform mediator fee</p>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium text-slate-500">Gross Test-Mode Volume</p>
            <p className="mt-2 font-mono text-2xl font-bold tabular-nums text-[#101828]">
              ₹{(ledgerData?.total_gross_inr ?? 0).toFixed(2)}
            </p>
            <p className="mt-1 text-xs text-slate-500">Net simulated collections</p>
          </div>
        </div>

        <div className="rounded-2xl border border-slate-200 bg-white">
          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-200 px-6 py-4">
            <div>
              <h2 className="text-base font-bold text-[#101828]">
                Separate Revenue, Refund &amp; Fee Ledger
              </h2>
              <p className="mt-0.5 text-xs text-slate-500">
                {ledgerData?.settlement_notice ??
                  'Test-mode ledger records only. No real bank payouts or card settlements have occurred.'}
              </p>
            </div>
            <button
              type="button"
              onClick={loadData}
              disabled={loading}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-semibold text-[#101828] hover:bg-[#F5F7FA]"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
              Refresh
            </button>
          </div>

          {!ledgerData || ledgerData.entries.length === 0 ? (
            <div className="px-6 py-12 text-center">
              <ReceiptIndianRupee className="mx-auto h-8 w-8 text-slate-400" />
              <p className="mt-3 text-sm font-semibold text-[#101828]">No ledger entries yet</p>
              <p className="mt-1 text-xs text-slate-500">
                Owner parking payouts, reversals, cancellation fees, and ParkPulse fee entries will appear here after confirmed driver payments.
              </p>
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-slate-200 bg-[#F5F7FA] font-semibold text-slate-600">
                    <th className="px-6 py-3">Timestamp</th>
                    <th className="px-4 py-3">Booking</th>
                    <th className="px-4 py-3">Facility</th>
                    <th className="px-4 py-3">Beneficiary</th>
                    <th className="px-4 py-3">Entry Type</th>
                    <th className="px-6 py-3 text-right">Amount</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {ledgerData.entries.map((entry) => (
                    <tr key={entry.id} className="hover:bg-[#F5F7FA]/70">
                      <td className="px-6 py-3 font-mono text-slate-600 tabular-nums">
                        {new Date(entry.created_at).toLocaleString()}
                      </td>
                      <td className="px-4 py-3 font-mono font-semibold text-[#101828]">
                        {entry.booking_reference ?? `#${entry.booking_id}`}
                      </td>
                      <td className="px-4 py-3 text-slate-700">{entry.lot_name ?? `Lot #${entry.lot_id}`}</td>
                      <td className="px-4 py-3">
                        <span
                          className={`font-semibold ${
                            entry.beneficiary_type === 'facility_owner'
                              ? 'text-[#16A34A]'
                              : 'text-[#008C99]'
                          }`}
                        >
                          {entry.beneficiary_type === 'facility_owner'
                            ? 'Facility Owner'
                            : 'ParkPulse Platform'}
                        </span>
                      </td>
                      <td className="px-4 py-3 text-slate-600">
                        <span className="mr-2 inline-block rounded border border-slate-200 bg-[#F5F7FA] px-1.5 py-0.5 text-[10px] font-semibold text-slate-700">
                          {LEDGER_ENTRY_LABEL[entry.entry_type] ?? entry.entry_type}
                        </span>
                        {entry.description}
                      </td>
                      <td
                        className={`px-6 py-3 text-right font-mono font-bold tabular-nums ${
                          entry.amount_inr < 0 ? 'text-[#DC2626]' : 'text-[#101828]'
                        }`}
                      >
                        {entry.amount_inr < 0 ? '-' : '+'}₹{Math.abs(entry.amount_inr).toFixed(2)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    );
  }

  const summary = bookingsData?.summary;

  return (
    <div className="mt-6 space-y-6">
      {/* QR Gate Verification Card */}
      <div className="rounded-2xl border border-slate-200 bg-white p-6">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <div className="inline-flex items-center gap-1.5 text-xs font-semibold text-[#008C99]">
              <QrCode className="h-4 w-4" />
              <span>Gate Entry &amp; Exit QR Verification</span>
            </div>
            <h2 className="mt-1 text-base font-bold text-[#101828]">
              Verify Driver Booking Pass
            </h2>
            <p className="mt-0.5 text-xs text-slate-500">
              Scan or paste a driver&apos;s QR token (`PPQR_...`). Only reservations belonging to your facilities can be verified.
            </p>
          </div>
        </div>

        <div className="mt-4 flex flex-col gap-3 sm:flex-row">
          <input
            type="text"
            value={qrInput}
            onChange={(e) => setQrInput(e.target.value)}
            placeholder="Paste driver QR token (PPQR_...)"
            className="flex-1 rounded-lg border border-slate-200 bg-[#F5F7FA] px-3.5 py-2.5 font-mono text-xs text-[#101828] placeholder:text-slate-400 focus:border-[#00B8C8] focus:bg-white focus:outline-none"
          />
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={qrLoading}
              onClick={() => handleQrAction('preview')}
              className="rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 text-xs font-semibold text-[#101828] hover:bg-[#F5F7FA] disabled:opacity-50"
            >
              Preview
            </button>
            <button
              type="button"
              disabled={qrLoading}
              onClick={() => handleQrAction('check_in')}
              className="inline-flex items-center gap-1.5 rounded-lg bg-[#101828] px-4 py-2.5 text-xs font-semibold text-white hover:bg-[#1D2939] disabled:opacity-50"
            >
              <ShieldCheck className="h-3.5 w-3.5 text-[#00D4E5]" />
              Verify &amp; Check In
            </button>
            <button
              type="button"
              disabled={qrLoading}
              onClick={() => handleQrAction('check_out')}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 text-xs font-semibold text-[#101828] hover:bg-[#F5F7FA] disabled:opacity-50"
            >
              <LogOut className="h-3.5 w-3.5" />
              Check Out
            </button>
          </div>
        </div>

        {qrError && (
          <div className="mt-3 flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3.5 py-2.5 text-xs text-red-700">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{qrError}</span>
          </div>
        )}

        {qrResult && (
          <div className="mt-4 rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-xs text-emerald-950">
            <div className="flex items-start gap-2">
              <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-[#16A34A]" />
              <div className="flex-1">
                <p className="font-bold">{qrResult.message}</p>
                <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <div>
                    <span className="text-emerald-800/80">Booking Ref</span>
                    <p className="font-mono font-semibold">{qrResult.booking.booking_reference}</p>
                  </div>
                  <div>
                    <span className="text-emerald-800/80">Driver</span>
                    <p className="font-semibold">{qrResult.booking.customer_name ?? 'Driver'}</p>
                  </div>
                  <div>
                    <span className="text-emerald-800/80">Vehicle &amp; Spaces</span>
                    <p className="font-semibold capitalize">
                      {qrResult.booking.vehicle_type}
                      {qrResult.booking.vehicle_number ? ` · ${qrResult.booking.vehicle_number}` : ''} ({qrResult.booking.spaces_reserved})
                    </p>
                  </div>
                  <div>
                    <span className="text-emerald-800/80">Status</span>
                    <p className="font-semibold capitalize">{qrResult.booking.status}</p>
                  </div>
                </div>
                {qrResult.booking.floor_name && qrResult.booking.zone_name && (
                  <p className="mt-2 font-semibold text-emerald-900">
                    Assigned Location: {qrResult.booking.floor_name} · {qrResult.booking.zone_name}
                  </p>
                )}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Reservations Summary + Table */}
      <div className="rounded-2xl border border-slate-200 bg-white">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-200 px-6 py-4">
          <div>
            <h2 className="text-base font-bold text-[#101828]">Facility Reservations</h2>
            <p className="mt-0.5 text-xs text-slate-500 tabular-nums">
              {summary
                ? `${summary.upcoming_count} upcoming · ${summary.occupied_count} occupied (${summary.occupied_spaces} spaces) · ${summary.completed_count} completed · ${summary.cancelled_count} cancelled/no-show (${summary.no_show_count} no-show, ${summary.incident_count} incidents)`
                : 'Loading reservations...'}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <select
              aria-label="Filter reservations by facility"
              value={selectedLotId}
              onChange={(e) =>
                setSelectedLotId(e.target.value === 'all' ? 'all' : Number(e.target.value))
              }
              className="rounded-lg border border-slate-200 bg-[#F5F7FA] px-3 py-1.5 text-xs font-medium text-[#101828]"
            >
              <option value="all">All Owned Facilities</option>
              {facilities.map((f) => (
                <option key={f.id} value={f.id}>
                  {f.name}
                </option>
              ))}
            </select>

            <div className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-[#F5F7FA] p-1">
              {(
                [
                  ['all', 'All'],
                  ['upcoming', 'Upcoming'],
                  ['occupied', 'Occupied'],
                  ['completed', 'Completed'],
                  ['cancelled', 'Cancelled'],
                ] as const
              ).map(([tab, label]) => (
                <button
                  key={tab}
                  type="button"
                  onClick={() => setCategoryTab(tab)}
                  className={`rounded-md px-2.5 py-1 text-xs font-semibold transition-colors ${
                    categoryTab === tab
                      ? 'bg-white text-[#101828] shadow-xs'
                      : 'text-slate-600 hover:text-[#101828]'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        </div>

        {error && (
          <div className="mx-6 mt-4 flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3.5 py-2.5 text-xs text-red-700">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        {loading && !bookingsData ? (
          <div className="space-y-3 p-6">
            {[1, 2, 3].map((i) => (
              <div key={i} className="h-12 animate-pulse rounded-lg bg-slate-100" />
            ))}
          </div>
        ) : filteredBookings.length === 0 ? (
          <div className="px-6 py-12 text-center text-xs text-slate-500">
            No reservations found for this filter.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-slate-200 bg-[#F5F7FA] font-semibold text-slate-600">
                  <th className="px-6 py-3">Booking</th>
                  <th className="px-4 py-3">Customer &amp; Vehicle</th>
                  <th className="px-4 py-3">Time Window</th>
                  <th className="px-4 py-3 text-right">Spaces</th>
                  <th className="px-4 py-3 text-right">Financials</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-6 py-3 text-right">Gate &amp; Policy Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {filteredBookings.map((b) => {
                  const st = OWNER_STATUS_STYLE[b.status] ?? {
                    label: b.status,
                    badgeClass: 'border-slate-200 bg-slate-100 text-slate-700',
                  };
                  const canMarkNoShow =
                    b.status === 'confirmed' &&
                    !b.checked_in_at &&
                    Date.now() >= new Date(b.no_show_eligible_at).getTime();

                  return (
                    <tr key={b.id} className="hover:bg-[#F5F7FA]/70">
                      <td className="px-6 py-3.5">
                        <p className="font-mono font-bold text-[#101828]">{b.booking_reference}</p>
                        <p className="mt-0.5 text-slate-500">{b.lot_name}</p>
                        {b.floor_name && b.zone_name && (
                          <p className="mt-0.5 text-[11px] font-semibold text-[#008C99]">
                            {b.floor_name} · {b.zone_name}
                          </p>
                        )}
                      </td>
                      <td className="px-4 py-3.5">
                        <p className="font-semibold text-[#101828]">{b.customer_name ?? 'Driver'}</p>
                        <p className="mt-0.5 capitalize text-slate-500">
                          {b.vehicle_type}
                          {b.vehicle_number ? ` · ${b.vehicle_number}` : ' · Plate not provided'}
                        </p>
                      </td>
                      <td className="px-4 py-3.5 font-mono text-slate-700 tabular-nums">
                        <p>
                          {new Date(b.start_time).toLocaleString([], {
                            month: 'short',
                            day: 'numeric',
                            hour: '2-digit',
                            minute: '2-digit',
                          })}
                        </p>
                        <p className="text-slate-500">
                          →{' '}
                          {new Date(b.end_time).toLocaleString([], {
                            month: 'short',
                            day: 'numeric',
                            hour: '2-digit',
                            minute: '2-digit',
                          })}
                        </p>
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono font-bold tabular-nums text-[#101828]">
                        {b.spaces_reserved}
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono tabular-nums">
                        {b.status === 'cancelled' || b.status === 'no_show' ? (
                          <>
                            <p className="font-bold text-[#101828]">
                              Fee ₹{b.cancellation_fee_inr.toFixed(2)}
                            </p>
                            <p className="text-[11px] text-slate-500">
                              Refund ₹{b.refund_amount_inr.toFixed(2)}
                            </p>
                          </>
                        ) : (
                          <>
                            <p className="font-bold text-[#101828]">₹{b.owner_payout_inr.toFixed(2)}</p>
                            <p className="text-[11px] text-slate-500">
                              Fee ₹{b.convenience_fee_inr.toFixed(2)}
                            </p>
                          </>
                        )}
                      </td>
                      <td className="px-4 py-3.5">
                        <span
                          className={`inline-flex rounded-md border px-2 py-0.5 text-[11px] font-semibold ${st.badgeClass}`}
                        >
                          {st.label}
                        </span>
                        {b.cancelled_by && (
                          <p className="mt-1 text-[11px] capitalize text-slate-500">
                            By {b.cancelled_by}
                          </p>
                        )}
                      </td>
                      <td className="px-6 py-3.5 text-right">
                        <div className="flex flex-wrap items-center justify-end gap-1.5">
                          {b.status === 'checked_in' && (
                            <button
                              type="button"
                              disabled={actionBusyId === b.id}
                              onClick={() => handleCheckOut(b.id)}
                              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-semibold text-[#101828] hover:bg-[#F5F7FA] disabled:opacity-50"
                            >
                              <LogOut className="h-3 w-3" />
                              {actionBusyId === b.id ? 'Checking Out...' : 'Check Out'}
                            </button>
                          )}

                          {canMarkNoShow && (
                            <button
                              type="button"
                              disabled={actionBusyId === b.id}
                              onClick={() => handleMarkNoShow(b.id)}
                              className="inline-flex items-center gap-1 rounded-md border border-rose-200 bg-rose-50 px-2.5 py-1.5 font-semibold text-rose-800 hover:bg-rose-100 disabled:opacity-50"
                            >
                              <UserX className="h-3 w-3" />
                              {actionBusyId === b.id ? 'Updating...' : 'Mark No-Show'}
                            </button>
                          )}

                          {(b.status === 'confirmed' || b.status === 'held') && (
                            <button
                              type="button"
                              disabled={actionBusyId === b.id}
                              onClick={() => {
                                setOwnerCancelTarget(b);
                                setOwnerCancelReason('');
                                setOwnerCancelError(null);
                              }}
                              className="inline-flex items-center gap-1 rounded-md border border-amber-200 bg-amber-50 px-2.5 py-1.5 font-semibold text-amber-900 hover:bg-amber-100 disabled:opacity-50"
                            >
                              <XCircle className="h-3 w-3" />
                              Cancel (Facility)
                            </button>
                          )}

                          {!['checked_in', 'confirmed', 'held'].includes(b.status) && (
                            <span className="text-[11px] text-slate-400">—</span>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Platform Monitoring: Facility Cancellation Incidents */}
      <div className="rounded-2xl border border-slate-200 bg-white">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-200 px-6 py-4">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 text-[#D97706]" />
            <div>
              <h2 className="text-base font-bold text-[#101828]">
                Facility Cancellation Incidents (Platform Monitoring)
              </h2>
              <p className="text-xs text-slate-500">
                Owner-initiated cancellations issue a 100% customer refund with zero penalty and log an incident for reliability tracking.
              </p>
            </div>
          </div>
          <span className="font-mono text-xs font-semibold text-slate-600 tabular-nums">
            Total Recorded: {incidentsData?.total_incidents ?? 0}
          </span>
        </div>

        {!incidentsData || incidentsData.incidents.length === 0 ? (
          <div className="px-6 py-8 text-center text-xs text-slate-500">
            No facility cancellation incidents recorded across your facilities.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-slate-200 bg-[#F5F7FA] font-semibold text-slate-600">
                  <th className="px-6 py-3">Timestamp</th>
                  <th className="px-4 py-3">Booking</th>
                  <th className="px-4 py-3">Facility</th>
                  <th className="px-4 py-3">Incident Type</th>
                  <th className="px-4 py-3">Reason</th>
                  <th className="px-6 py-3 text-right">Customer Refund</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {incidentsData.incidents.map((inc) => (
                  <tr key={inc.id} className="hover:bg-[#F5F7FA]/70">
                    <td className="px-6 py-3 font-mono text-slate-600 tabular-nums">
                      {new Date(inc.created_at).toLocaleString()}
                    </td>
                    <td className="px-4 py-3 font-mono font-semibold text-[#101828]">
                      {inc.booking_reference ?? `#${inc.booking_id}`}
                    </td>
                    <td className="px-4 py-3 text-slate-700">{inc.lot_name ?? `Lot #${inc.lot_id}`}</td>
                    <td className="px-4 py-3">
                      <span className="rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-900">
                        {inc.incident_type.replace(/_/g, ' ')}
                      </span>
                    </td>
                    <td className="px-4 py-3 text-slate-700">{inc.reason}</td>
                    <td className="px-6 py-3 text-right font-mono font-bold text-[#16A34A] tabular-nums">
                      ₹{inc.refund_amount_inr.toFixed(2)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Facility-Side Cancellation Modal */}
      {ownerCancelTarget && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-[#101828]/60 p-4 backdrop-blur-xs"
          role="dialog"
          aria-modal="true"
          aria-labelledby="owner-cancel-title"
        >
          <div className="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-6 shadow-2xl">
            <div className="flex items-start justify-between gap-4">
              <div>
                <p className="text-xs font-semibold text-[#D97706]">
                  Facility-Side Cancellation · {ownerCancelTarget.booking_reference}
                </p>
                <h3 id="owner-cancel-title" className="mt-1 text-base font-bold text-[#101828]">
                  Cancel Customer Reservation
                </h3>
              </div>
              <button
                type="button"
                onClick={() => setOwnerCancelTarget(null)}
                aria-label="Close modal"
                className="rounded-lg border border-slate-200 p-1.5 text-slate-500 hover:bg-[#F5F7FA]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="mt-4 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-950">
              Cancelling from the facility side issues a <strong>100% test-mode refund</strong> (₹
              {ownerCancelTarget.status === 'confirmed'
                ? ownerCancelTarget.total_amount_inr.toFixed(2)
                : '0.00'}{' '}
              with zero customer penalty), restores capacity, and records an incident for platform monitoring.
            </div>

            <div className="mt-4">
              <label htmlFor="owner-cancel-reason" className="block text-xs font-semibold text-slate-700">
                Required Facility Cancellation Reason
              </label>
              <textarea
                id="owner-cancel-reason"
                rows={3}
                maxLength={255}
                value={ownerCancelReason}
                onChange={(e) => setOwnerCancelReason(e.target.value)}
                placeholder="e.g. Emergency basement maintenance / gate closure"
                className="mt-1.5 w-full rounded-lg border border-slate-200 bg-[#F5F7FA] px-3 py-2 text-xs text-[#101828] focus:border-[#00B8C8] focus:bg-white focus:outline-none"
              />
            </div>

            {ownerCancelError && (
              <div className="mt-3 flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{ownerCancelError}</span>
              </div>
            )}

            <div className="mt-5 flex items-center justify-end gap-2.5 border-t border-slate-200 pt-4">
              <button
                type="button"
                onClick={() => setOwnerCancelTarget(null)}
                className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-xs font-semibold text-[#101828] hover:bg-[#F5F7FA]"
              >
                Keep Booking
              </button>
              <button
                type="button"
                disabled={ownerCancelBusy}
                onClick={handleOwnerCancelSubmit}
                className="rounded-lg bg-[#DC2626] px-4 py-2 text-xs font-semibold text-white hover:bg-red-700 disabled:opacity-50"
              >
                {ownerCancelBusy ? 'Cancelling...' : 'Confirm Full-Refund Cancel'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
