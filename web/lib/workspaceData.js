import {
  importAccounts as importLocalAccounts,
  importLeads as importLocalLeads,
  importProxies as importLocalProxies,
  listAccounts as listLocalAccounts,
  listLeads as listLocalLeads,
  listMessageVariants as listLocalMessageVariants,
  listProxies as listLocalProxies,
  saveAccount as saveLocalAccount,
  saveLead as saveLocalLead,
  saveMessageVariant as saveLocalMessageVariant,
  saveProxy as saveLocalProxy,
  updateAccountProxyAssignment as updateLocalAccountProxyAssignment,
  deleteLead as deleteLocalLead,
  deleteLeads as deleteLocalLeads,
  deleteMessageVariant as deleteLocalMessageVariant,
  getWorkspaceSettings as getLocalWorkspaceSettings,
  saveWorkspaceSettings as saveLocalWorkspaceSettings,
  fetchLoginStatus as fetchLocalLoginStatus,
  queueAccountLoginRequests,
} from './localAgentClient';

export const ACCOUNT_STATUS_OPTIONS = [
  { value: 'connected', label: 'Connected', tone: 'emerald' },
  { value: 'challenge', label: 'Challenge', tone: 'amber' },
  { value: 'disconnected', label: 'Disconnected', tone: 'red' },
];

export const LEAD_STATUS_OPTIONS = [
  { value: 'libre', label: 'Libre', tone: 'blue' },
  { value: 'contactado', label: 'Contactado', tone: 'emerald' },
  { value: 'rechazado', label: 'Rechazado', tone: 'red' },
];

export const DEFAULT_WORKSPACE_SETTINGS = Object.freeze({
  messagesPerAccount: 25,
  minDelaySeconds: 45,
  maxDelaySeconds: 120,
  maxFailures: 3,
  simultaneousWorkers: 2,
  accountsPerWorker: 3,
});

const VALID_LEAD_STATUSES = new Set(LEAD_STATUS_OPTIONS.map((option) => option.value));

export function normalizeUsername(value = '') {
  return value.trim().replace(/^@+/, '').replace(/\s+/g, '').toLowerCase();
}

export function normalizeProxyProtocol(value = '') {
  const protocol = String(value || 'http').trim().toLowerCase().replace(/:\/\/$/, '').replace(/:$/, '');
  if (protocol === 'socks') {
    return 'socks5';
  }
  return ['http', 'https', 'socks4', 'socks5'].includes(protocol) ? protocol : 'http';
}

export function parseProxyEndpoint({ host = '', port = '', protocol = '' } = {}) {
  let normalizedHost = String(host || '').trim().toLowerCase();
  let normalizedPort = port;
  let normalizedProtocol = normalizeProxyProtocol(protocol);

  if (normalizedHost.includes('://')) {
    try {
      const parsed = new URL(normalizedHost);
      normalizedProtocol = normalizeProxyProtocol(protocol || parsed.protocol);
      normalizedHost = parsed.hostname.toLowerCase();
      if ((normalizedPort === '' || normalizedPort === null || normalizedPort === undefined) && parsed.port) {
        normalizedPort = parsed.port;
      }
    } catch {
      normalizedHost = normalizedHost.replace(/^[a-z][a-z0-9+.-]*:\/\//i, '');
    }
  }

  return {
    host: normalizedHost,
    port: normalizedPort === '' || normalizedPort === null || normalizedPort === undefined ? '' : Number(normalizedPort),
    protocol: normalizedProtocol,
  };
}

export function normalizeProxyHost(value = '') {
  return parseProxyEndpoint({ host: value }).host;
}

export function formatUsername(value = '') {
  const normalized = normalizeUsername(value);
  return normalized ? `@${normalized}` : '';
}

export function formatProxyLabel(proxy) {
  if (!proxy) {
    return 'No proxy';
  }
  const base = `${proxy.host}:${proxy.port}`;
  return proxy.username ? `${base} (${proxy.username})` : base;
}

export function formatServiceError(error, fallbackMessage) {
  if (typeof error?.message === 'string' && error.message.trim()) {
    return error.message;
  }
  return fallbackMessage;
}

export function formatDateTime(value) {
  if (!value) {
    return 'Never';
  }

  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  }).format(new Date(value));
}

function sanitizeLeadStatus(value) {
  if (value === 'free') {
    return 'libre';
  }
  if (value === 'contacted') {
    return 'contactado';
  }
  if (value === 'rejected') {
    return 'rechazado';
  }
  return VALID_LEAD_STATUSES.has(value) ? value : 'libre';
}

