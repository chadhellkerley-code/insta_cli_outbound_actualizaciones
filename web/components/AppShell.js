import Link from 'next/link';
import { useRouter } from 'next/router';
import { useEffect, useState } from 'react';
import { useAuth } from '../lib/auth';
import { checkLocalAgentStatus } from '../lib/localAgentClient';
import { navigationItems, pageMeta } from '../lib/routes';

function isActiveRoute(currentPath, href) {
  return currentPath === href;
}

export default function AppShell({ children }) {
  const router = useRouter();
  const { signOut, user } = useAuth();
  const [isSigningOut, setIsSigningOut] = useState(false);
  const [deviceIdShort, setDeviceIdShort] = useState('');

  const meta = pageMeta[router.pathname] || {
    title: 'WORKSPACE',
    description: '',
  };

  async function handleSignOut() {
    setIsSigningOut(true);

    try {
      await signOut();
      router.replace('/login');
    } finally {
      setIsSigningOut(false);
    }
  }

  useEffect(() => {
    let cancelled = false;

    async function loadDeviceScope() {
      try {
        const payload = await checkLocalAgentStatus({
          ownerId: user?.id,
          email: user?.email,
        });
        if (cancelled) {
          return;
        }
        const shortId =
          payload?.device_id_short ||
          String(payload?.device_id || payload?.deviceId || '').slice(0, 8);
        setDeviceIdShort(shortId);
      } catch {
        if (!cancelled) {
          setDeviceIdShort('');
        }
      }
    }

    loadDeviceScope();
    return () => {
      cancelled = true;
    };
  }, [user?.email, user?.id]);

  return (
    <div className="min-h-screen bg-slate-100">
      <aside className="border-b border-slate-200 bg-white/90 backdrop-blur lg:fixed lg:inset-y-0 lg:w-72 lg:border-b-0 lg:border-r">
        <div className="flex h-full flex-col">
          <div className="border-b border-slate-200 px-6 py-6">
            <Link className="flex items-center gap-3" href="/dashboard">
              <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-blue-600 text-lg font-semibold text-white shadow-lg shadow-blue-200">
                IO
              </div>
              <div>
                <p className="text-sm font-semibold uppercase tracking-[0.18em] text-blue-600">
                  Insta CLI
                </p>
                <h1 className="text-lg font-semibold text-slate-950">Panel</h1>
              </div>
            </Link>
          </div>

          <div className="px-4 py-5">
            <p className="px-3 text-xs font-semibold uppercase tracking-[0.18em] text-slate-400">
              WORKSPACE
            </p>
            <nav className="mt-3 flex gap-2 overflow-x-auto pb-2 lg:flex-col lg:overflow-visible">
              {navigationItems.map((item) => {
                const active = isActiveRoute(router.pathname, item.href);

                return (
                  <Link
                    className={`flex min-w-fit items-center justify-between gap-3 rounded-2xl px-4 py-3 text-sm font-medium transition ${
                      active
                        ? 'bg-blue-600 text-white shadow-lg shadow-blue-200'
                        : 'text-slate-600 hover:bg-slate-100 hover:text-slate-950'
                    }`}
                    href={item.href}
                    key={item.href}
                  >
                    <span>{item.label}</span>
                    <span
                      className={`rounded-full px-2 py-1 text-xs ${
                        active ? 'bg-white/15 text-blue-50' : 'bg-slate-100 text-slate-500'
                      }`}
                    >
                      {item.shortLabel}
                    </span>
                  </Link>
                );
              })}
            </nav>
          </div>

          <div className="mt-auto border-t border-slate-200 px-6 py-5">
            <div className="rounded-3xl bg-slate-950 px-4 py-4 text-white">
              <p className="text-xs font-semibold uppercase tracking-[0.18em] text-blue-200">
                Sesión iniciada
              </p>
              <p className="mt-2 truncate text-sm font-medium text-slate-100">
                {user?.email || 'Owner account'}
              </p>
            </div>
          </div>
        </div>
      </aside>

      <div className="lg:pl-72">
        <header className="border-b border-slate-200 bg-white/90 backdrop-blur">
          <div className="mx-auto flex max-w-7xl flex-col gap-5 px-6 py-6 lg:flex-row lg:items-center lg:justify-between">
            <div>
              <h2 className="text-3xl font-semibold tracking-tight text-slate-950">
                {meta.title}
              </h2>
            </div>

            <div className="flex flex-wrap items-center gap-3">
              <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-600">
                {new Intl.DateTimeFormat('es-AR', {
                  month: 'long',
                  day: 'numeric',
                  year: 'numeric',
                }).format(new Date())}
              </div>
              <button
                className="btn-secondary"
                disabled={isSigningOut}
                onClick={handleSignOut}
                type="button"
              >
                {isSigningOut ? 'Signing out...' : 'Logout'}
              </button>
            </div>
          </div>
        </header>

        <main className="mx-auto max-w-7xl px-6 py-8">{children}</main>

        <footer className="mx-auto max-w-7xl px-6 pb-6 text-xs text-slate-400">
          Device: {deviceIdShort || '—'}
        </footer>
      </div>
    </div>
  );
}
