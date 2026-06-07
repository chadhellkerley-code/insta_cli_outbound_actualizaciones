import { useEffect, useMemo, useRef, useState } from 'react';
import Badge from '../components/Badge';
import EmptyState from '../components/EmptyState';
import FormField from '../components/FormField';
import NoticeBanner from '../components/NoticeBanner';
import SectionCard from '../components/SectionCard';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import { startAccountLogin, startAllAccountLogins } from '../lib/accountLoginService';
import { parseCsvDocument } from '../lib/csv';
import {
  checkSelectedAccountReadiness,
  checkLocalAgentStatus,
  deleteAccount as deleteLocalAccount,
  deleteAccounts as deleteLocalAccounts,
  fetchAccountStatuses,
  formatServiceError,
  openLocalAccount,
} from '../lib/localAgentClient';
import {
  importAccounts,
  listAccounts,
  listProxies,
  saveAccount,
  setAccountActiveState,
  saveProxy,
} from '../lib/workspaceData';

const EMPTY_ACCOUNT_FORM = {
  username: '',
  password: '',
  secretTotp: '',
  addProxy: 'no',
  proxyIp: '',
  proxyPort: '',
  proxyUsername: '',
  proxyPassword: '',
};

const REQUIRED_ACCOUNT_CSV_COLUMNS = ['username', 'password', 'secret_totp'];
const OPTIONAL_ACCOUNT_CSV_COLUMNS = ['ip', 'port', 'proxy_username', 'proxy_password', 'protocol', 'proxy_protocol'];

const STATUS_CONFIG = {
  connected: { label: 'Conectada', tone: 'emerald' },
  challenge: { label: 'Challenge', tone: 'amber' },
  disconnected: { label: 'Desconectada', tone: 'red' },
  queued: { label: 'En cola', tone: 'blue' },
  running: { label: 'Conectando', tone: 'blue' },
  idle: { label: 'Inactiva', tone: 'slate' },
};

const READINESS_CONFIG = {
  ready: { label: 'Lista', tone: 'emerald' },
  review: { label: 'Revisar', tone: 'amber' },
  not_ready: { label: 'No lista', tone: 'red' },
};

function normalizeUsername(value = '') {
  return value.trim().replace(/^@+/, '').replace(/\s+/g, '').toLowerCase();
}

function normalizeProxyHost(value = '') {
  return value.trim().toLowerCase();
}

function formatUsername(value = '') {
  const normalized = normalizeUsername(value);
  return normalized ? `@${normalized}` : '';
}

function formatDateTime(value) {
  if (!value) {
    return 'Nunca';
  }

  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  }).format(new Date(value));
}

function buildProxyLabel({ host = '', port = '', username = '' }) {
  if (!host || !port) {
    return 'Sin proxy';
  }

  const base = `${normalizeProxyHost(host)}:${port}`;
  return username ? `${base} (${username.trim()})` : base;
}

function buildProxyConnectionString({ host = '', port = '', username = '', password = '' }) {
  const normalizedHost = normalizeProxyHost(host);
  const normalizedUsername = username.trim();

  if (!normalizedHost || !port) {
    return '';
  }

  if (!normalizedUsername) {
    return `http://${normalizedHost}:${port}`;
  }

  const encodedUsername = encodeURIComponent(normalizedUsername);
  const encodedPassword = encodeURIComponent(password || '');
  return `http://${encodedUsername}:${encodedPassword}@${normalizedHost}:${port}`;
}

function buildProxyMatchKey({ host = '', port = '', username = '' }) {
  const normalizedHost = normalizeProxyHost(host);
  const normalizedUsername = username.trim();
  return normalizedHost && port ? `${normalizedHost}:${port}:${normalizedUsername}` : '';
}

function getDisplayStatus(account) {
  if (account.loginJobState === 'running') {
    return 'running';
  }

  if (account.loginJobState === 'queued') {
    return 'queued';
  }

  if (account.loginStatus === 'connected') {
    return 'connected';
  }

  if (account.loginStatus === 'challenge') {
    return 'challenge';
  }

  if (account.loginStatus === 'disconnected') {
    return account.lastLoginAttemptAt || account.statusDetail ? 'disconnected' : 'idle';
  }

  return 'idle';
}

function getAccountStatusDetail(account) {
  if (account.loginJobState === 'queued') {
    return account.statusDetail || 'Queued locally. No login attempt has started yet.';
  }

  if (account.loginJobState === 'running') {
    return account.statusDetail || 'The local agent is working on this account now.';
  }

  if (account.inCooldown) {
    return (
      account.cooldownReason ||
      account.statusDetail ||
      'This account is cooling down after recent delivery friction.'
    );
  }

  if (account.statusDetail) {
    return account.statusDetail;
  }

  if (account.loginStatus === 'connected') {
    return 'Latest local login completed successfully.';
  }

  if (account.loginStatus === 'challenge') {
    return 'Challenge, checkpoint, or captcha needs attention.';
  }

  if (account.lastLoginAttemptAt) {
    return 'Latest local attempt ended without an active connected session.';
  }

  return 'No local login attempt has been recorded yet.';
}

function sortProxies(rows) {
  return [...rows].sort((left, right) => {
    const leftLabel = left.label || buildProxyLabel(left);
    const rightLabel = right.label || buildProxyLabel(right);
    return leftLabel.localeCompare(rightLabel);
  });
}

function upsertProxyIntoList(rows, nextProxy) {
  const existingIndex = rows.findIndex((row) => String(row.id) === String(nextProxy.id));

  if (existingIndex === -1) {
    return sortProxies([...rows, nextProxy]);
  }

  return sortProxies(
    rows.map((row) => (String(row.id) === String(nextProxy.id) ? nextProxy : row))
  );
}

function upsertAccountIntoList(rows, nextAccount) {
  const existingIndex = rows.findIndex((row) => String(row.id) === String(nextAccount.id));

  if (existingIndex === -1) {
    return [nextAccount, ...rows];
  }

  return rows.map((row) => (String(row.id) === String(nextAccount.id) ? nextAccount : row));
}