function ownerOptions(ownerId) {
  return { ownerId };
}

export function getSimultaneousWorkers(settings) {
  const value = Number(settings?.simultaneousWorkers);
  return Number.isInteger(value) && value > 0 ? value : DEFAULT_WORKSPACE_SETTINGS.simultaneousWorkers;
}

export function getAccountsPerWorker(settings) {
  const value = Number(settings?.accountsPerWorker);
  return Number.isInteger(value) && value > 0 ? value : DEFAULT_WORKSPACE_SETTINGS.accountsPerWorker;
}

export async function listAccounts(ownerId, options = {}) {
  return listLocalAccounts({ ...ownerOptions(ownerId), ...options });
}

export async function saveAccount(ownerId, values) {
  return saveLocalAccount(values, ownerOptions(ownerId));
}

export async function importAccounts(ownerId, rows) {
  return importLocalAccounts(rows, ownerOptions(ownerId));
}

export async function updateAccountProxyAssignment(ownerId, accountId, assignedProxyId) {
  return updateLocalAccountProxyAssignment(accountId, assignedProxyId, ownerOptions(ownerId));
}

export async function setAccountActiveState(ownerId, accountId, isActive) {
  const accounts = await listAccounts(ownerId, { includeInactive: true });
  const account = accounts.find((row) => String(row.id) === String(accountId));
  if (!account) {
    throw new Error('That account no longer exists.');
  }
  return saveLocalAccount(
    {
      id: accountId,
      username: account.username,
      password: '',
      secretTotp: '',
      assignedProxyId: account.assignedProxyId,
      isActive,
    },
    ownerOptions(ownerId)
  );
}

export async function deleteAccount(ownerId, id) {
  void ownerId;
  throw new Error('Use localAgentClient.deleteAccount so browser-profile cleanup can run.');
}

export async function listAccountLoginStatuses(ownerId, accountIds = []) {
  return fetchLocalLoginStatus(accountIds, ownerOptions(ownerId));
}

export async function queueAccountLogins(ownerId, accountIds) {
  const result = await queueAccountLoginRequests(accountIds, ownerOptions(ownerId));
  return result.accounts;
}

export async function saveAccountLoginResult() {
  throw new Error('Login results must be written by the local agent, not the web app.');
}

export async function listProxies(ownerId) {
  return listLocalProxies(ownerOptions(ownerId));
}

export async function saveProxy(ownerId, values) {
  return saveLocalProxy(values, ownerOptions(ownerId));
}

export async function importProxies(ownerId, rows) {
  return importLocalProxies(rows, ownerOptions(ownerId));
}

export async function deleteProxy(ownerId, id) {
  void ownerId;
  throw new Error('Use localAgentClient.deleteProxy for proxy deletion.');
}

export async function listLeads(ownerId) {
  return listLocalLeads(ownerOptions(ownerId));
}

export async function saveLead(ownerId, values) {
  return saveLocalLead(
    {
      ...values,
      status: sanitizeLeadStatus(values.status),
    },
    ownerOptions(ownerId)
  );
}

export async function importLeads(ownerId, usernames, status = 'libre') {
  return importLocalLeads(usernames, sanitizeLeadStatus(status), ownerOptions(ownerId));
}

export async function deleteLeads(ownerId, { ids = [], status = 'all' } = {}) {
  return deleteLocalLeads({ ids, status }, ownerOptions(ownerId));
}

export async function deleteLead(ownerId, id) {
  return deleteLocalLead(id, ownerOptions(ownerId));
}

export async function listMessageVariants(ownerId) {
  return listLocalMessageVariants(ownerOptions(ownerId));
}

export async function saveMessageVariant(ownerId, values) {
  return saveLocalMessageVariant(values, ownerOptions(ownerId));
}

export async function deleteMessageVariant(ownerId, id) {
  return deleteLocalMessageVariant(id, ownerOptions(ownerId));
}

export async function getWorkspaceSettings(ownerId) {
  const result = await getLocalWorkspaceSettings(ownerOptions(ownerId));
  return {
    exists: Boolean(result.exists),
    settings: {
      ...DEFAULT_WORKSPACE_SETTINGS,
      ...result.settings,
    },
  };
}

export async function saveWorkspaceSettings(ownerId, values) {
  return saveLocalWorkspaceSettings(values, ownerOptions(ownerId));
}
