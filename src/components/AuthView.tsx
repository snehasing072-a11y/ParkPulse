import { useState, type FormEvent } from 'react';
import { AlertCircle, ArrowLeft, Building2, Car, Eye, EyeOff, Lock, ShieldCheck } from 'lucide-react';
import { ApiValidationError, loginAccount, registerAccount } from '../api/client';
import type { AuthUser, UserRole } from '../types/parking';

interface AuthViewProps {
  initialMode?: 'login' | 'register';
  initialRole?: UserRole;
  notice?: string | null;
  onAuthenticated: (user: AuthUser) => void;
  onBackToHome: () => void;
}

export function AuthView({
  initialMode = 'login',
  initialRole = 'driver',
  notice = null,
  onAuthenticated,
  onBackToHome,
}: AuthViewProps) {
  const [mode, setMode] = useState<'login' | 'register'>(initialMode);
  const [role, setRole] = useState<UserRole>(initialRole);
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  function resetFeedback() {
    setErrorMessage(null);
    setFieldErrors({});
  }

  function handleModeSwitch(nextMode: 'login' | 'register') {
    setMode(nextMode);
    resetFeedback();
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    resetFeedback();

    const nextFieldErrors: Record<string, string> = {};
    const cleanEmail = email.trim().toLowerCase();
    const cleanName = name.trim();

    if (!cleanEmail || !cleanEmail.includes('@') || !cleanEmail.split('@')[1]?.includes('.')) {
      nextFieldErrors.email = 'Enter a valid email address.';
    }

    if (mode === 'register') {
      if (cleanName.length < 2) {
        nextFieldErrors.name = 'Full name must be at least 2 characters.';
      }
      if (password.length < 8) {
        nextFieldErrors.password = 'Password must be at least 8 characters long.';
      }
      if (password !== confirmPassword) {
        nextFieldErrors.confirmPassword = 'Passwords do not match.';
      }
    } else if (!password) {
      nextFieldErrors.password = 'Enter your password.';
    }

    if (Object.keys(nextFieldErrors).length > 0) {
      setFieldErrors(nextFieldErrors);
      return;
    }

    setSubmitting(true);
    try {
      const response =
        mode === 'register'
          ? await registerAccount({
              name: cleanName,
              email: cleanEmail,
              password,
              role,
            })
          : await loginAccount({
              email: cleanEmail,
              password,
            });
      onAuthenticated(response.user);
    } catch (err) {
      if (err instanceof ApiValidationError) {
        const mapped: Record<string, string> = {};
        for (const item of err.errors) {
          if (item.field) mapped[item.field] = item.message;
        }
        setFieldErrors(mapped);
        setErrorMessage(err.message);
      } else {
        setErrorMessage(err instanceof Error ? err.message : 'Authentication failed.');
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="mx-auto max-w-[1040px] px-6 py-12 sm:py-16">
      <button
        type="button"
        onClick={onBackToHome}
        className="mb-6 inline-flex items-center gap-2 text-sm font-medium text-slate-600 transition-colors hover:text-[#101828]"
      >
        <ArrowLeft className="h-4 w-4" />
        Back to Driver Search
      </button>

      <div className="grid grid-cols-1 overflow-hidden rounded-2xl border border-slate-200 bg-white lg:grid-cols-12">
        <div className="flex flex-col justify-between bg-[#101828] p-8 text-white lg:col-span-5 lg:p-10">
          <div>
            <p className="text-xs font-semibold tracking-wide text-[#00D4E5]">ParkPulse Accounts</p>
            <h1
              className="mt-3 text-2xl font-bold tracking-tight text-white sm:text-3xl"
              style={{ textWrap: 'balance' }}
            >
              {mode === 'register'
                ? 'Create your driver or parking owner account'
                : 'Sign in to ParkPulse'}
            </h1>
            <p className="mt-3 text-sm leading-relaxed text-slate-300">
              Drivers search and inspect forecasted availability across Greater Noida. Parking facility owners list lots, set bookable capacity, and manage active hours.
            </p>

            <div className="mt-8 space-y-5 border-t border-slate-800 pt-6 text-sm text-slate-300">
              <div className="flex items-start gap-3">
                <Car className="mt-0.5 h-4 w-4 shrink-0 text-[#00D4E5]" />
                <div>
                  <p className="font-semibold text-white">Driver Accounts</p>
                  <p className="mt-0.5 text-xs text-slate-400">
                    Discover active Greater Noida lots with arrival forecasts and walking distance ranking.
                  </p>
                </div>
              </div>
              <div className="flex items-start gap-3">
                <Building2 className="mt-0.5 h-4 w-4 shrink-0 text-[#00D4E5]" />
                <div>
                  <p className="font-semibold text-white">Parking Owner Portal</p>
                  <p className="mt-0.5 text-xs text-slate-400">
                    Register facilities, configure total and bookable slot capacity, set hourly rates, and toggle live listing visibility.
                  </p>
                </div>
              </div>
              <div className="flex items-start gap-3">
                <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-[#00D4E5]" />
                <div>
                  <p className="font-semibold text-white">Protected Sessions</p>
                  <p className="mt-0.5 text-xs text-slate-400">
                    Passwords use salted cryptographic hashing and owner endpoints enforce strict role and ownership verification.
                  </p>
                </div>
              </div>
            </div>
          </div>

          <p className="mt-8 text-xs text-slate-400">
            Greater Noida Mobility Network · Role-Protected Access
          </p>
        </div>

        <div className="p-8 lg:col-span-7 lg:p-10">
          <div className="inline-flex rounded-lg border border-slate-200 bg-[#F5F7FA] p-1">
            <button
              type="button"
              onClick={() => handleModeSwitch('login')}
              className={`whitespace-nowrap shrink-0 rounded-md px-4 py-2 text-xs font-semibold transition-colors ${
                mode === 'login'
                  ? 'bg-white text-[#101828] shadow-sm'
                  : 'text-slate-600 hover:text-[#101828]'
              }`}
            >
              Sign In
            </button>
            <button
              type="button"
              onClick={() => handleModeSwitch('register')}
              className={`whitespace-nowrap shrink-0 rounded-md px-4 py-2 text-xs font-semibold transition-colors ${
                mode === 'register'
                  ? 'bg-white text-[#101828] shadow-sm'
                  : 'text-slate-600 hover:text-[#101828]'
              }`}
            >
              Create Account
            </button>
          </div>

          {notice && (
            <div className="mt-5 flex items-start gap-2.5 rounded-lg border border-[#00D4E5]/40 bg-[#00D4E5]/10 px-4 py-3 text-xs text-[#101828]">
              <Lock className="mt-0.5 h-4 w-4 shrink-0 text-[#008C99]" />
              <span>{notice}</span>
            </div>
          )}

          {errorMessage && (
            <div
              role="alert"
              className="mt-5 flex items-start gap-2.5 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-xs text-red-700"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{errorMessage}</span>
            </div>
          )}

          <form onSubmit={handleSubmit} className="mt-6 space-y-5" noValidate>
            {mode === 'register' && (
              <div>
                <span className="block text-xs font-semibold text-[#101828]">Account Type</span>
                <div className="mt-2 grid grid-cols-2 gap-3">
                  <button
                    type="button"
                    onClick={() => setRole('driver')}
                    className={`flex flex-col items-start rounded-lg border px-4 py-3 text-left transition-colors ${
                      role === 'driver'
                        ? 'border-[#00B8C8] bg-[#00D4E5]/10 text-[#101828]'
                        : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300'
                    }`}
                  >
                    <span className="text-sm font-semibold text-[#101828]">Driver</span>
                    <span className="mt-0.5 text-xs text-slate-500">Find & forecast lots</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setRole('owner')}
                    className={`flex flex-col items-start rounded-lg border px-4 py-3 text-left transition-colors ${
                      role === 'owner'
                        ? 'border-[#00B8C8] bg-[#00D4E5]/10 text-[#101828]'
                        : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300'
                    }`}
                  >
                    <span className="text-sm font-semibold text-[#101828]">Parking Owner</span>
                    <span className="mt-0.5 text-xs text-slate-500">Manage facilities & capacity</span>
                  </button>
                </div>
              </div>
            )}

            {mode === 'register' && (
              <div>
                <label htmlFor="auth-name" className="block text-xs font-semibold text-[#101828]">
                  Full Name
                </label>
                <input
                  id="auth-name"
                  type="text"
                  autoComplete="name"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g., Aarav Sharma"
                  className="mt-1.5 w-full rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 text-sm text-[#101828] placeholder:text-slate-400 focus:border-[#00B8C8] focus:outline-none"
                />
                {fieldErrors.name && (
                  <p className="mt-1 text-xs text-red-600">{fieldErrors.name}</p>
                )}
              </div>
            )}

            <div>
              <label htmlFor="auth-email" className="block text-xs font-semibold text-[#101828]">
                Email Address
              </label>
              <input
                id="auth-email"
                type="email"
                autoComplete="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@example.com"
                className="mt-1.5 w-full rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 text-sm text-[#101828] placeholder:text-slate-400 focus:border-[#00B8C8] focus:outline-none"
              />
              {fieldErrors.email && (
                <p className="mt-1 text-xs text-red-600">{fieldErrors.email}</p>
              )}
            </div>

            <div>
              <label htmlFor="auth-password" className="block text-xs font-semibold text-[#101828]">
                Password
              </label>
              <div className="relative mt-1.5">
                <input
                  id="auth-password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete={mode === 'register' ? 'new-password' : 'current-password'}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder={mode === 'register' ? 'At least 8 characters' : 'Enter your password'}
                  className="w-full rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 pr-10 text-sm text-[#101828] placeholder:text-slate-400 focus:border-[#00B8C8] focus:outline-none"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((prev) => !prev)}
                  aria-label={showPassword ? 'Hide password' : 'Show password'}
                  className="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-700"
                >
                  {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                </button>
              </div>
              {fieldErrors.password && (
                <p className="mt-1 text-xs text-red-600">{fieldErrors.password}</p>
              )}
            </div>

            {mode === 'register' && (
              <div>
                <label htmlFor="auth-confirm-password" className="block text-xs font-semibold text-[#101828]">
                  Confirm Password
                </label>
                <input
                  id="auth-confirm-password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="Re-enter your password"
                  className="mt-1.5 w-full rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 text-sm text-[#101828] placeholder:text-slate-400 focus:border-[#00B8C8] focus:outline-none"
                />
                {fieldErrors.confirmPassword && (
                  <p className="mt-1 text-xs text-red-600">{fieldErrors.confirmPassword}</p>
                )}
              </div>
            )}

            <button
              type="submit"
              disabled={submitting}
              className="w-full whitespace-nowrap rounded-lg bg-[#101828] px-5 py-3 text-sm font-semibold text-white transition-colors hover:bg-[#1D2939] disabled:cursor-not-allowed disabled:opacity-60"
            >
              {submitting
                ? mode === 'register'
                  ? 'Creating Account...'
                  : 'Signing In...'
                : mode === 'register'
                  ? role === 'owner'
                    ? 'Create Owner Account'
                    : 'Create Driver Account'
                  : 'Sign In'}
            </button>
          </form>
        </div>
      </div>
    </section>
  );
}