function mergeAccountStatuses(rows, statusRows) {
  if (!Array.isArray(statusRows) || !statusRows.length) {
    return rows;
  }

  const statusById = new Map(
    statusRows.map((status) => [String(status.accountId), status])
  );

  return rows.map((row) => {
    const status = statusById.get(String(row.id));
    if (!status) {
      return row;
    }

    return {
      ...row,
      loginStatus: status.loginStatus,
      statusDetail: status.statusDetail,
      loginJobState: status.loginJobState,
      loginRequestedAt: status.loginRequestedAt,
      lastLoginAttemptAt: status.lastLoginAttemptAt,
      lastLoginResultAt: status.lastLoginResultAt,
      healthScore: status.healthScore,
      cooldownUntil: status.cooldownUntil,
      cooldownReason: status.cooldownReason,
      inCooldown: status.inCooldown,
      cooldownRemainingSeconds: status.cooldownRemainingSeconds,
      restrictionCount: status.restrictionCount,
      lastRestrictionType: status.lastRestrictionType,
      lastRestrictionAt: status.lastRestrictionAt,
      readiness: status.readiness,
    };
  });
}

function createImportSummary(totalRows) {
  return {
    totalRows,
    createdCount: 0,
    updatedCount: 0,
    skippedCount: 0,
    invalidCount: 0,
    skipped: [],
    invalidRows: [],
  };
}

function pushImportIssue(list, rowNumber, reason) {
  return [...list, { rowNumber, reason }];
}

function getCsvField(row, field) {
  return String(row[field] || '').trim();
}

function validateAccountCsvHeaders(headers = []) {
  if (headers.length < REQUIRED_ACCOUNT_CSV_COLUMNS.length) {
    return 'El CSV debe comenzar con username, password y secret_totp.';
  }

  const firstThree = headers.slice(0, REQUIRED_ACCOUNT_CSV_COLUMNS.length);

  if (
    firstThree.some((header, index) => header !== REQUIRED_ACCOUNT_CSV_COLUMNS[index])
  ) {
    return 'Las primeras tres columnas del CSV deben ser username, password y secret_totp en ese orden.';
  }

  const unsupportedColumns = headers
    .slice(REQUIRED_ACCOUNT_CSV_COLUMNS.length)
    .filter((header) => header && !OPTIONAL_ACCOUNT_CSV_COLUMNS.includes(header));

  if (unsupportedColumns.length) {
    return `Columnas CSV no soportadas: ${unsupportedColumns.join(', ')}.`;
  }

  return '';
}

function StatusBadge({ status }) {
  const config = STATUS_CONFIG[status] || STATUS_CONFIG.idle;
  return <Badge tone={config.tone}>{config.label}</Badge>;
}

function ReadinessBadge({ readiness }) {
  const config = READINESS_CONFIG[readiness?.status] || READINESS_CONFIG.not_ready;
  return <Badge tone={config.tone}>{config.label}</Badge>;
}

function ActiveStateBadge({ isActive }) {
  return <Badge tone={isActive === false ? 'slate' : 'emerald'}>{isActive === false ? 'Desactivada' : 'Activa'}</Badge>;
}

function ProfileBadge({ account }) {
  if (account.profileStatus === 'ok') {
    return <Badge tone="emerald">Perfil OK</Badge>;
  }
  if (account.profileStatus === 'old') {
    return <Badge tone="amber">Perfil viejo</Badge>;
  }
  return <Badge tone="red">Perfil faltante</Badge>;
}

function ProxyBadge({ account }) {
  if (!account.assignedProxyId) {
    return <Badge tone="slate">Proxy local</Badge>;
  }
  if (account.proxyStatus === 'orphan') {
    return <Badge tone="red">Proxy huerfano</Badge>;
  }
  return <Badge tone={account.proxyIsPoolProxy ? 'blue' : 'emerald'}>Proxy asignado</Badge>;
}

function FingerprintBadge({ readiness }) {
  if (!readiness?.hasRuntimeSnapshot) {
    return <Badge tone="slate">Sin snapshot</Badge>;
  }
  if (readiness.fingerprintStatus === 'match') {
    return <Badge tone="emerald">Fingerprint OK</Badge>;
  }
  if (readiness.fingerprintStatus === 'mismatch') {
    return <Badge tone="red">Fingerprint mismatch</Badge>;
  }
  return <Badge tone="amber">Fingerprint revisar</Badge>;
}

