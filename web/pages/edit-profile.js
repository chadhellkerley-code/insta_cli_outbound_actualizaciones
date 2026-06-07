import { useEffect, useMemo, useState } from 'react';
import NoticeBanner from '../components/NoticeBanner';
import SectionCard from '../components/SectionCard';
import { useAuth } from '../lib/auth';
import {
  formatServiceError,
  openProfile,
  openProfileAndScan,
  updateLocalAccountUsername,
} from '../lib/localAgentClient';
import { listAccounts } from '../lib/workspaceData';

function formatHandle(username) {
  const value = String(username || '').trim().replace(/^@+/, '');
  return value ? `@${value}` : 'Cuenta sin username';
}

function formatProxy(account) {
  return account.assignedProxyLabel || 'Sin proxy asignado';
}

const STATUS_META = {
  connected: { label: 'Conectada', badgeClassName: 'bg-emerald-100 text-emerald-700' },
  challenge: { label: 'Challenge', badgeClassName: 'bg-amber-100 text-amber-700' },
  disconnected: { label: 'Desconectada', badgeClassName: 'bg-red-100 text-red-700' },
  queued: { label: 'En cola', badgeClassName: 'bg-blue-100 text-blue-700' },
  running: { label: 'Conectando', badgeClassName: 'bg-blue-100 text-blue-700' },
  idle: { label: 'Inactiva', badgeClassName: 'bg-slate-100 text-slate-600' },
};

function getDisplayStatus(account) {
  if (account?.loginJobState === 'running') {
    return 'running';
  }

  if (account?.loginJobState === 'queued') {
    return 'queued';
  }

  if (account?.loginStatus === 'connected') {
    return 'connected';
  }

  if (account?.loginStatus === 'challenge') {
    return 'challenge';
  }

  if (account?.loginStatus === 'disconnected') {
    return account?.lastLoginAttemptAt || account?.statusDetail ? 'disconnected' : 'idle';
  }

  return 'idle';
}

function getStatusCopy(account) {
  const displayStatus = getDisplayStatus(account);
  return STATUS_META[displayStatus]?.label || STATUS_META.idle.label;
}

