import { useEffect, useState } from 'react';
import {
  discoverParkingLots,
  fetchAuthSession,
  fetchLots,
  fetchRecentSearches,
  logoutAccount,
} from './api/client';
import { AuthView } from './components/AuthView';
import { DriverBookingsView } from './components/DriverBookingsView';
import { Footer } from './components/Footer';
import { LandingSections } from './components/LandingSections';
import { LotDirectory } from './components/LotDirectory';
import { Navbar } from './components/Navbar';
import { OwnerDashboard } from './components/OwnerDashboard';
import { ParkingDetails, type SelectedLotContext } from './components/ParkingDetails';
import { haversineMeters, type UserCoordinates } from './components/ParkingMap';
import { PredictionDashboard } from './components/PredictionDashboard';
import { RewardsHubView } from './components/RewardsHubView';
import { SearchForm } from './components/SearchForm';
import { SearchResults } from './components/SearchResults';
import heroParkingImg from './assets/images/hero_parking_plaza_1794584550117.jpg';
import type { AuthUser, DiscoverParams, DiscoverResponse, SearchRecord } from './types/parking';

export default function App() {
  const [recentSearches, setRecentSearches] = useState<SearchRecord[]>([]);
  const [heroImageFailed, setHeroImageFailed] = useState(false);
  const [userCoords, setUserCoords] = useState<UserCoordinates | null>(null);

  const [authUser, setAuthUser] = useState<AuthUser | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [authNotice, setAuthNotice] = useState<string | null>(null);

  const [activeView, setActiveView] = useState<
    'home' | 'results' | 'details' | 'dashboard' | 'auth' | 'owner' | 'bookings' | 'rewards'
  >('home');
  const [postAuthRedirect, setPostAuthRedirect] = useState<'details' | 'bookings' | 'rewards' | null>(
    null,
  );
  const [detailsReturnView, setDetailsReturnView] = useState<'home' | 'results'>('home');
  const [selectedLot, setSelectedLot] = useState<SelectedLotContext | null>(null);
  const [dashboardLotId, setDashboardLotId] = useState<number | null>(null);
  const [dashboardArrivalTime, setDashboardArrivalTime] = useState<string | null>(null);

  const [discoverParams, setDiscoverParams] = useState<DiscoverParams>({});
  const [discoverData, setDiscoverData] = useState<DiscoverResponse | null>(null);
  const [discoverLoading, setDiscoverLoading] = useState(false);
  const [discoverError, setDiscoverError] = useState<string | null>(null);

  useEffect(() => {
    fetchRecentSearches(5)
      .then(setRecentSearches)
      .catch(() => {
        // Non-blocking on initial landing load
      });

    fetchAuthSession()
      .then((session) => {
        setAuthUser(session.authenticated ? session.user : null);
      })
      .catch(() => {
        setAuthUser(null);
      })
      .finally(() => {
        setAuthLoading(false);
      });
  }, []);

  function refreshAuthSession() {
    fetchAuthSession()
      .then((session) => {
        if (session.authenticated && session.user) {
          setAuthUser(session.user);
        }
      })
      .catch(() => {
        // Ignore transient session refresh failure
      });
  }

  async function runDiscovery(nextParams: DiscoverParams) {
    setDiscoverParams(nextParams);
    setActiveView('results');
    setDiscoverLoading(true);
    setDiscoverError(null);
    window.scrollTo({ top: 0, behavior: 'smooth' });

    try {
      const response = await discoverParkingLots(nextParams);
      setDiscoverData(response);
    } catch (err) {
      setDiscoverError(err instanceof Error ? err.message : 'Unable to load discovery results.');
    } finally {
      setDiscoverLoading(false);
    }
  }

  function handleSearchSavedOrSelected(record: SearchRecord) {
    setRecentSearches((prev) => [record, ...prev.filter((r) => r.id !== record.id)].slice(0, 5));
    runDiscovery({
      search_id: record.id,
      vehicle_type: record.vehicle_type,
      max_walking_distance_m: record.max_walking_distance_m,
      duration_minutes: record.duration_minutes,
      preference: record.preference,
      availability_filter: 'all',
      sort_by: 'preference',
    });
  }

  function navigateHome(sectionId?: string) {
    setActiveView('home');
    if (sectionId) {
      setTimeout(() => {
        if (sectionId === 'top') {
          window.scrollTo({ top: 0, behavior: 'smooth' });
        } else {
          document.getElementById(sectionId)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
      }, 40);
    }
  }

  function scrollToSearch() {
    setActiveView('home');
    setTimeout(() => {
      const el = document.getElementById('search-form-card');
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        document.getElementById('destination')?.focus();
      }
    }, 40);
  }

  function openLotDetails(lot: SelectedLotContext, returnTo: 'home' | 'results') {
    let enriched: SelectedLotContext = lot;
    const refCoords =
      returnTo === 'results' && discoverData?.geocoding
        ? {
            lat: discoverData.geocoding.latitude,
            lng: discoverData.geocoding.longitude,
          }
        : userCoords
          ? { lat: userCoords.lat, lng: userCoords.lng }
          : null;

    if (enriched.distance_m === undefined && refCoords) {
      const dist = Math.round(
        haversineMeters(refCoords.lat, refCoords.lng, enriched.latitude, enriched.longitude),
      );
      enriched = {
        ...enriched,
        distance_m: dist,
        estimated_walking_minutes: dist > 0 ? Math.max(1, Math.round(dist / 78)) : 1,
      };
    }

    setSelectedLot(enriched);
    setDetailsReturnView(returnTo);
    setActiveView('details');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  const activeDetailsCoords: UserCoordinates | null =
    detailsReturnView === 'results' && discoverData?.geocoding
      ? {
          lat: discoverData.geocoding.latitude,
          lng: discoverData.geocoding.longitude,
          label: discoverData.geocoding.display_name,
          isLiveGps: discoverData.geocoding.source === 'user_coordinates',
        }
      : userCoords;

  function openPredictionDashboard(lotId?: number | null, arrivalTime?: string | null) {
    if (lotId !== undefined) setDashboardLotId(lotId);
    if (arrivalTime !== undefined) setDashboardArrivalTime(arrivalTime);
    setActiveView('dashboard');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  async function inspectLotById(lotId: number) {
    const fromDiscover = discoverData?.results.find((r) => r.id === lotId);
    if (fromDiscover) {
      openLotDetails(fromDiscover, 'results');
      return;
    }
    try {
      const lots = await fetchLots();
      const matched = lots.find((l) => l.id === lotId);
      if (matched) {
        openLotDetails(matched, 'home');
      }
    } catch {
      navigateHome('lot-directory');
    }
  }

  function handleAuthenticated(user: AuthUser) {
    setAuthUser(user);
    setAuthNotice(null);
    if (postAuthRedirect === 'details' && selectedLot) {
      setPostAuthRedirect(null);
      setActiveView('details');
    } else if (postAuthRedirect === 'bookings') {
      setPostAuthRedirect(null);
      setActiveView('bookings');
    } else if (postAuthRedirect === 'rewards') {
      setPostAuthRedirect(null);
      setActiveView('rewards');
    } else if (user.role === 'owner') {
      setPostAuthRedirect(null);
      setActiveView('owner');
    } else {
      setPostAuthRedirect(null);
      setActiveView('home');
    }
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  async function handleLogout() {
    await logoutAccount();
    setAuthUser(null);
    setPostAuthRedirect(null);
    if (activeView === 'owner' || activeView === 'bookings' || activeView === 'rewards') {
      setActiveView('home');
    }
  }

  async function handleSwitchToOwnerAccount() {
    await logoutAccount();
    setAuthUser(null);
    setAuthNotice('Sign in with or register a Parking Owner account to manage your parking facilities.');
    setActiveView('auth');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  return (
    <div id="top" className="min-h-screen bg-[#F5F7FA] text-[#101828]">
      <Navbar
        activeView={activeView}
        hasResults={Boolean(discoverData || discoverLoading || discoverError)}
        authUser={authUser}
        onNavigateHome={navigateHome}
        onNavigateResults={() => {
          setActiveView('results');
          window.scrollTo({ top: 0, behavior: 'smooth' });
        }}
        onNavigateDashboard={() =>
          openPredictionDashboard(
            selectedLot?.id ?? discoverData?.results[0]?.id ?? 1,
            discoverData?.query.arrival_time ?? null,
          )
        }
        onNavigateBookings={() => {
          setActiveView('bookings');
          window.scrollTo({ top: 0, behavior: 'smooth' });
        }}
        onNavigateRewards={() => {
          setActiveView('rewards');
          window.scrollTo({ top: 0, behavior: 'smooth' });
        }}
        onNavigateOwner={() => {
          setActiveView('owner');
          window.scrollTo({ top: 0, behavior: 'smooth' });
        }}
        onNavigateAuth={() => {
          setPostAuthRedirect(null);
          setAuthNotice(null);
          setActiveView('auth');
          window.scrollTo({ top: 0, behavior: 'smooth' });
        }}
        onLogout={handleLogout}
        onSearchClick={scrollToSearch}
      />

      <main>
        {activeView === 'auth' && (
          <AuthView
            initialMode="login"
            initialRole={authNotice ? 'owner' : 'driver'}
            notice={authNotice}
            onAuthenticated={handleAuthenticated}
            onBackToHome={() => navigateHome('top')}
          />
        )}

        {activeView === 'owner' && (
          <OwnerDashboard
            authUser={authUser}
            authLoading={authLoading}
            onAuthenticated={handleAuthenticated}
            onSwitchToOwnerAccount={handleSwitchToOwnerAccount}
            onBackToHome={() => navigateHome('top')}
          />
        )}

        {activeView === 'dashboard' && (
          <PredictionDashboard
            initialLotId={dashboardLotId}
            initialArrivalTime={dashboardArrivalTime}
            onBackToHome={() => navigateHome('top')}
            onInspectLot={(lotId) => inspectLotById(lotId)}
          />
        )}

        {activeView === 'results' && (
          <SearchResults
            data={discoverData}
            params={discoverParams}
            loading={discoverLoading}
            error={discoverError}
            onParamsChange={(next) => runDiscovery(next)}
            onSelectLotDetails={(lot) => openLotDetails(lot, 'results')}
            onBackToSearch={scrollToSearch}
            onRetry={() => runDiscovery(discoverParams)}
          />
        )}

        {activeView === 'bookings' && (
          <DriverBookingsView
            authUser={authUser}
            authLoading={authLoading}
            onRequireAuth={() => {
              setPostAuthRedirect('bookings');
              setAuthNotice('Sign in or create an account to view and manage your parking reservations.');
              setActiveView('auth');
              window.scrollTo({ top: 0, behavior: 'smooth' });
            }}
            onBackToHome={() => navigateHome('top')}
            onInspectLot={(lotId) => inspectLotById(lotId)}
            onOpenRewards={() => {
              setActiveView('rewards');
              window.scrollTo({ top: 0, behavior: 'smooth' });
            }}
            onUserLoyaltyRefresh={refreshAuthSession}
          />
        )}

        {activeView === 'rewards' && (
          <RewardsHubView
            authUser={authUser}
            authLoading={authLoading}
            onRequireAuth={() => {
              setPostAuthRedirect('rewards');
              setAuthNotice('Sign in or create an account to view your membership tier and reward points wallet.');
              setActiveView('auth');
              window.scrollTo({ top: 0, behavior: 'smooth' });
            }}
            onBackToHome={() => navigateHome('top')}
            onInspectLot={(lotId) => inspectLotById(lotId)}
            onProfileSynced={(partial) => {
              setAuthUser((prev) => (prev ? { ...prev, ...partial } : prev));
            }}
          />
        )}

        {activeView === 'details' && selectedLot && (
          <ParkingDetails
            lot={selectedLot}
            destinationCoords={activeDetailsCoords}
            authUser={authUser}
            initialDurationMinutes={
              detailsReturnView === 'results' ? discoverData?.query.duration_minutes ?? 120 : 120
            }
            initialArrivalTime={
              detailsReturnView === 'results' ? discoverData?.query.arrival_time ?? null : null
            }
            initialVehicleType={
              detailsReturnView === 'results' && discoverParams.vehicle_type === 'bike'
                ? 'bike'
                : 'car'
            }
            backLabel={
              detailsReturnView === 'results' ? 'Back to Search Results' : 'Back to Lot Directory'
            }
            onBack={() => {
              if (detailsReturnView === 'results') {
                setActiveView('results');
                window.scrollTo({ top: 0, behavior: 'smooth' });
              } else {
                navigateHome('lot-directory');
              }
            }}
            onBrowseDirectory={() => navigateHome('lot-directory')}
            onOpenPredictionDashboard={(lotId, arrivalTime) =>
              openPredictionDashboard(lotId, arrivalTime ?? null)
            }
            onRequireAuth={() => {
              setPostAuthRedirect('details');
              setAuthNotice(`Sign in or register a driver account to hold and reserve parking at ${selectedLot.name}.`);
              setActiveView('auth');
              window.scrollTo({ top: 0, behavior: 'smooth' });
            }}
            onViewMyBookings={() => {
              setActiveView('bookings');
              window.scrollTo({ top: 0, behavior: 'smooth' });
            }}
            onUserLoyaltyRefresh={refreshAuthSession}
          />
        )}

        {activeView === 'home' && (
          <>
            <section className="mx-auto max-w-[1200px] px-6 pb-16 pt-10 sm:pt-14">
              <div className="grid grid-cols-1 gap-10 lg:grid-cols-12 lg:items-start">
                <div className="space-y-6 lg:col-span-6">
                  <div>
                    <h1
                      className="text-4xl font-extrabold tracking-tight text-[#101828] sm:text-5xl"
                      style={{ textWrap: 'balance' }}
                    >
                      Find Your Parking Before You Arrive.
                    </h1>
                    <p className="mt-4 max-w-xl text-base leading-relaxed text-slate-600 sm:text-lg">
                      ParkPulse predicts slot availability across Greater Noida markets, transit hubs, campuses, and malls—combining transparent occupancy forecasts with walking distance and pricing preferences.
                    </p>
                  </div>

                  <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
                    {!heroImageFailed ? (
                      <img
                        src={heroParkingImg}
                        alt="Modern smart parking plaza with electric cyan wayfinding markers"
                        referrerPolicy="no-referrer"
                        onError={() => setHeroImageFailed(true)}
                        className="aspect-video w-full object-cover"
                      />
                    ) : (
                      <div className="flex aspect-video w-full flex-col items-center justify-center bg-[#101828] p-6 text-center text-white">
                        <span className="text-sm font-semibold text-[#00D4E5]">ParkPulse Urban Mobility</span>
                        <span className="mt-1 text-xs text-slate-300">Greater Noida Parking Intelligence</span>
                      </div>
                    )}
                  </div>
                </div>

                <div className="lg:col-span-6">
                  <SearchForm
                    onSearchSaved={handleSearchSavedOrSelected}
                    onOpenResults={handleSearchSavedOrSelected}
                    onCoordinatesDetected={(detected) => {
                      setUserCoords(detected);
                    }}
                    recentSearches={recentSearches}
                  />
                </div>
              </div>
            </section>

            <LandingSections />
            <LotDirectory
              userCoords={userCoords}
              onUserCoordsChange={setUserCoords}
              onSelectLotDetails={(lot) => openLotDetails(lot, 'home')}
            />
          </>
        )}
      </main>

      <Footer onNavigateHome={navigateHome} />
    </div>
  );
}