function BinaryChoice({ value, onChange }) {
  return (
    <div className="inline-flex rounded-2xl border border-slate-200 bg-slate-50 p-1">
      {[
      { id: 'no', label: 'No' },
      { id: 'yes', label: 'Si' },
      ].map((option) => {
        const active = value === option.id;

        return (
          <button
            className={`rounded-[1rem] px-4 py-2 text-sm font-semibold transition ${
              active
                ? 'bg-blue-600 text-white shadow-lg shadow-blue-200'
                : 'text-slate-600 hover:text-slate-950'
            }`}
            key={option.id}
            onClick={() => onChange(option.id)}
            type="button"
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

function ImportSummary({ result }) {
  if (!result) {
    return null;
  }

  return (
    <div className="space-y-3">
      <NoticeBanner tone="emerald">
        Processed {result.totalRows} rows. Created {result.createdCount}, updated {result.updatedCount},
        skipped {result.skippedCount}, invalid {result.invalidCount}.
      </NoticeBanner>

      {result.invalidRows.length ? (
        <div className="rounded-2xl border border-red-100 bg-red-50 px-4 py-3 text-sm text-red-800">
          {result.invalidRows.slice(0, 4).map((item) => (
            <p key={`invalid-${item.rowNumber}-${item.reason}`}>
              Row {item.rowNumber}: {item.reason}
            </p>
          ))}
          {result.invalidRows.length > 4 ? (
            <p>And {result.invalidRows.length - 4} more invalid rows.</p>
          ) : null}
        </div>
      ) : null}

      {result.skipped.length ? (
        <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700">
          {result.skipped.slice(0, 4).map((item) => (
            <p key={`skipped-${item.rowNumber}-${item.reason}`}>
              Row {item.rowNumber}: {item.reason}
            </p>
          ))}
          {result.skipped.length > 4 ? <p>And {result.skipped.length - 4} more skipped rows.</p> : null}
        </div>
      ) : null}
    </div>
  );
}

export default function AccountsPage() {
  const { user } = useAuth();
  const csvInputRef = useRef(null);
  const agentStatusRef = useRef('checking');
  const agentPollInFlightRef = useRef(false);
  const [accounts, setAccounts] = useState([]);
  const [proxies, setProxies] = useState([]);
  const [selectedAccountIds, setSelectedAccountIds] = useState([]);
  const [accountForm, setAccountForm] = useState(EMPTY_ACCOUNT_FORM);
  const [editingAccountId, setEditingAccountId] = useState(null);
  const [loading, setLoading] = useState(true);
  const [pageError, setPageError] = useState('');
  const [accountNotice, setAccountNotice] = useState('');
  const [tableNotice, setTableNotice] = useState('');
  const [accountFormError, setAccountFormError] = useState('');
  const [csvImportError, setCsvImportError] = useState('');
  const [csvImportResult, setCsvImportResult] = useState(null);
  const [csvFile, setCsvFile] = useState(null);
  const [csvInputKey, setCsvInputKey] = useState(0);
  const [isSavingAccount, setIsSavingAccount] = useState(false);
  const [isImportingAccounts, setIsImportingAccounts] = useState(false);
  const [deletingAccountIds, setDeletingAccountIds] = useState([]);
  const [togglingAccountId, setTogglingAccountId] = useState(null);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isCheckingReadiness, setIsCheckingReadiness] = useState(false);
  const [isStartingLogin, setIsStartingLogin] = useState(false);
  const [isStartingLoginAll, setIsStartingLoginAll] = useState(false);
  const [openingAccountId, setOpeningAccountId] = useState(null);
  const [isCheckingAgent, setIsCheckingAgent] = useState(false);
  const [agentState, setAgentState] = useState({
    status: 'checking',
    message: 'Trying to reach the local agent from this browser.',
  });

  const agentOffline = agentState.status !== 'connected';

  const proxyById = useMemo(
    () => new Map(proxies.map((proxy) => [String(proxy.id), proxy])),
    [proxies]
  );

  const editingAccount = useMemo(
    () => accounts.find((account) => String(account.id) === String(editingAccountId)) || null,
    [accounts, editingAccountId]
  );
  const deletingAccountIdSet = useMemo(
    () => new Set(deletingAccountIds.map((accountId) => String(accountId))),
    [deletingAccountIds]
  );
  const isDeletingAccounts = deletingAccountIds.length > 0;

  const selectedCount = selectedAccountIds.length;
  const allAccountsSelected = Boolean(accounts.length) && selectedCount === accounts.length;
  const selectedVisibleCount = accounts.filter((account) =>
    selectedAccountIds.includes(String(account.id))
  ).length;

  const accountsWithProxyCount = useMemo(
    () => accounts.filter((account) => Boolean(account.assignedProxyId)).length,
    [accounts]
  );

  const activeAccountsCount = useMemo(
    () => accounts.filter((account) => account.isActive !== false).length,
    [accounts]
  );

  const connectedCount = useMemo(
    () => accounts.filter((account) => account.loginStatus === 'connected').length,
    [accounts]
  );

  const disconnectedCount = useMemo(
    () => accounts.filter((account) => account.loginStatus === 'disconnected').length,
    [accounts]
  );

  const challengeCount = useMemo(
    () => accounts.filter((account) => account.loginStatus === 'challenge').length,
    [accounts]
  );

  useEffect(() => {
    agentStatusRef.current = agentState.status;
  }, [agentState.status]);

  async function loadWorkspaceRecords() {
    const [accountRows, proxyRows] = await Promise.all([
      listAccounts(user.id, { includeInactive: true }),
      listProxies(user.id),
    ]);

    setAccounts(accountRows);
    setProxies(sortProxies(proxyRows));
    setSelectedAccountIds((current) => {
      const validIds = new Set(accountRows.map((account) => String(account.id)));
      return current.filter((accountId) => validIds.has(String(accountId)));
    });
  }

  async function refreshAccountStatuses(targetIds = []) {
    const payload = await fetchAccountStatuses(targetIds, {
      ownerId: user?.id,
      email: user?.email,
    });
    setAccounts((current) => mergeAccountStatuses(current, payload.accounts));
    return payload;
  }

  async function refreshAgentConnection({ hydrateOnReconnect = false, silent = false } = {}) {
    if (!silent) {
      setIsCheckingAgent(true);
    }
    const previousStatus = agentStatusRef.current;

    try {
      const payload = await checkLocalAgentStatus({
        ownerId: user?.id,
        email: user?.email,
      });
      const isReady = payload?.ready !== false;
      const nextStatus = isReady ? 'connected' : 'booting';
      setAgentState({
        status: nextStatus,
        message:
          payload?.message ||
          (isReady
            ? 'Local agent online. Account secrets and proxy credentials are staying on this machine.'
            : 'El agente local ya respondió y está terminando de arrancar. El panel se conectará solo en unos segundos.'),
      });

      if (hydrateOnReconnect && previousStatus !== 'connected' && isReady) {
        await loadWorkspaceRecords();
        await refreshAccountStatuses().catch(() => null);
      }

      return isReady;
    } catch (error) {
      setAgentState({
        status: 'offline',
        message: formatServiceError(
          error,
          'The local agent is offline. Start it on this machine to manage accounts.'
        ),
      });
      return false;
    } finally {
      if (!silent) {
        setIsCheckingAgent(false);
      }
    }
  }

  async function initializePage() {
    if (!user?.id) {
      setAccounts([]);
      setProxies([]);
      setSelectedAccountIds([]);
      setLoading(false);
      return;
    }

    setLoading(true);
    setPageError('');

    try {
      await Promise.all([loadWorkspaceRecords(), refreshAgentConnection()]);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo cargar la sección de cuentas en este momento.'));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    initializePage();
  }, [user?.id]);

  useEffect(() => {
    if (!user?.id) {
      return undefined;
    }

    let cancelled = false;

    async function pollAgent() {
      if (cancelled || agentPollInFlightRef.current) {
        return;
      }

      agentPollInFlightRef.current = true;
      try {
        await refreshAgentConnection({ hydrateOnReconnect: true, silent: true });
      } finally {
        agentPollInFlightRef.current = false;
      }
    }

    pollAgent();
    const intervalId = window.setInterval(
      pollAgent,
      agentState.status === 'connected' ? 15000 : 1500
    );

    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
    };
  }, [agentState.status, user?.id]);

  useEffect(() => {
    if (agentOffline) {
      return undefined;
    }

    const hasActiveJobs = accounts.some((account) => {
      if (deletingAccountIdSet.has(String(account.id))) {
        return false;
      }
      const jobState = account.loginJobState || 'idle';
      return jobState === 'queued' || jobState === 'running';
    });

    if (!hasActiveJobs) {
      return undefined;
    }

    const intervalId = window.setInterval(() => {
      refreshAccountStatuses().catch((error) => {
        setAgentState({
          status: 'offline',
          message: formatServiceError(
            error,
            'El agente local dejó de responder mientras se actualizaba el estado de las cuentas.'
          ),
        });
        setPageError('El agente local dejó de responder mientras se actualizaba el estado de las cuentas.');
      });
    }, 2000);

    return () => window.clearInterval(intervalId);
  }, [accounts, agentOffline, deletingAccountIdSet]);

  function removeAccountsFromView(accountIds) {
    const deletedIdSet = new Set((accountIds || []).map((accountId) => String(accountId)));
    if (!deletedIdSet.size) {
      return;
    }

    setAccounts((current) => current.filter((row) => !deletedIdSet.has(String(row.id))));
    setSelectedAccountIds((current) =>
      current.filter((accountId) => !deletedIdSet.has(String(accountId)))
    );

    if (editingAccountId && deletedIdSet.has(String(editingAccountId))) {
      resetAccountForm();
    }
  }

  function buildBulkDeleteFailureMessage(failures) {
    return (failures || [])
      .map((failure) => {
        const account = accounts.find((row) => String(row.id) === String(failure.id));
        const label = account ? formatUsername(account.username) : `Cuenta ${failure.id}`;
        return `${label}: ${failure.error || 'No se pudo eliminar.'}`;
      })
      .join(' | ');
  }

  function resetAccountForm() {
    setEditingAccountId(null);
    setAccountForm(EMPTY_ACCOUNT_FORM);
    setAccountFormError('');
  }

  function handleAccountFieldChange(event) {
    const { name, value } = event.target;
    setAccountForm((current) => ({ ...current, [name]: value }));
  }

  function handleProxyToggle(nextValue) {
    if (nextValue === 'no') {
      setAccountForm((current) => ({
        ...current,
        addProxy: 'no',
        proxyIp: '',
        proxyPort: '',
        proxyUsername: '',
        proxyPassword: '',
      }));
      return;
    }

    setAccountForm((current) => ({ ...current, addProxy: 'yes' }));
  }

  function handleEditAccount(account) {
    const assignedProxy = account.assignedProxyId
      ? proxyById.get(String(account.assignedProxyId))
      : null;

    setEditingAccountId(account.id);
    setAccountForm({
      username: account.username,
      password: '',
      secretTotp: '',
      addProxy: assignedProxy ? 'yes' : 'no',
      proxyIp: assignedProxy?.host || '',
      proxyPort: assignedProxy?.port ? String(assignedProxy.port) : '',
      proxyUsername: assignedProxy?.username || '',
      proxyPassword: '',
    });
    setAccountFormError('');
    setAccountNotice('');
    setTableNotice('');
  }

  function toggleSelectedAccount(accountId) {
    const normalizedId = String(accountId);
    if (deletingAccountIdSet.has(normalizedId)) {
      return;
    }

    setSelectedAccountIds((current) =>
      current.includes(normalizedId)
        ? current.filter((id) => id !== normalizedId)
        : [...current, normalizedId]
    );
  }

  function handleSelectAction() {
    if (!accounts.length || isDeletingAccounts) {
      return;
    }

    if (allAccountsSelected) {
      setSelectedAccountIds([]);
      return;
    }

    setSelectedAccountIds(accounts.map((account) => String(account.id)));
  }

  async function handleRefresh() {
    setIsRefreshing(true);
    setPageError('');
    setTableNotice('');

    try {
      await Promise.all([loadWorkspaceRecords(), refreshAgentConnection()]);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudieron actualizar las cuentas en este momento.'));
    } finally {
      setIsRefreshing(false);
    }
  }

  async function handleCheckReadiness() {
    if (!selectedAccountIds.length) {
      return;
    }

    setIsCheckingReadiness(true);
    setPageError('');
    setTableNotice('');

    try {
      const payload = await checkSelectedAccountReadiness(selectedAccountIds, {
        ownerId: user?.id,
        email: user?.email,
      });
      setAccounts((current) =>
        payload.accounts.reduce((rows, nextAccount) => upsertAccountIntoList(rows, nextAccount), current)
      );
      setTableNotice(payload.message || 'Readiness verificada correctamente.');
    } catch (error) {
      setPageError(
        formatServiceError(error, 'No se pudo verificar el readiness de las cuentas seleccionadas.')
      );
    } finally {
      setIsCheckingReadiness(false);
    }
  }

  async function ensureProxyRecord({
    host,
    port,
    username,
    password,
    pool,
    preferredProxyId = null,
  }) {
    const normalizedHost = normalizeProxyHost(host);
    const normalizedUsername = username.trim();
    const numericPort = Number(port);
    let matchingProxy = null;

    if (preferredProxyId) {
      const preferred = pool.find((proxy) => String(proxy.id) === String(preferredProxyId));

      if (
        preferred &&
        buildProxyMatchKey(preferred) ===
          buildProxyMatchKey({
            host: normalizedHost,
            port: numericPort,
            username: normalizedUsername,
          })
      ) {
        matchingProxy = preferred;
      }
    }

    if (!matchingProxy) {
      matchingProxy =
        pool.find(
          (proxy) =>
            buildProxyMatchKey(proxy) ===
            buildProxyMatchKey({
              host: normalizedHost,
              port: numericPort,
              username: normalizedUsername,
            })
        ) || null;
    }

    const savedProxy = matchingProxy
      ? await saveProxy(user.id, {
          id: matchingProxy.id,
          host: normalizedHost,
          port: numericPort,
          username: normalizedUsername,
          password,
        })
      : await saveProxy(user.id, {
          host: normalizedHost,
          port: numericPort,
          username: normalizedUsername,
          password,
        });

    return {
      proxyId: savedProxy.id,
      nextPool: upsertProxyIntoList(pool, savedProxy),
    };
  }

  async function handleSaveAccount(event) {
    event.preventDefault();
    setAccountFormError('');
    setAccountNotice('');
    setCsvImportError('');
    setPageError('');
    setTableNotice('');

    const username = normalizeUsername(accountForm.username);
    const password = accountForm.password;
    const secretTotp = accountForm.secretTotp.trim();

    if (!username) {
      setAccountFormError('El usuario es obligatorio.');
      return;
    }

    if (!editingAccountId && !password) {
      setAccountFormError('La contraseña es obligatoria al crear una cuenta.');
      return;
    }

    if (editingAccountId && !editingAccount?.password && !password) {
      setAccountFormError('This account does not currently have a password configured.');
      return;
    }

    setIsSavingAccount(true);

    try {
      let assignedProxyId = null;
      let nextProxies = proxies;
      let inlineProxy = null;

      if (accountForm.addProxy === 'yes') {
        const proxyIp = normalizeProxyHost(accountForm.proxyIp);
        const proxyUsername = accountForm.proxyUsername.trim();
        const proxyPassword = accountForm.proxyPassword;
        const proxyPort = Number(accountForm.proxyPort);

        if (!proxyIp) {
          setAccountFormError('Proxy IP is required when proxy support is enabled.');
          return;
        }

        if (!Number.isInteger(proxyPort) || proxyPort < 1 || proxyPort > 65535) {
          setAccountFormError('Proxy port must be a whole number between 1 and 65535.');
          return;
        }

        if (editingAccountId) {
          const resolvedProxy = await ensureProxyRecord({
            host: proxyIp,
            port: proxyPort,
            username: proxyUsername,
            password: proxyPassword,
            pool: nextProxies,
            preferredProxyId: editingAccount?.assignedProxyId || null,
          });

          assignedProxyId = resolvedProxy.proxyId;
          nextProxies = resolvedProxy.nextPool;
        } else {
          inlineProxy = {
            host: proxyIp,
            port: proxyPort,
            username: proxyUsername,
            password: proxyPassword,
          };
        }
      }

      const savedAccount = await saveAccount(user.id, {
        id: editingAccountId,
        username,
        password,
        secretTotp,
        assignedProxyId,
        proxy: inlineProxy,
        isActive: editingAccount?.isActive,
      });

      setProxies(nextProxies);
      setAccounts((current) => upsertAccountIntoList(current, savedAccount));
      setAccountNotice(editingAccountId ? 'Cuenta actualizada.' : 'Cuenta creada.');
      resetAccountForm();
      await loadWorkspaceRecords();
    } catch (error) {
      setAccountFormError(formatServiceError(error, 'No se pudo guardar la cuenta.'));
    } finally {
      setIsSavingAccount(false);
    }
  }

  async function handleDeleteAccount(account) {
    const confirmed = window.confirm(`Eliminar ${formatUsername(account.username)} del workspace?`);

    if (!confirmed) {
      return;
    }

    setDeletingAccountIds([String(account.id)]);
    setPageError('');
    setAccountNotice('');
    setTableNotice('');

    try {
      await deleteLocalAccount(account.id, { ownerId: user?.id, email: user?.email });
      removeAccountsFromView([account.id]);
      setTableNotice(`${formatUsername(account.username)} fue eliminada.`);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo eliminar esa cuenta.'));
    } finally {
      setDeletingAccountIds([]);
    }
  }

  async function handleDeleteSelectedAccounts() {
    if (!selectedAccountIds.length) {
      return;
    }

    const selectedAccounts = accounts.filter((account) =>
      selectedAccountIds.includes(String(account.id))
    );
    const confirmed = window.confirm(
      `Eliminar ${selectedAccounts.length} cuenta${selectedAccounts.length === 1 ? '' : 's'} seleccionada${selectedAccounts.length === 1 ? '' : 's'} del workspace? Esta accion no se puede deshacer.`
    );

    if (!confirmed) {
      return;
    }

    const targetIds = selectedAccounts.map((account) => String(account.id));
    if (!targetIds.length) {
      return;
    }
    setDeletingAccountIds(targetIds);
    setPageError('');
    setAccountNotice('');
    setTableNotice('');

    try {
      const result = await deleteLocalAccounts(targetIds, { ownerId: user?.id, email: user?.email });
      const deletedIds = Array.isArray(result?.deletedIds) ? result.deletedIds : [];
      const deletedCount = deletedIds.length;
      const failureMessage = buildBulkDeleteFailureMessage(result?.failures || []);

      removeAccountsFromView(deletedIds);

      if (failureMessage) {
        setPageError(failureMessage);
      }

      if (deletedCount) {
        setTableNotice(
          failureMessage
            ? `${deletedCount} cuenta${deletedCount === 1 ? '' : 's'} eliminada${deletedCount === 1 ? '' : 's'}.`
            : result.message ||
                `${deletedCount} cuenta${deletedCount === 1 ? '' : 's'} eliminada${deletedCount === 1 ? '' : 's'}.`
        );
        return;
      }

      if (!failureMessage) {
        setPageError('No se pudo eliminar ninguna de las cuentas seleccionadas.');
      }
    } catch (error) {
      setPageError(
        formatServiceError(error, 'No se pudieron eliminar las cuentas seleccionadas.')
      );
    } finally {
      setDeletingAccountIds([]);
    }
  }

  async function handleToggleAccountActive(account) {
    setTogglingAccountId(account.id);
    setPageError('');
    setAccountNotice('');
    setTableNotice('');

    try {
      const nextIsActive = account.isActive === false;
      const savedAccount = await setAccountActiveState(user.id, account.id, nextIsActive);

      setAccounts((current) => upsertAccountIntoList(current, savedAccount));
      if (!nextIsActive) {
        setSelectedAccountIds((current) =>
          current.filter((accountId) => String(accountId) !== String(account.id))
        );
      }

      setTableNotice(
        nextIsActive
          ? `${formatUsername(account.username)} vuelve a estar activa para campanas y warmup.`
          : `${formatUsername(account.username)} fue desactivada. La sesion se conserva, pero no se usara en campanas ni warmup.`
      );
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo actualizar el estado de esa cuenta.'));
    } finally {
      setTogglingAccountId(null);
    }
  }

  async function handleStartLogin() {
    setTableNotice('');
    setPageError('');

    if (agentOffline) {
      setPageError('Inicia el agente local antes de ejecutar conexiones de cuentas.');
      return;
    }

    if (!selectedAccountIds.length) {
      setTableNotice('Selecciona al menos una cuenta antes de usar Conectar seleccionadas.');
      return;
    }

    setIsStartingLogin(true);

    try {
      const result = await startAccountLogin({
        accountIds: selectedAccountIds,
        ownerId: user?.id,
        email: user?.email,
      });
      const updatedAccounts = Array.isArray(result?.accounts) ? result.accounts : [];
      setAccounts((current) => {
        let nextRows = current;
        updatedAccounts.forEach((account) => {
          nextRows = upsertAccountIntoList(nextRows, account);
        });
        return nextRows;
      });

      const queuedCount = Number(result?.requestedCount || updatedAccounts.length || selectedAccountIds.length);
      setTableNotice(
        queuedCount
          ? `Se inició el login local para ${queuedCount} cuenta${queuedCount === 1 ? '' : 's'} seleccionada${queuedCount === 1 ? '' : 's'}.`
          : 'Las cuentas seleccionadas ya están en cola o ejecutándose localmente.'
      );
      await refreshAccountStatuses(selectedAccountIds);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo iniciar la conexion local para esas cuentas.'));
    } finally {
      setIsStartingLogin(false);
    }
  }

  async function handleStartLoginAll() {
    setTableNotice('');
    setPageError('');

    if (agentOffline) {
      setPageError('Inicia el agente local antes de ejecutar conexiones de cuentas.');
      return;
    }

    if (!accounts.length) {
      setTableNotice('Agrega al menos una cuenta local antes de usar Conectar todo.');
      return;
    }

    setIsStartingLoginAll(true);

    try {
      const result = await startAllAccountLogins({
        ownerId: user?.id,
        email: user?.email,
      });
      const updatedAccounts = Array.isArray(result?.accounts) ? result.accounts : [];

      setAccounts((current) => {
        let nextRows = current;
        updatedAccounts.forEach((account) => {
          nextRows = upsertAccountIntoList(nextRows, account);
        });
        return nextRows;
      });

      const queuedCount = Number(result?.requestedCount || updatedAccounts.length || accounts.length);
      setTableNotice(
        queuedCount
          ? `Se inició el login local para ${queuedCount} cuenta${queuedCount === 1 ? '' : 's'}.`
          : 'Todas las cuentas ya están en cola o ejecutándose localmente.'
      );
      await refreshAccountStatuses(updatedAccounts.map((account) => account.id));
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo iniciar Conectar todo.'));
    } finally {
      setIsStartingLoginAll(false);
    }
  }

  async function handleOpenAccount(account) {
    setTableNotice('');
    setPageError('');

    if (agentOffline) {
      setPageError('Inicia el agente local antes de abrir una sesión local del navegador.');
      return;
    }

    setOpeningAccountId(account.id);

    try {
      const result = await openLocalAccount(account.id, {
        ownerId: user?.id,
        email: user?.email,
      });
      if (result?.account) {
        setAccounts((current) => upsertAccountIntoList(current, result.account));
      }
      setTableNotice(
        result?.message
          ? `${formatUsername(account.username)}: ${result.message}.`
          : `${formatUsername(account.username)} abierta localmente.`
      );
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo abrir esa sesión local.'));
      await refreshAccountStatuses([account.id]);
    } finally {
      setOpeningAccountId(null);
    }
  }

  async function handleAccountImport() {
    setCsvImportError('');
    setCsvImportResult(null);
    setAccountNotice('');
    setPageError('');
    setTableNotice('');

    if (!csvFile) {
      setCsvImportError('Selecciona un archivo CSV primero.');
      return;
    }

    setIsImportingAccounts(true);

    try {
      const parsed = parseCsvDocument(await csvFile.text());
      const headerError = validateAccountCsvHeaders(parsed.headers);

      if (headerError) {
        setCsvImportError(headerError);
        return;
      }

      const summary = await importAccounts(
        user.id,
        parsed.rows.map((row) => ({
          rowNumber: row.rowNumber,
          username: getCsvField(row, 'username'),
          password: getCsvField(row, 'password'),
          secretTotp: getCsvField(row, 'secret_totp'),
          host: normalizeProxyHost(getCsvField(row, 'ip')),
          port: getCsvField(row, 'port'),
          proxyUsername: getCsvField(row, 'proxy_username'),
          proxyPassword: getCsvField(row, 'proxy_password'),
          proxyProtocol: getCsvField(row, 'proxy_protocol') || getCsvField(row, 'protocol'),
        }))
      );

      setCsvImportResult(summary);
      setCsvFile(null);
      setCsvInputKey((current) => current + 1);
      await loadWorkspaceRecords();

      if (summary.createdCount || summary.updatedCount) {
        setAccountNotice('La importación CSV terminó.');
      }
    } catch (error) {
      setCsvImportError(formatServiceError(error, 'No se pudo importar el archivo CSV.'));
    } finally {
      setIsImportingAccounts(false);
    }
  }

  const proxyPreview =
    accountForm.addProxy === 'yes'
      ? buildProxyConnectionString({
          host: accountForm.proxyIp,
          port: accountForm.proxyPort,
          username: accountForm.proxyUsername,
          password: accountForm.proxyPassword,
        })
      : '';

  return (
    <div className="space-y-6">
      {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}
      {agentState.status !== 'connected' ? (
        <NoticeBanner tone={agentState.status === 'offline' ? 'amber' : 'blue'}>
          {agentState.message}
        </NoticeBanner>
      ) : null}

      <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-5">
        <StatCard
          label="Cuentas activas"
          tone="blue"
          value={loading ? '...' : `${activeAccountsCount} cuentas activas`}
        />
        <StatCard
          label="Con proxy"
          tone="slate"
          value={loading ? '...' : String(accountsWithProxyCount)}
        />
        <StatCard
          label="Conectadas"
          tone="emerald"
          value={loading ? '...' : String(connectedCount)}
        />
        <StatCard
          label="Desconectadas"
          tone="red"
          value={loading ? '...' : String(disconnectedCount)}
        />
        <StatCard
          label="Challenge"
          tone="amber"
          value={loading ? '...' : String(challengeCount)}
        />
      </div>

      <div className="grid gap-6 xl:grid-cols-[1fr_1fr]">
        <SectionCard title={editingAccountId ? 'Editar cuenta' : 'Cuenta manual'}>
          <form className="space-y-4" onSubmit={handleSaveAccount}>
            {accountNotice ? <NoticeBanner tone="emerald">{accountNotice}</NoticeBanner> : null}
            {accountFormError ? <NoticeBanner tone="red">{accountFormError}</NoticeBanner> : null}

            <div className="grid gap-4 md:grid-cols-2">
              <FormField label="Usuario">
                <input
                  className="input-field"
                  name="username"
                  onChange={handleAccountFieldChange}
                  placeholder="@usuario"
                  value={accountForm.username}
                />
              </FormField>

              <FormField label="Contraseña">
                <input
                  autoComplete="new-password"
                  className="input-field"
                  name="password"
                  onChange={handleAccountFieldChange}
                  placeholder="Contraseña"
                  type="password"
                  value={accountForm.password}
                />
              </FormField>
            </div>

            <FormField label="Código 2FA">
              <input
                className="input-field"
                name="secretTotp"
                onChange={handleAccountFieldChange}
                placeholder="JBSWY3DPEHPK3PXP"
                value={accountForm.secretTotp}
              />
            </FormField>

            <div className="rounded-3xl border border-slate-200 bg-slate-50 px-4 py-4">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <p className="text-sm font-semibold text-slate-950">¿Agregar proxy?</p>
                </div>
                <BinaryChoice onChange={handleProxyToggle} value={accountForm.addProxy} />
              </div>

              {accountForm.addProxy === 'yes' ? (
                <div className="mt-4 space-y-4">
                  <div className="grid gap-4 md:grid-cols-2">
                    <FormField label="IP">
                      <input
                        className="input-field"
                        name="proxyIp"
                        onChange={handleAccountFieldChange}
                        placeholder="192.168.0.10"
                        value={accountForm.proxyIp}
                      />
                    </FormField>

                    <FormField label="Puerto">
                      <input
                        className="input-field"
                        inputMode="numeric"
                        name="proxyPort"
                        onChange={handleAccountFieldChange}
                        placeholder="8000"
                        value={accountForm.proxyPort}
                      />
                    </FormField>
                  </div>

                  <div className="grid gap-4 md:grid-cols-2">
                    <FormField label="Usuario">
                      <input
                        className="input-field"
                        name="proxyUsername"
                        onChange={handleAccountFieldChange}
                        placeholder="proxy-user"
                        value={accountForm.proxyUsername}
                      />
                    </FormField>

                    <FormField label="Contraseña">
                      <input
                        autoComplete="new-password"
                        className="input-field"
                        name="proxyPassword"
                        onChange={handleAccountFieldChange}
                        placeholder="proxy-password"
                        type="password"
                        value={accountForm.proxyPassword}
                      />
                    </FormField>
                  </div>

                  <div className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-600">
                    <p className="font-semibold text-slate-950">Proxy interno</p>
                    <p className="mt-1 break-all font-mono text-xs text-slate-600">
                      {proxyPreview || 'Completa IP y puerto para ver la URL interna del proxy.'}
                    </p>
                  </div>
                </div>
              ) : null}
            </div>

            <div className="flex flex-wrap gap-3">
              <button className="btn-primary" disabled={isSavingAccount} type="submit">
                {isSavingAccount
                  ? editingAccountId
                    ? 'Guardando...'
                    : 'Creando...'
                  : editingAccountId
                    ? 'Guardar cuenta'
                    : 'Crear cuenta'}
              </button>

              {editingAccountId ? (
                <button className="btn-secondary" onClick={resetAccountForm} type="button">
                  Cancelar edicion
                </button>
              ) : null}
            </div>
          </form>
        </SectionCard>

        <SectionCard title="Importar CSV">
          <div className="space-y-4">
            {csvImportError ? <NoticeBanner tone="red">{csvImportError}</NoticeBanner> : null}
            <ImportSummary result={csvImportResult} />

            <div className="rounded-3xl border border-slate-200 bg-slate-50 px-4 py-4 text-sm text-slate-700">
              <p className="font-semibold text-slate-950">Formato CSV esperado</p>
              <div className="mt-3 rounded-2xl border border-white/80 bg-white px-3 py-3 font-mono text-xs text-slate-600">
                username,password,secret_totp,ip,port,proxy_username,proxy_password,proxy_protocol
              </div>
            </div>

            <input
              accept=".csv,text/csv"
              className="hidden"
              key={csvInputKey}
              onChange={(event) => setCsvFile(event.target.files?.[0] || null)}
              ref={csvInputRef}
              type="file"
            />

            <div className="flex flex-wrap gap-3">
              <button
                className="btn-secondary"
                disabled={isImportingAccounts}
                onClick={() => csvInputRef.current?.click()}
                type="button"
              >
                Seleccionar
              </button>

              <button
                className="btn-primary"
                disabled={isImportingAccounts || !csvFile}
                onClick={handleAccountImport}
                type="button"
              >
                {isImportingAccounts ? 'Importando...' : 'Importar'}
              </button>
            </div>

            <div className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-600">
              <p className="font-semibold text-slate-950">Archivo seleccionado</p>
              <p className="mt-1">{csvFile ? csvFile.name : 'Ningún archivo seleccionado'}</p>
            </div>
          </div>
        </SectionCard>
      </div>

      <SectionCard
        action={
          <div className="flex flex-wrap gap-3">
            <button
              className="btn-secondary"
              disabled={isRefreshing || isDeletingAccounts}
              onClick={handleRefresh}
              type="button"
            >
              {isRefreshing || isCheckingAgent ? 'Actualizando...' : 'Actualizar'}
            </button>
            <button
              className="btn-secondary"
              disabled={!accounts.length || agentOffline || isDeletingAccounts}
              onClick={handleSelectAction}
              type="button"
            >
              Seleccionar
            </button>
            <button
              className="btn-secondary"
              disabled={
                !accounts.length ||
                isStartingLoginAll ||
                isStartingLogin ||
                agentOffline ||
                isDeletingAccounts
              }
              onClick={handleStartLoginAll}
              type="button"
            >
              {isStartingLoginAll ? 'Iniciando...' : 'Conectar todo'}
            </button>
            <button
              className="btn-secondary text-red-700 hover:text-red-800"
              disabled={!accounts.length || !selectedCount || agentOffline || isDeletingAccounts}
              onClick={handleDeleteSelectedAccounts}
              type="button"
            >
              {isDeletingAccounts && deletingAccountIds.length > 1
                ? 'Eliminando seleccionadas...'
                : 'Eliminar seleccionadas'}
            </button>
            <button
              className="btn-secondary"
              disabled={
                !accounts.length ||
                !selectedCount ||
                isCheckingReadiness ||
                isStartingLogin ||
                isStartingLoginAll ||
                agentOffline ||
                isDeletingAccounts
              }
              onClick={handleCheckReadiness}
              type="button"
            >
              {isCheckingReadiness ? 'Verificando...' : 'Check readiness'}
            </button>
            <button
              className="btn-primary"
              disabled={
                !accounts.length ||
                isStartingLogin ||
                isStartingLoginAll ||
                agentOffline ||
                isDeletingAccounts
              }
              onClick={handleStartLogin}
              type="button"
            >
              {isStartingLogin ? 'Iniciando...' : 'Conectar seleccionadas'}
            </button>
          </div>
        }
        title="Tabla de cuentas"
      >
        <div className="space-y-4">
          {tableNotice ? <NoticeBanner tone="blue">{tableNotice}</NoticeBanner> : null}

          <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700">
            {selectedCount
              ? `${selectedVisibleCount} cuenta${selectedVisibleCount === 1 ? '' : 's'} seleccionada${selectedVisibleCount === 1 ? '' : 's'} en la vista actual.`
              : 'Ninguna cuenta seleccionada'}
          </div>

          {loading ? (
            <div className="rounded-3xl border border-slate-200 bg-slate-50 px-6 py-10 text-center text-sm text-slate-600">
              Cargando cuentas locales...
            </div>
          ) : accounts.length ? (
            <div className="overflow-x-auto">
              <table className="min-w-full text-left text-sm">
                <thead className="border-b border-slate-200 text-slate-500">
                  <tr>
                    <th className="pb-4 pr-4">
                      <input
                        checked={allAccountsSelected}
                        className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                        disabled={isDeletingAccounts}
                        onChange={handleSelectAction}
                        type="checkbox"
                      />
                    </th>
                    <th className="pb-4 pr-4 font-semibold">Usuario</th>
                    <th className="pb-4 pr-4 font-semibold">Estado</th>
                    <th className="pb-4 pr-4 font-semibold">Proxy</th>
                    <th className="pb-4 pr-4 font-semibold">Último intento</th>
                    <th className="pb-4 font-semibold">Acciones</th>
                  </tr>
                </thead>

                <tbody className="divide-y divide-slate-100">
                  {accounts.map((account, accountIndex) => {
                    const selected = selectedAccountIds.includes(String(account.id));
                    const deleting = deletingAccountIdSet.has(String(account.id));
                    const assignedProxy = account.assignedProxyId
                      ? proxyById.get(String(account.assignedProxyId))
                      : null;
                    const proxyLabel =
                      account.assignedProxyLabel ||
                      assignedProxy?.label ||
                      (assignedProxy ? buildProxyLabel(assignedProxy) : '');
                    const displayStatus = getDisplayStatus(account);

                    return (
                      <tr
                        className={
                          selected
                            ? 'bg-blue-50/70'
                            : account.isActive === false
                              ? 'bg-slate-50/70'
                              : 'bg-white'
                        }
                        key={account.id}
                      >
                        <td className="py-4 pr-4 align-top">
                          <input
                            checked={selected}
                            className="mt-1 h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                            disabled={deleting || isDeletingAccounts}
                            onChange={() => toggleSelectedAccount(account.id)}
                            type="checkbox"
                          />
                        </td>

                        <td className="py-4 pr-4 align-top">
                          <div>
                            <p className="font-semibold text-slate-950">
                              #{accountIndex + 1} {formatUsername(account.username)}
                            </p>
                            <p className="mt-1 text-xs text-slate-500">
                              Perfil {account.profileKey || account.normalizedUsername || account.username}
                            </p>
                          </div>
                        </td>

                        <td className="py-4 pr-4 align-top">
                          <div className="space-y-2">
                            <StatusBadge status={displayStatus} />
                            <ReadinessBadge readiness={account.readiness} />
                            <ActiveStateBadge isActive={account.isActive} />
                            <div className="flex max-w-[18rem] flex-wrap gap-2">
                              <ProfileBadge account={account} />
                              <Badge tone={account.cookiesFileExists || account.readiness?.hasSessionCookies ? 'emerald' : 'slate'}>
                                Cookies {account.cookiesFileExists || account.readiness?.hasSessionCookies ? 'si' : 'no'}
                              </Badge>
                              <FingerprintBadge readiness={account.readiness} />
                            </div>
                            <p className="text-xs text-slate-500">
                              {account.isActive === false
                                ? 'No participa en campanas ni warmup.'
                                : 'Disponible para campanas y warmup.'}
                            </p>
                            <p className="text-xs text-slate-500">
                              {account.readiness?.summary || 'Sin chequeo formal de readiness todavia.'}
                            </p>
                            <p className="text-xs text-slate-500">
                              Estado del agente:{' '}
                              {STATUS_CONFIG[account.loginJobState || 'idle']?.label || 'Inactiva'}
                            </p>
                          </div>
                        </td>

                        <td className="py-4 pr-4 align-top">
                          <div className="space-y-2">
                            <ProxyBadge account={account} />
                            <p className="max-w-[16rem] break-words text-xs text-slate-500">
                              {proxyLabel || 'Sin proxy asignado.'}
                            </p>
                          </div>
                        </td>

                        <td className="py-4 pr-4 align-top text-slate-600">
                          {formatDateTime(account.lastLoginAttemptAt)}
                        </td>

                        <td className="py-4 align-top">
                          <div className="flex flex-wrap gap-3">
                            <button
                              className="table-action"
                              disabled={togglingAccountId === account.id || isDeletingAccounts}
                              onClick={() => handleToggleAccountActive(account)}
                              type="button"
                            >
                              {togglingAccountId === account.id
                                ? account.isActive === false
                                  ? 'Activando...'
                                  : 'Desactivando...'
                                : account.isActive === false
                                  ? 'Activar'
                                  : 'Desactivar'}
                            </button>
                            <button
                              className="table-action"
                              disabled={openingAccountId === account.id || agentOffline || isDeletingAccounts}
                              onClick={() => handleOpenAccount(account)}
                              type="button"
                            >
                              {openingAccountId === account.id ? 'Abriendo...' : 'Abrir'}
                            </button>
                            <button
                              className="table-action"
                              disabled={isDeletingAccounts}
                              onClick={() => handleEditAccount(account)}
                              type="button"
                            >
                              Editar
                            </button>
                            <button
                              className="table-action text-red-700 hover:text-red-800"
                              disabled={deleting}
                              onClick={() => handleDeleteAccount(account)}
                              type="button"
                            >
                              {deleting ? 'Eliminando...' : 'Eliminar'}
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState
              description="Crea una cuenta manualmente o importa un CSV para empezar."
              title="Todavía no hay cuentas"
            />
          )}
        </div>
      </SectionCard>
    </div>
  );
}