export default function EditProfilePage() {
  const { user } = useAuth();
  const [accounts, setAccounts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [pageError, setPageError] = useState('');
  const [pageNotice, setPageNotice] = useState('');
  const [selectedAccount, setSelectedAccount] = useState(null);
  const [actionLoading, setActionLoading] = useState('');
  const [scanState, setScanState] = useState(null);
  const [renameDraft, setRenameDraft] = useState(null);
  const [savingUsername, setSavingUsername] = useState(false);

  const accountCountLabel = useMemo(() => {
    if (!accounts.length) {
      return 'No hay cuentas locales todavia.';
    }
    return `${accounts.length} cuenta${accounts.length === 1 ? '' : 's'} disponible${accounts.length === 1 ? '' : 's'}.`;
  }, [accounts.length]);

  async function loadAccounts({ silent = false } = {}) {
    if (silent) {
      setRefreshing(true);
    } else {
      setLoading(true);
    }

    try {
      const rows = user?.id ? await listAccounts(user.id) : [];
      setAccounts(rows);
      setPageError('');
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudieron cargar las cuentas locales.'));
    } finally {
      if (silent) {
        setRefreshing(false);
      } else {
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    loadAccounts().catch(() => null);
  }, [user?.id]);

  function closeModal() {
    if (actionLoading) {
      return;
    }
    setSelectedAccount(null);
  }

  async function handleOpenProfile() {
    if (!selectedAccount) {
      return;
    }

    const username = selectedAccount.username;
    setActionLoading('open-profile');
    setPageError('');
    setPageNotice('');

    try {
      const result = await openProfile(username, {
        ownerId: user?.id,
        email: user?.email,
      });
      setPageNotice(result.message || `${formatHandle(username)} abierta en el browser local.`);
      setSelectedAccount(null);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo abrir el perfil en el browser local.'));
    } finally {
      setActionLoading('');
    }
  }

  async function handleOpenProfileAndScan() {
    if (!selectedAccount) {
      return;
    }

    const account = selectedAccount;
    setActionLoading('open-profile-and-scan');
    setPageError('');
    setRenameDraft(null);
    setScanState({
      username: account.username,
      label: formatHandle(account.username),
      status: 'waiting',
    });
    setPageNotice(
      `${formatHandle(account.username)} abierta en el browser local. Cuando cierres Chrome, vamos a leer el username actual.`,
    );
    setSelectedAccount(null);

    try {
      const result = await openProfileAndScan(account.username, {
        ownerId: user?.id,
        email: user?.email,
      });
      const scannedUsername = String(result.newUsername || '').trim();

      setScanState({
        username: account.username,
        label: formatHandle(account.username),
        status: 'closed',
      });
      setRenameDraft({
        oldUsername: account.username,
        scannedUsername,
        value: scannedUsername,
      });
      setPageNotice('Browser cerrado. Ingresa el nuevo username para confirmar la actualizacion local.');
    } catch (error) {
      setScanState(null);
      setPageError(formatServiceError(error, 'No se pudo escanear el username al cerrar el browser.'));
    } finally {
      setActionLoading('');
    }
  }

  async function handleConfirmUsernameUpdate(event) {
    event.preventDefault();

    if (!renameDraft) {
      return;
    }

    const nextUsername = String(renameDraft.value || '').trim();
    if (!nextUsername) {
      setPageError('Ingresa el nuevo username antes de confirmar.');
      return;
    }

    setSavingUsername(true);
    setPageError('');

    try {
      await updateLocalAccountUsername(renameDraft.oldUsername, nextUsername, {
        ownerId: user?.id,
        email: user?.email,
      });
      await loadAccounts({ silent: true });
      setPageNotice(`${formatHandle(renameDraft.oldUsername)} actualizada a ${formatHandle(nextUsername)}.`);
      setRenameDraft(null);
      setScanState(null);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo actualizar el username en local_accounts.'));
    } finally {
      setSavingUsername(false);
    }
  }

  return (
    <div className="space-y-6">
      {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}
      {pageNotice ? <NoticeBanner tone="blue">{pageNotice}</NoticeBanner> : null}

      {scanState?.status === 'waiting' ? (
        <NoticeBanner tone="amber">
          Browser abierto para {scanState.label}. Este request queda esperando hasta que cierres la ventana.
        </NoticeBanner>
      ) : null}

      {renameDraft ? (
        <SectionCard
          description="Despues de cerrar el browser, confirma el username final para actualizar local_accounts."
          title="Cambiar username"
        >
          <form className="space-y-4" onSubmit={handleConfirmUsernameUpdate}>
            <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700">
              Browser cerrado. Ingresa el nuevo username:
            </div>

            <div className="space-y-2">
              <label className="text-sm font-medium text-slate-700" htmlFor="new-username">
                Nuevo username
              </label>
              <input
                className="w-full rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-900 outline-none transition focus:border-blue-400 focus:ring-4 focus:ring-blue-100"
                id="new-username"
                onChange={(event) =>
                  setRenameDraft((current) =>
                    current
                      ? {
                          ...current,
                          value: event.target.value,
                        }
                      : current
                  )
                }
                placeholder="nuevo_username"
                type="text"
                value={renameDraft.value}
              />
            </div>

            {renameDraft.scannedUsername ? (
              <p className="text-sm text-slate-500">Detectado por el agente: {formatHandle(renameDraft.scannedUsername)}</p>
            ) : (
              <p className="text-sm text-slate-500">El agente no devolvio un username visible. Puedes ingresarlo manualmente.</p>
            )}

            <div className="flex flex-wrap gap-3">
              <button className="btn-primary" disabled={savingUsername} type="submit">
                {savingUsername ? 'Guardando...' : 'Confirmar username'}
              </button>
              <button
                className="btn-secondary"
                disabled={savingUsername}
                onClick={() => {
                  setRenameDraft(null);
                  setScanState(null);
                }}
                type="button"
              >
                Cancelar
              </button>
            </div>
          </form>
        </SectionCard>
      ) : null}

      <SectionCard
        action={
          <button className="btn-secondary" disabled={loading || refreshing} onClick={() => loadAccounts({ silent: true })} type="button">
            {refreshing ? 'Actualizando...' : 'Actualizar'}
          </button>
        }
        description="Selecciona una cuenta para abrir su perfil Chrome local y editar manualmente el perfil o el username."
        title="Selector de cuentas"
      >
        <div className="space-y-4">
          <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700">
            {accountCountLabel}
          </div>

          {loading ? (
            <div className="rounded-3xl border border-slate-200 bg-slate-50 px-6 py-10 text-center text-sm text-slate-600">
              Cargando cuentas locales...
            </div>
          ) : accounts.length ? (
            <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
              {accounts.map((account) => {
                const isSelected = selectedAccount?.id === account.id;
                const displayStatus = getDisplayStatus(account);
                const statusMeta = STATUS_META[displayStatus] || STATUS_META.idle;

                return (
                  <button
                    className={`rounded-3xl border px-5 py-5 text-left transition ${
                      isSelected
                        ? 'border-blue-400 bg-blue-50 shadow-lg shadow-blue-100'
                        : 'border-slate-200 bg-white hover:border-slate-300 hover:shadow-lg hover:shadow-slate-200/70'
                    }`}
                    key={account.id}
                    onClick={() => setSelectedAccount(account)}
                    type="button"
                  >
                    <div className="flex items-start justify-between gap-4">
                      <div>
                        <p className="text-lg font-semibold text-slate-950">{formatHandle(account.username)}</p>
                        {account.localAccountId ? (
                          <p className="mt-1 text-sm text-slate-500">ID local {account.localAccountId}</p>
                        ) : null}
                      </div>
                      <span
                        className={`rounded-full px-3 py-1 text-xs font-semibold ${statusMeta.badgeClassName}`}
                      >
                        {getStatusCopy(account)}
                      </span>
                    </div>

                    <div className="mt-4 space-y-2 text-sm text-slate-600">
                      <p>Proxy: {formatProxy(account)}</p>
                      <p>Estado del agente: {account.loginJobState || 'idle'}</p>
                      <p>{account.statusDetail || 'Sin detalle adicional.'}</p>
                    </div>
                  </button>
                );
              })}
            </div>
          ) : (
            <div className="rounded-3xl border border-dashed border-slate-200 bg-slate-50 px-6 py-10 text-center text-sm text-slate-600">
              No hay cuentas en `local_accounts`.
            </div>
          )}
        </div>
      </SectionCard>

      {selectedAccount ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 px-4 py-8">
          <div className="w-full max-w-lg rounded-3xl bg-white p-6 shadow-2xl shadow-slate-950/20">
            <div className="flex items-start justify-between gap-4">
              <div>
                <p className="text-sm font-semibold uppercase tracking-[0.18em] text-blue-600">Editar perfil</p>
                <h2 className="mt-2 text-2xl font-semibold text-slate-950">{formatHandle(selectedAccount.username)}</h2>
                <p className="mt-2 text-sm text-slate-600">
                  Elige si quieres abrir el browser para editar manualmente el perfil o esperar el escaneo del nuevo username al cerrar.
                </p>
              </div>
              <button
                className="rounded-full border border-slate-200 px-3 py-1 text-sm text-slate-500 transition hover:border-slate-300 hover:text-slate-700"
                disabled={Boolean(actionLoading)}
                onClick={closeModal}
                type="button"
              >
                Cerrar
              </button>
            </div>

            {selectedAccount.loginStatus !== 'connected' ? (
              <div className="mt-5">
                <NoticeBanner tone="amber">
                  Esta cuenta no figura como conectada. Si el agente rechaza la apertura, primero reconectala desde Cuentas.
                </NoticeBanner>
              </div>
            ) : null}

            <div className="mt-6 grid gap-3">
              <button
                className="rounded-3xl border border-slate-200 bg-slate-50 px-5 py-4 text-left transition hover:border-slate-300 hover:bg-slate-100"
                disabled={Boolean(actionLoading)}
                onClick={handleOpenProfile}
                type="button"
              >
                <p className="text-base font-semibold text-slate-950">Editar perfil</p>
                <p className="mt-1 text-sm text-slate-600">
                  Abre el browser con el perfil Chrome de esta cuenta. Cuando cierres, no hacemos nada mas.
                </p>
              </button>

              <button
                className="rounded-3xl border border-blue-200 bg-blue-50 px-5 py-4 text-left transition hover:border-blue-300 hover:bg-blue-100"
                disabled={Boolean(actionLoading)}
                onClick={handleOpenProfileAndScan}
                type="button"
              >
                <p className="text-base font-semibold text-slate-950">Cambiar username</p>
                <p className="mt-1 text-sm text-slate-600">
                  Abre el browser, espera a que lo cierres y despues devuelve el username detectado para confirmarlo en local_accounts.
                </p>
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
