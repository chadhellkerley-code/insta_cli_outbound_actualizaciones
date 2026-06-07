import '../styles/globals.css';
import Head from 'next/head';
import { IBM_Plex_Mono, Manrope } from 'next/font/google';
import { useEffect } from 'react';
import { useRouter } from 'next/router';
import AppShell from '../components/AppShell';
import FullScreenLoader from '../components/FullScreenLoader';
import { AuthProvider, useAuth } from '../lib/auth';
import {
  authRoutes,
  getSafeRedirectPath,
  protectedRoutes,
} from '../lib/routes';

const manrope = Manrope({
  subsets: ['latin'],
  variable: '--font-sans',
});

const ibmPlexMono = IBM_Plex_Mono({
  subsets: ['latin'],
  variable: '--font-mono',
  weight: ['400', '500'],
});

function RouteController({ Component, pageProps }) {
  const router = useRouter();
  const { loading, session } = useAuth();

  const isProtectedRoute = protectedRoutes.includes(router.pathname);
  const isAuthRoute = authRoutes.includes(router.pathname);
  const isRootRoute = router.pathname === '/';

  useEffect(() => {
    if (loading) {
      return;
    }

    if (isRootRoute) {
      router.replace(session ? '/dashboard' : '/login');
      return;
    }

    if (isProtectedRoute && !session) {
      router.replace(`/login?next=${encodeURIComponent(router.asPath)}`);
      return;
    }

    if (isAuthRoute && session) {
      router.replace(getSafeRedirectPath(router.query.next));
    }
  }, [isAuthRoute, isProtectedRoute, isRootRoute, loading, router, session]);

  const shouldShowLoader =
    loading ||
    isRootRoute ||
    (isProtectedRoute && !session) ||
    (isAuthRoute && Boolean(session));

  if (shouldShowLoader) {
    return <FullScreenLoader label={loading ? 'Loading workspace...' : 'Redirecting...'} />;
  }

  const page = <Component {...pageProps} />;

  if (isProtectedRoute) {
    return <AppShell>{page}</AppShell>;
  }

  return page;
}

export default function MyApp({ Component, pageProps }) {
  return (
    <>
      <Head>
        <title>Insta CLI Outbound</title>
        <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
      </Head>
      <div className={`${manrope.variable} ${ibmPlexMono.variable} font-sans`}>
        <AuthProvider>
          <RouteController Component={Component} pageProps={pageProps} />
        </AuthProvider>
      </div>
    </>
  );
}
