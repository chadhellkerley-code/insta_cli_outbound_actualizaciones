import { createContext, useContext, useEffect, useRef, useState } from 'react';
import {
  onAuthStateChanged,
  signInWithEmailAndPassword,
  signOut as firebaseSignOut,
} from 'firebase/auth';
import { firebaseAuth, firebaseConfigError } from './firebaseClient';
import { syncLocalAgentOwner } from './localAgentClient';

const AuthContext = createContext(null);
const workspaceOwnerIdOverride = process.env.NEXT_PUBLIC_WORKSPACE_OWNER_ID || '';

function buildWorkspaceUuid(value = '') {
  const input = `firebase:${String(value || '').trim()}`;
  let h1 = 0xdeadbeef;
  let h2 = 0x41c6ce57;
  let h3 = 0xc0decafe;
  let h4 = 0x9e3779b9;

  for (let index = 0; index < input.length; index += 1) {
    const charCode = input.charCodeAt(index);
    h1 = Math.imul(h1 ^ charCode, 2654435761);
    h2 = Math.imul(h2 ^ charCode, 1597334677);
    h3 = Math.imul(h3 ^ charCode, 2246822519);
    h4 = Math.imul(h4 ^ charCode, 3266489917);
  }

  const hex = [h1, h2, h3, h4]
    .map((valuePart) => (valuePart >>> 0).toString(16).padStart(8, '0'))
    .join('');
  const uuidHex = `${hex.slice(0, 12)}5${hex.slice(13, 16)}${(
    (parseInt(hex.slice(16, 17), 16) & 0x3) |
    0x8
  ).toString(16)}${hex.slice(17, 32)}`;

  return [
    uuidHex.slice(0, 8),
    uuidHex.slice(8, 12),
    uuidHex.slice(12, 16),
    uuidHex.slice(16, 20),
    uuidHex.slice(20, 32),
  ].join('-');
}

function normalizeFirebaseUser(firebaseUser) {
  if (!firebaseUser) {
    return null;
  }

  const firebaseUid = firebaseUser.uid;
  const workspaceOwnerId = workspaceOwnerIdOverride.trim() || buildWorkspaceUuid(firebaseUid);

  return {
    id: workspaceOwnerId,
    uid: workspaceOwnerId,
    firebaseUid,
    email: firebaseUser.email || '',
    displayName: firebaseUser.displayName || '',
    emailVerified: Boolean(firebaseUser.emailVerified),
    provider: 'firebase',
  };
}

function buildSession(firebaseUser) {
  const user = normalizeFirebaseUser(firebaseUser);
  return user ? { user } : null;
}

function formatFirebaseAuthError(error) {
  const code = error?.code || '';
  if (code === 'auth/invalid-credential' || code === 'auth/wrong-password') {
    return 'Email o contraseña incorrectos.';
  }
  if (code === 'auth/user-not-found') {
    return 'No existe un usuario con ese email.';
  }
  if (code === 'auth/too-many-requests') {
    return 'Demasiados intentos. Esperá unos minutos y volvé a probar.';
  }
  if (code === 'auth/user-disabled') {
    return 'Tu usuario está desactivado.';
  }
  return error?.message || 'No se pudo iniciar sesión.';
}

export function AuthProvider({ children }) {
  const [session, setSession] = useState(null);
  const [loading, setLoading] = useState(true);
  const [authError, setAuthError] = useState(firebaseConfigError);
  const lastSyncedOwnerIdRef = useRef('');

  useEffect(() => {
    if (!firebaseAuth) {
      setAuthError(firebaseConfigError || 'Firebase Auth is not configured.');
      setSession(null);
      setLoading(false);
      return undefined;
    }

    const unsubscribe = onAuthStateChanged(firebaseAuth, (firebaseUser) => {
      setAuthError('');
      setSession(buildSession(firebaseUser));
      setLoading(false);
    }, (error) => {
      setAuthError(formatFirebaseAuthError(error));
      setSession(null);
      setLoading(false);
    });

    return () => {
      unsubscribe();
    };
  }, []);

  useEffect(() => {
    const ownerId = String(session?.user?.id || '').trim();
    const email = String(session?.user?.email || '').trim();

    if (!ownerId) {
      lastSyncedOwnerIdRef.current = '';
      return;
    }

    if (lastSyncedOwnerIdRef.current === ownerId) {
      return;
    }

    lastSyncedOwnerIdRef.current = ownerId;
    let cancelled = false;

    syncLocalAgentOwner(ownerId, email)
      .then((result) => {
        if (cancelled) {
          return;
        }
        console.debug('[local-agent] owner sync result', {
          ownerId,
          status: result?.status || 'unknown',
          clientUserId: result?.client_user_id || null,
          warning: result?.warning || null,
        });
      })
      .catch((error) => {
        if (cancelled) {
          return;
        }
        console.debug('[local-agent] owner sync skipped', {
          ownerId,
          error: error?.message || 'Agent unreachable',
        });
      });

    return () => {
      cancelled = true;
    };
  }, [session?.user?.email, session?.user?.id]);

  async function signIn({ email, password }) {
    if (!firebaseAuth) {
      return { data: null, error: { message: authError || 'Firebase Auth is not configured.' } };
    }

    try {
      const credential = await signInWithEmailAndPassword(firebaseAuth, email.trim(), password);
      const nextSession = buildSession(credential.user);
      setSession(nextSession);
      return { data: { session: nextSession, user: nextSession?.user || null }, error: null };
    } catch (error) {
      return { data: null, error: { message: formatFirebaseAuthError(error), originalError: error } };
    }
  }

  async function signOut() {
    if (!firebaseAuth) {
      setSession(null);
      return { error: null };
    }

    try {
      await firebaseSignOut(firebaseAuth);
      setSession(null);
      return { error: null };
    } catch (error) {
      return { error: { message: formatFirebaseAuthError(error), originalError: error } };
    }
  }

  return (
    <AuthContext.Provider
      value={{
        session,
        user: session?.user ?? null,
        loading,
        authError,
        isAuthenticated: Boolean(session),
        signIn,
        signOut,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const context = useContext(AuthContext);

  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider.');
  }

  return context;
}
