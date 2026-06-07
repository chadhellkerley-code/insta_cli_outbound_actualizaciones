import { useEffect, useRef, useState } from 'react';
import NoticeBanner from '../components/NoticeBanner';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import {
  formatServiceError,
  getLocalAgentBaseUrl,
  listAccounts as listLocalAccounts,
  syncLocalAgentOwner,
} from '../lib/localAgentClient';
import {
  DEFAULT_WORKSPACE_SETTINGS,
  getWorkspaceSettings,
  listLeads,
} from '../lib/workspaceData';
import {
  getStartCampaignErrorMessage as getCampaignStartErrorMessage,
  getStopCampaignUiStatus as resolveStopCampaignUiStatus,
  isStartCampaignAccepted as isCampaignStartAccepted,
} from '../lib/campaignControl.mjs';

const CAMPAIGN_POLL_MS = 3000;
const METRICS_POLL_MS = 15000;
const MAX_LOG_ENTRIES = 500;
const LOCAL_AGENT_BASE_URL = getLocalAgentBaseUrl();
const EMPTY_CAMPAIGN_STATE = Object.freeze({
  status: 'idle',
  workers: [],
  totals: {
    leadsContacted: 0,
    leadsPending: 0,
    leadsFailed: 0,
    messagesSent: 0,
  },
});

const LOG_TYPE_META = {
  pending: {
    icon: '🟡',
    iconClassName: 'bg-amber-100 text-amber-700',
    messageClassName: 'text-amber-800',
  },
  sent: {
    icon: '✅',
    iconClassName: 'bg-emerald-100 text-emerald-700',
    messageClassName: 'text-emerald-800',
  },
  error: {
    icon: '🔴',
    iconClassName: 'bg-red-100 text-red-700',
    messageClassName: 'text-red-800',
  },
  waiting: {
    icon: '⚪',
    iconClassName: 'bg-slate-100 text-slate-600',
    messageClassName: 'text-slate-700',
  },
  info: {
    icon: '🔵',
    iconClassName: 'bg-blue-100 text-blue-700',
    messageClassName: 'text-blue-800',
  },
};

function buildLocalAgentUrl(path) {
  return `${LOCAL_AGENT_BASE_URL}${path}`;
}

async function parseJsonSafely(response) {
  try {
    return await response.json();
  } catch (_) {
    return null;
  }
}

async function requestLocalAgent(path, { method = 'GET', body, signal, owner } = {}) {
  if (owner?.ownerId) {
    await syncLocalAgentOwner(owner.ownerId, owner.email || '');
  }

  const response = await fetch(buildLocalAgentUrl(path), {
    method,
    headers: {
      'Content-Type': 'application/json',
    },
    body: body ? JSON.stringify(body) : undefined,
    signal,
  });

  const payload = await parseJsonSafely(response);

  if (!response.ok) {
    throw new Error(
      payload?.detail || payload?.message || payload?.error || `La solicitud falló (${response.status}).`
    );
  }

  return payload;
}

function formatHandle(value = '') {
  const normalized = String(value).trim().replace(/^@+/, '');
  return normalized ? `@${normalized}` : '';
}

function formatClock(value) {
  const date = new Date(value);

  if (Number.isNaN(date.getTime())) {
    return new Intl.DateTimeFormat('es-UY', {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).format(new Date());
  }

  return new Intl.DateTimeFormat('es-UY', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  }).format(date);
}

function formatMetricNumber(value) {
  return new Intl.NumberFormat('es-UY').format(Number(value || 0));
}

function formatPercentage(value) {
  return `${new Intl.NumberFormat('es-UY', {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  }).format(Number(value || 0))}%`;
}

function buildLogKey(entry) {
  return `${entry.timestamp}|${entry.type}|${entry.account}|${entry.message}`;
}

function normalizeLogType(type) {
  if (type === 'sent' || type === 'enviado') {
    return 'sent';
  }

  if (type === 'error' || type === 'paused' || type === 'cuenta pausada') {
    return 'error';
  }

  if (type === 'waiting' || type === 'delay' || type === 'esperando') {
    return 'waiting';
  }

  if (type === 'pending' || type === 'por enviar') {
    return 'pending';
  }

  return 'info';
}

function normalizeStructuredLogEntry(entry, index, receivedAt) {
  if (!entry || typeof entry !== 'object') {
    return null;
  }

  const timestamp = entry.timestamp || new Date(receivedAt.getTime() + index).toISOString();
  const type = normalizeLogType(entry.type);
  const account =
    typeof entry.account === 'string' && entry.account.trim()
      ? entry.account.trim()
      : 'Sistema';
  const message =
    typeof entry.message === 'string' && entry.message.trim()
      ? entry.message.trim()
      : 'evento sin detalle';

  return {
    key: buildLogKey({ timestamp, type, account, message }),
    timestamp,
    timeLabel: formatClock(timestamp),
    type,
    account,
    message,
  };
}

function normalizeLegacyLogLine(line, index, receivedAt) {
  if (typeof line !== 'string' || !line.trim()) {
    return null;
  }

  const timestamp = new Date(receivedAt.getTime() + index).toISOString();
  const trimmedLine = line.trim();
  let type = 'info';
  let account = 'Sistema';
  let message = trimmedLine;

  const sentMatch = trimmedLine.match(/^\[SENT\]\s+@([^\s]+)\s+->\s+@([^\s]+)$/i);
  if (sentMatch) {
    type = 'sent';
    account = `@${sentMatch[1]}`;
    message = `DM enviado a "${sentMatch[2]}"`;
  }

  const errorMatch = trimmedLine.match(
    /^\[ERROR\]\s+Failed to send DM from\s+@([^\s]+)\s+to\s+@([^\s]+)$/i
  );
  if (errorMatch) {
    type = 'error';
    account = `@${errorMatch[1]}`;
    message = `error al enviar DM a "${errorMatch[2]}"`;
  }

  const startMatch = trimmedLine.match(/^\[INFO\]\s+Starting campaign with\s+(\d+)\s+account\(s\)$/i);
  if (startMatch) {
    type = 'info';
    account = 'Sistema';
    message = `campaña iniciada con ${startMatch[1]} cuentas activas`;
  }

  const stopMatch = trimmedLine.match(/^\[INFO\]\s+Campaign stopped$/i);
  if (stopMatch) {
    type = 'info';
    account = 'Sistema';
    message = 'campaña frenada por el usuario';
  }

  const workerStartedMatch = trimmedLine.match(/^\[INFO\]\s+@([^\s]+)\s+worker started$/i);
  if (workerStartedMatch) {
    type = 'info';
    account = `@${workerStartedMatch[1]}`;
    message = 'worker activo y listo para enviar';
  }

  const noLeadsMatch = trimmedLine.match(/^\[INFO\]\s+No leads available for\s+@([^\s]+)$/i);
  if (noLeadsMatch) {
    type = 'waiting';
    account = `@${noLeadsMatch[1]}`;
    message = 'esperando nuevos leads para continuar';
  }

  const workerCancelledMatch = trimmedLine.match(/^\[INFO\]\s+Worker for\s+@([^\s]+)\s+cancelled$/i);
  if (workerCancelledMatch) {
    type = 'info';
    account = `@${workerCancelledMatch[1]}`;
    message = 'worker cancelado por la detención de la campaña';
  }

  const workerEndedMatch = trimmedLine.match(/^\[INFO\]\s+Worker for\s+@([^\s]+)\s+ended$/i);
  if (workerEndedMatch) {
    type = 'info';
    account = `@${workerEndedMatch[1]}`;
    message = 'worker finalizado';
  }

  const alreadyRunningMatch = trimmedLine.match(/^\[WARN\]\s+A campaign is already running$/i);
  if (alreadyRunningMatch) {
    type = 'info';
    account = 'Sistema';
    message = 'ya existe una campaña corriendo';
  }

  const noAccountsMatch = trimmedLine.match(/^\[WARN\]\s+No accounts provided to start campaign$/i);
  if (noAccountsMatch) {
    type = 'error';
    account = 'Sistema';
    message = 'no hay cuentas disponibles para iniciar la campaña';
  }

  return {
    key: buildLogKey({ timestamp, type, account, message }),
    timestamp,
    timeLabel: formatClock(timestamp),
    type,
    account,
    message,
  };
}

function normalizeActivityPayload(payload) {
  const items = Array.isArray(payload) ? payload : [];
  const receivedAt = new Date();

  return items
    .map((item, index) =>
      typeof item === 'string'
        ? normalizeLegacyLogLine(item, index, receivedAt)
        : normalizeStructuredLogEntry(item, index, receivedAt)
    )
    .filter(Boolean);
}

function normalizeCampaignLifecycleStatus(value) {
  if (value === 'running' || value === 'stopped') {
    return value;
  }

  return 'idle';
}

function normalizeCampaignAccountStatus(value) {
  if (value === 'sending' || value === 'failed' || value === 'done' || value === 'cooldown') {
    return value;
  }

  return 'waiting';
}

function normalizeCampaignWorkerAccount(account) {
  if (!account || typeof account !== 'object') {
    return null;
  }

  const messagesTotal = Math.max(0, Number(account.messages_total || account.messagesTotal || 0));
  const rawMessagesSent = Math.max(0, Number(account.messages_sent || account.messagesSent || 0));
  const messagesSent = messagesTotal ? Math.min(messagesTotal, rawMessagesSent) : rawMessagesSent;

  return {
    username: String(account.username || '').trim(),
    slot: Math.max(1, Number(account.slot || 1)),
    status: normalizeCampaignAccountStatus(account.status),
    messagesSent,
    messagesTotal,
    currentLead: String(account.current_lead || account.currentLead || '').trim(),
    consecutiveFailures: Math.max(
      0,
      Number(account.consecutive_failures || account.consecutiveFailures || 0)
    ),
    healthScore: Math.max(0, Number(account.health_score || account.healthScore || 100)),
    cooldownUntil: account.cooldown_until || account.cooldownUntil || null,
    statusDetail: String(account.status_detail || account.statusDetail || '').trim(),
    restrictionCount: Math.max(
      0,
      Number(account.restriction_count || account.restrictionCount || 0)
    ),
  };
}

function normalizeCampaignWorker(worker, index) {
  const workerId = Math.max(1, Number(worker?.worker_id || worker?.workerId || index + 1));
  const accounts = Array.isArray(worker?.accounts)
    ? worker.accounts.map(normalizeCampaignWorkerAccount).filter(Boolean)
    : [];

  accounts.sort((left, right) => left.slot - right.slot);

  return {
    workerId,
    accounts,
  };
}

function normalizeCampaignStatePayload(payload) {
  const workers = Array.isArray(payload?.workers)
    ? payload.workers.map((worker, index) => normalizeCampaignWorker(worker, index))
    : [];

  workers.sort((left, right) => left.workerId - right.workerId);

  return {
    status: normalizeCampaignLifecycleStatus(payload?.status),
    workers,
    totals: {
      leadsContacted: Math.max(
        0,
        Number(payload?.totals?.leads_contacted || payload?.totals?.leadsContacted || 0)
      ),
      leadsPending: Math.max(
        0,
        Number(payload?.totals?.leads_pending || payload?.totals?.leadsPending || 0)
      ),
      leadsFailed: Math.max(
        0,
        Number(payload?.totals?.leads_failed || payload?.totals?.leadsFailed || 0)
      ),
      messagesSent: Math.max(
        0,
        Number(payload?.totals?.messages_sent || payload?.totals?.messagesSent || 0)
      ),
    },
  };
}

function getStatusBadgeMeta({ campaignStatus, isStopping }) {
  if (isStopping) {
    return {
      label: 'Frenando...',
      dotClassName: 'bg-amber-500 animate-pulse',
      badgeClassName: 'border-amber-200 bg-amber-50 text-amber-700',
    };
  }

  if (campaignStatus === 'running') {
    return {
      label: 'Corriendo',
      dotClassName: 'bg-emerald-500',
      badgeClassName: 'border-emerald-200 bg-emerald-50 text-emerald-700',
    };
  }

  if (campaignStatus === 'stopped') {
    return {
      label: 'Frenada',
      dotClassName: 'bg-rose-500',
      badgeClassName: 'border-rose-200 bg-rose-50 text-rose-700',
    };
  }

  return {
    label: 'Idle',
    dotClassName: 'bg-slate-400',
    badgeClassName: 'border-slate-200 bg-slate-100 text-slate-600',
  };
}

function getAccountStatusMeta(status) {
  if (status === 'sending') {
    return {
      label: 'Enviando',
      badgeClassName: 'border-blue-200 bg-blue-50 text-blue-700',
      progressClassName: 'bg-blue-500',
    };
  }

  if (status === 'failed') {
    return {
      label: 'Fallida',
      badgeClassName: 'border-red-200 bg-red-50 text-red-700',
      progressClassName: 'bg-red-500',
    };
  }

  if (status === 'cooldown') {
    return {
      label: 'Cooldown',
      badgeClassName: 'border-fuchsia-200 bg-fuchsia-50 text-fuchsia-700',
      progressClassName: 'bg-fuchsia-500',
    };
  }

  if (status === 'done') {
    return {
      label: 'Finalizada',
      badgeClassName: 'border-emerald-200 bg-emerald-50 text-emerald-700',
      progressClassName: 'bg-emerald-500',
    };
  }

  return {
    label: 'Esperando',
    badgeClassName: 'border-amber-200 bg-amber-50 text-amber-700',
    progressClassName: 'bg-amber-500',
  };
}

function getCampaignStatusCopy(status) {
  if (status === 'running') {
    return 'La campana esta ejecutando workers y actualizando el progreso en tiempo real.';
  }

  if (status === 'stopped') {
    return 'La ultima campana fue detenida por el usuario y el snapshot queda visible.';
  }

  return 'No hay una campana corriendo en este momento.';
}

function getStartCampaignErrorMessage(payload) {
  return getCampaignStartErrorMessage(payload);
}

function formatLoadError(error, fallbackMessage) {
  if (error?.code) {
    return formatServiceError(error, fallbackMessage);
  }

  return formatServiceError(error, fallbackMessage);
}

function Spinner() {
  return (
    <span
      className="inline-block h-4 w-4 animate-spin rounded-full border-2 border-current border-r-transparent"
      aria-hidden="true"
    />
  );
}

function LogEntryRow({ entry }) {
  const meta = LOG_TYPE_META[entry.type] || LOG_TYPE_META.info;

  return (
    <div className="campaign-log-entry flex items-start gap-3 rounded-2xl border border-white/80 bg-white/80 px-4 py-3 shadow-[0_12px_32px_-24px_rgba(15,23,42,0.65)]">
      <div className="w-20 shrink-0 pt-1 text-xs font-semibold tracking-[0.12em] text-slate-500">
        {entry.timeLabel}
      </div>
      <div
        className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-2xl text-sm ${meta.iconClassName}`}
      >
        {meta.icon}
      </div>
      <div className="min-w-0 flex-1 font-mono text-sm leading-6 text-slate-800">
        <span className="font-semibold text-slate-950">{entry.account}</span>
        <span className="mx-3 text-slate-400">→</span>
        <span className={meta.messageClassName}>{entry.message}</span>
      </div>
    </div>
  );
}

function CampaignSummaryCard({ label, value, tone = 'slate' }) {
  const toneClassName =
    tone === 'emerald'
      ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
      : tone === 'amber'
        ? 'border-amber-200 bg-amber-50 text-amber-700'
        : tone === 'red'
          ? 'border-red-200 bg-red-50 text-red-700'
          : 'border-slate-200 bg-slate-50 text-slate-700';

  return (
    <div className={`rounded-2xl border px-4 py-4 ${toneClassName}`}>
      <p className="text-xs font-semibold uppercase tracking-[0.18em]">{label}</p>
      <p className="mt-2 text-2xl font-semibold text-slate-950">{formatMetricNumber(value)}</p>
    </div>
  );
}

function WorkerAccountCard({ account }) {
  const meta = getAccountStatusMeta(account.status);
  const progressPercentage = account.messagesTotal
    ? Math.min(100, (account.messagesSent / account.messagesTotal) * 100)
    : 0;

  return (
    <article className="rounded-[1.5rem] border border-slate-200 bg-white px-4 py-4 shadow-[0_16px_36px_-28px_rgba(15,23,42,0.65)]">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="text-sm font-semibold text-slate-950">{formatHandle(account.username) || 'Cuenta'}</p>
          <p className="mt-1 text-xs font-semibold uppercase tracking-[0.18em] text-slate-500">
            Slot {account.slot}
          </p>
        </div>

        <span className={`inline-flex rounded-full border px-3 py-1 text-xs font-semibold ${meta.badgeClassName}`}>
          {meta.label}
        </span>
      </div>

      <div className="mt-4">
        <div className="flex items-center justify-between gap-3 text-sm font-medium text-slate-700">
          <span>Progreso</span>
          <span>
            {formatMetricNumber(account.messagesSent)}/{formatMetricNumber(account.messagesTotal)}
          </span>
        </div>
        <div className="mt-2 h-2.5 overflow-hidden rounded-full bg-slate-200">
          <div
            className={`h-full rounded-full transition-all duration-300 ${meta.progressClassName}`}
            style={{ width: `${progressPercentage}%` }}
          />
        </div>
      </div>

      <dl className="mt-4 grid gap-3 text-sm text-slate-600 sm:grid-cols-2">
        <div className="rounded-2xl bg-slate-50 px-3 py-3">
          <dt className="text-[11px] font-semibold uppercase tracking-[0.16em] text-slate-500">
            Lead actual
          </dt>
          <dd className="mt-1 font-medium text-slate-900">
            {account.currentLead ? formatHandle(account.currentLead) : 'Sin lead en curso'}
          </dd>
        </div>
        <div className="rounded-2xl bg-slate-50 px-3 py-3">
          <dt className="text-[11px] font-semibold uppercase tracking-[0.16em] text-slate-500">
            Fallos consecutivos
          </dt>
          <dd className="mt-1 font-medium text-slate-900">
            {formatMetricNumber(account.consecutiveFailures)}
          </dd>
        </div>
        <div className="rounded-2xl bg-slate-50 px-3 py-3">
          <dt className="text-[11px] font-semibold uppercase tracking-[0.16em] text-slate-500">
            Health score
          </dt>
          <dd className="mt-1 font-medium text-slate-900">
            {formatMetricNumber(account.healthScore)}
          </dd>
        </div>
        <div className="rounded-2xl bg-slate-50 px-3 py-3">
          <dt className="text-[11px] font-semibold uppercase tracking-[0.16em] text-slate-500">
            Restricciones
          </dt>
          <dd className="mt-1 font-medium text-slate-900">
            {formatMetricNumber(account.restrictionCount)}
          </dd>
        </div>
      </dl>

      {account.statusDetail ? (
        <p className="mt-4 rounded-2xl border border-slate-200 bg-slate-50 px-3 py-3 text-sm text-slate-600">
          {account.statusDetail}
        </p>
      ) : null}

      {account.cooldownUntil ? (
        <p className="mt-3 text-xs font-medium uppercase tracking-[0.16em] text-slate-500">
          Cooldown hasta {new Date(account.cooldownUntil).toLocaleString('es-UY')}
        </p>
      ) : null}
    </article>
  );
}

function WorkerStatusCard({ worker }) {
  return (
    <section className="rounded-[1.75rem] border border-slate-200 bg-slate-50/80 px-5 py-5">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h3 className="text-base font-semibold text-slate-950">Worker {worker.workerId}</h3>
          <p className="mt-1 text-sm text-slate-600">
            {worker.accounts.length
              ? `${formatMetricNumber(worker.accounts.length)} cuenta(s) visibles en slots activos.`
              : 'Sin cuentas activas en este momento.'}
          </p>
        </div>
      </div>

      {worker.accounts.length ? (
        <div className="mt-4 grid gap-4 xl:grid-cols-2">
          {worker.accounts.map((account) => (
            <WorkerAccountCard account={account} key={`worker-${worker.workerId}-slot-${account.slot}`} />
          ))}
        </div>
      ) : (
        <div className="mt-4 rounded-[1.5rem] border border-dashed border-slate-300 bg-white/70 px-4 py-5 text-sm text-slate-500">
          Los slots de este worker estan libres.
        </div>
      )}
    </section>
  );
}

export default function CampaignsPage() {
  const { user } = useAuth();
  const logViewportRef = useRef(null);
  const shouldAutoScrollRef = useRef(true);

  const [accounts, setAccounts] = useState([]);
  const [metrics, setMetrics] = useState({
    scheduledCount: 0,
    replyRate: 0,
    leadCapacity: 0,
  });
  const [loadingPage, setLoadingPage] = useState(true);
  const [dataError, setDataError] = useState('');
  const [statusError, setStatusError] = useState('');
  const [controlError, setControlError] = useState('');
  const [campaignState, setCampaignState] = useState(EMPTY_CAMPAIGN_STATE);
  const [isStarting, setIsStarting] = useState(false);
  const [isStopping, setIsStopping] = useState(false);
  const [logEntries, setLogEntries] = useState([]);
  const [selectedAccount, setSelectedAccount] = useState('all');
  const [activityStatus, setActivityStatus] = useState('idle');

  const campaignRunning = campaignState.status === 'running';
  const visibleWorkers = campaignState.workers;
  const visibleWorkerAccounts = visibleWorkers.flatMap((worker) => worker.accounts);

  const connectedAccounts = accounts.filter(
    (account) => account.isActive !== false && account.loginStatus === 'connected'
  );
  const connectedUsernames = connectedAccounts
    .map((account) => String(account.username || '').trim())
    .filter(Boolean);

  const accountFilterOptions = Array.from(
    new Set([
      ...connectedAccounts.map((account) => formatHandle(account.username)),
      ...visibleWorkerAccounts.map((account) => formatHandle(account.username)).filter(Boolean),
      ...logEntries
        .map((entry) => entry.account)
        .filter((value) => typeof value === 'string' && value.startsWith('@')),
    ])
  ).sort((left, right) => left.localeCompare(right));

  const visibleLogEntries =
    selectedAccount === 'all'
      ? logEntries
      : logEntries.filter((entry) => entry.account === selectedAccount);

  const statusBadge = getStatusBadgeMeta({ campaignStatus: campaignState.status, isStopping });
  const visibleSlotsCount = visibleWorkerAccounts.length;
  const campaignTotals = campaignState.totals;

  function appendLogEntries(entries) {
    if (!entries.length) {
      return;
    }

    setLogEntries((current) => {
      const nextEntries = [...current];
      const existingKeys = new Set(current.map((entry) => entry.key));

      entries.forEach((entry) => {
        if (!existingKeys.has(entry.key)) {
          existingKeys.add(entry.key);
          nextEntries.push(entry);
        }
      });

      return nextEntries.length > MAX_LOG_ENTRIES
        ? nextEntries.slice(nextEntries.length - MAX_LOG_ENTRIES)
        : nextEntries;
    });
  }

  function handleLogScroll() {
    const element = logViewportRef.current;

    if (!element) {
      return;
    }

    const distanceToBottom = element.scrollHeight - element.scrollTop - element.clientHeight;
    shouldAutoScrollRef.current = distanceToBottom < 72;
  }

  async function loadMetricsSnapshot() {
    if (!user?.id) {
      setAccounts([]);
      setMetrics({
        scheduledCount: 0,
        replyRate: 0,
        leadCapacity: 0,
      });
      setDataError('');
      return;
    }

    const [accountsResult, leadsResult, settingsResult] = await Promise.allSettled([
      listLocalAccounts({
        ownerId: user.id,
        email: user.email || '',
      }),
      listLeads(user.id),
      getWorkspaceSettings(user.id),
    ]);

    const nextAccounts = accountsResult.status === 'fulfilled' ? accountsResult.value : [];
    const nextLeads = leadsResult.status === 'fulfilled' ? leadsResult.value : [];
    const nextSettings =
      settingsResult.status === 'fulfilled'
        ? settingsResult.value.settings
        : DEFAULT_WORKSPACE_SETTINGS;

    // TODO: reemplazar estos derivados cuando exista backend real para
    // campañas programadas y analítica de replies.
    const libreCount = nextLeads.filter((lead) => lead.status === 'libre').length;
    const contactadoCount = nextLeads.filter((lead) => lead.status === 'contactado').length;
    const replyRate = nextLeads.length ? (contactadoCount / nextLeads.length) * 100 : 0;
    const leadCapacity =
      nextAccounts.filter(
        (account) => account.isActive !== false && account.loginStatus === 'connected'
      ).length * Number(nextSettings.messagesPerAccount || DEFAULT_WORKSPACE_SETTINGS.messagesPerAccount);

    const nextErrors = [];

    if (accountsResult.status === 'rejected') {
      nextErrors.push(
        formatLoadError(accountsResult.reason, 'No se pudieron cargar las cuentas desde el agente local.')
      );
    }

    if (leadsResult.status === 'rejected') {
      nextErrors.push(
        formatLoadError(leadsResult.reason, 'No se pudieron cargar los leads del workspace.')
      );
    }

    if (settingsResult.status === 'rejected') {
      nextErrors.push(
        formatLoadError(
          settingsResult.reason,
          'No se pudo cargar la configuración del workspace para calcular la capacidad.'
        )
      );
    }

    setAccounts(nextAccounts);
    setMetrics({
      scheduledCount: libreCount,
      replyRate,
      leadCapacity,
    });
    setDataError(nextErrors[0] || '');
  }

  async function refreshCampaignActivity({ showError = false } = {}) {
    setActivityStatus((current) => (current === 'ready' ? current : 'connecting'));
    const owner = {
      ownerId: String(user?.id || '').trim(),
      email: String(user?.email || '').trim(),
    };

    const [stateResult, logsResult] = await Promise.allSettled([
      requestLocalAgent('/campaign-status', { owner }),
      requestLocalAgent('/logs', { owner }),
    ]);

    if (stateResult.status === 'fulfilled') {
      const nextCampaignState = normalizeCampaignStatePayload(stateResult.value);

      setCampaignState(nextCampaignState);
      if (nextCampaignState.status !== 'running') {
        setIsStopping(false);
      }
      setStatusError('');
      setActivityStatus('ready');
    } else {
      if (showError) {
        setStatusError(
          formatLoadError(stateResult.reason, 'No se pudo consultar el estado actual de la campana.')
        );
      }
      setActivityStatus('connecting');
    }

    if (logsResult.status === 'fulfilled') {
      const rawEntries = Array.isArray(logsResult.value) ? logsResult.value : logsResult.value?.logs || [];
      appendLogEntries(normalizeActivityPayload(rawEntries));
    }
  }

  async function handleStartCampaign() {
    setControlError('');

    if (!connectedUsernames.length) {
      setControlError('No hay cuentas conectadas para iniciar la campaña.');
      return;
    }

    const ownerId = String(user?.id || '').trim();
    const ownerEmail = String(user?.email || '').trim();

    if (!ownerId) {
      setControlError(
        'No se pudo resolver el owner_id del workspace. Volvé a iniciar sesión e intentá de nuevo.'
      );
      return;
    }

    setIsStarting(true);

    try {
      const startResult = await requestLocalAgent('/start-campaign', {
        method: 'POST',
        body: {
          owner_id: ownerId,
          accounts: connectedUsernames,
        },
        owner: {
          ownerId,
          email: ownerEmail,
        },
      });

      if (!isCampaignStartAccepted(startResult)) {
        throw new Error(getCampaignStartErrorMessage(startResult));
      }

      setCampaignState((current) => ({ ...current, status: 'running' }));
      setIsStopping(false);
      await refreshCampaignActivity();
    } catch (error) {
      setControlError(
        getCampaignStartErrorMessage({
          detail: formatLoadError(error, 'No se pudo iniciar la campana.'),
        })
      );
    } finally {
      setIsStarting(false);
    }
  }

  async function handleStopCampaign() {
    setControlError('');
    setIsStopping(true);

    try {
      const stopResult = await requestLocalAgent('/stop-campaign', {
        method: 'POST',
        owner: {
          ownerId: String(user?.id || '').trim(),
          email: String(user?.email || '').trim(),
        },
      });

      const nextStatus = resolveStopCampaignUiStatus(stopResult);
      if (nextStatus) {
        setCampaignState((current) => ({ ...current, status: nextStatus }));
      }
      setIsStopping(false);
      await refreshCampaignActivity();
    } catch (error) {
      setIsStopping(false);
      setControlError(formatLoadError(error, 'No se pudo frenar la campana.'));
      await refreshCampaignActivity();
    }
  }

  useEffect(() => {
    if (!user?.id) {
      setLoadingPage(false);
      return;
    }

    let isMounted = true;

    async function initializePage() {
      setLoadingPage(true);

      try {
        await Promise.allSettled([
          loadMetricsSnapshot(),
          refreshCampaignActivity({ showError: true }),
        ]);
      } finally {
        if (isMounted) {
          setLoadingPage(false);
        }
      }
    }

    initializePage();

    return () => {
      isMounted = false;
    };
  }, [user?.id]);

  useEffect(() => {
    if (!user?.id) {
      return undefined;
    }

    const intervalId = window.setInterval(() => {
      refreshCampaignActivity().catch(() => null);
    }, CAMPAIGN_POLL_MS);

    return () => window.clearInterval(intervalId);
  }, [user?.id]);

  useEffect(() => {
    if (!user?.id) {
      return undefined;
    }

    const intervalId = window.setInterval(() => {
      loadMetricsSnapshot().catch(() => null);
    }, METRICS_POLL_MS);

    return () => window.clearInterval(intervalId);
  }, [user?.id]);

  useEffect(() => {
    if (selectedAccount === 'all') {
      return;
    }

    if (!accountFilterOptions.includes(selectedAccount)) {
      setSelectedAccount('all');
    }
  }, [accountFilterOptions, selectedAccount]);

  useEffect(() => {
    const element = logViewportRef.current;

    if (!element || !shouldAutoScrollRef.current) {
      return;
    }

    element.scrollTop = element.scrollHeight;
  }, [visibleLogEntries.length]);

  return (
    <>
      <div className="flex min-h-[calc(100vh-13rem)] flex-col gap-6">
        {dataError ? <NoticeBanner tone="red">{dataError}</NoticeBanner> : null}
        {statusError ? <NoticeBanner tone="amber">{statusError}</NoticeBanner> : null}

        <section className="panel-surface">
          <div className="flex flex-col gap-6 lg:flex-row lg:items-start lg:justify-between">
            <div className="space-y-3">
              <div className="flex flex-wrap items-center gap-3">
                <h1 className="text-3xl font-semibold tracking-tight text-slate-950">Campañas</h1>
                <span
                  className={`inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-semibold ${statusBadge.badgeClassName}`}
                >
                  <span className={`h-2.5 w-2.5 rounded-full ${statusBadge.dotClassName}`} />
                  {statusBadge.label}
                </span>
              </div>
              <p className="max-w-2xl text-sm leading-6 text-slate-600">
                Panel de control de envíos en tiempo real
              </p>
            </div>

            <div className="flex w-full max-w-xl flex-col items-stretch gap-3 sm:w-auto sm:flex-row sm:items-start">
              <button
                className="inline-flex items-center justify-center gap-2 rounded-2xl bg-emerald-600 px-5 py-3 text-sm font-semibold text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-60"
                disabled={loadingPage || isStarting || isStopping || campaignRunning}
                onClick={handleStartCampaign}
                type="button"
              >
                {isStarting ? <Spinner /> : null}
                <span>{isStarting ? 'Iniciando...' : '▶ Iniciar campaña'}</span>
              </button>

              {campaignRunning || isStopping ? (
                <button
                  className="inline-flex items-center justify-center gap-2 rounded-2xl border border-red-200 bg-red-50 px-5 py-3 text-sm font-semibold text-red-700 transition hover:bg-red-100 disabled:cursor-not-allowed disabled:opacity-60"
                  disabled={isStarting || isStopping || !campaignRunning}
                  onClick={handleStopCampaign}
                  type="button"
                >
                  {isStopping ? <Spinner /> : null}
                  <span>{isStopping ? 'Frenando...' : '⏹ Frenar todo'}</span>
                </button>
              ) : null}
            </div>
          </div>

          {controlError ? (
            <p className="mt-4 text-sm font-medium text-red-600">{controlError}</p>
          ) : null}
        </section>

        <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-4">
          {[
            {
              label: 'Workers activos',
              value: campaignRunning
                ? visibleWorkers.filter((worker) =>
                    worker.accounts.some(
                      (account) => account.status === 'sending' || account.status === 'waiting'
                    )
                  ).length
                : 0,
              gradientClassName: 'from-emerald-500 to-emerald-600',
            },
            {
              label: 'Cuentas activas',
              value: campaignRunning
                ? visibleWorkerAccounts.filter(
                    (account) => account.status === 'sending' || account.status === 'waiting'
                  ).length
                : 0,
              gradientClassName: 'from-blue-500 to-blue-600',
            },
            {
              label: 'Mensajes enviados',
              value: campaignRunning ? campaignTotals.messagesSent : 0,
              gradientClassName: 'from-slate-700 to-slate-900',
            },
            {
              label: 'Mensajes fallidos',
              value: campaignRunning ? campaignTotals.leadsFailed : 0,
              gradientClassName: 'from-amber-400 to-amber-500',
            },
          ].map((card) => (
            <div className="panel-surface relative overflow-hidden" key={card.label}>
              <div
                className={`absolute inset-x-0 top-0 h-1 bg-gradient-to-r ${card.gradientClassName}`}
              />
              <p className="text-sm font-semibold text-slate-500">{card.label}</p>
              <h3 className="mt-3 text-3xl font-semibold tracking-tight text-slate-950">
                {formatMetricNumber(card.value)}
              </h3>
            </div>
          ))}
        </div>

        <section className="panel-surface flex flex-1 flex-col overflow-hidden">
          <div className="flex flex-col gap-4 border-b border-slate-200 pb-5 lg:flex-row lg:items-center lg:justify-between">
            <div>
              <h2 className="text-lg font-semibold text-slate-950">Actividad en vivo</h2>
              <p className="mt-2 text-sm leading-6 text-slate-600">
                Seguimiento en tiempo real de envíos, esperas, errores y eventos del sistema.
              </p>
            </div>

            <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
              <select
                className="select-field min-w-[220px]"
                onChange={(event) => setSelectedAccount(event.target.value)}
                value={selectedAccount}
              >
                <option value="all">Todas las cuentas</option>
                {accountFilterOptions.map((account) => (
                  <option key={account} value={account}>
                    {account}
                  </option>
                ))}
              </select>

              <button
                className="btn-secondary"
                onClick={() => setLogEntries([])}
                type="button"
              >
                Limpiar log
              </button>
            </div>
          </div>

          <div className="mt-6">
            <div className="rounded-[1.75rem] border border-slate-200 bg-white px-5 py-5 shadow-[0_18px_40px_-32px_rgba(15,23,42,0.8)]">
              <div>
                <div>
                  <p className="text-xs font-semibold uppercase tracking-[0.18em] text-slate-500">
                    Estado general
                  </p>
                  <div className="mt-3 flex flex-wrap items-center gap-3">
                    <span
                      className={`inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-semibold ${statusBadge.badgeClassName}`}
                    >
                      <span className={`h-2.5 w-2.5 rounded-full ${statusBadge.dotClassName}`} />
                      {statusBadge.label}
                    </span>
                    <span className="text-sm text-slate-500">
                      {formatMetricNumber(visibleWorkers.length)} worker(s) visibles
                    </span>
                  </div>
                </div>
              </div>

              <p className="mt-4 max-w-3xl text-sm leading-6 text-slate-600">
                {getCampaignStatusCopy(campaignState.status)}
              </p>
            </div>
          </div>

          <div className="mt-6 space-y-4">
            {visibleWorkers.length ? (
              visibleWorkers.map((worker) => (
                <WorkerStatusCard key={`worker-${worker.workerId}`} worker={worker} />
              ))
            ) : (
              <div className="rounded-[1.75rem] border border-dashed border-slate-300 bg-slate-50 px-5 py-8 text-center">
                <p className="text-base font-semibold text-slate-900">
                  {activityStatus === 'connecting'
                    ? 'Consultando el snapshot de la campana...'
                    : 'Todavia no hay workers visibles'}
                </p>
                <p className="mt-2 text-sm leading-6 text-slate-600">
                  {activityStatus === 'connecting'
                    ? 'El panel va a completar el estado estructurado apenas responda el agente local.'
                    : 'Cuando la campana arranque, cada worker mostrara sus cuentas, progreso, lead actual y fallos consecutivos.'}
                </p>
              </div>
            )}
          </div>

          <div
            className="mt-6 h-[400px] max-h-[400px] overflow-y-auto rounded-[1.75rem] border border-slate-200 bg-slate-950/[0.04] px-4 py-4"
            onScroll={handleLogScroll}
            ref={logViewportRef}
          >
            {visibleLogEntries.length ? (
              <div className="space-y-3">
                {visibleLogEntries.map((entry) => (
                  <LogEntryRow entry={entry} key={entry.key} />
                ))}
              </div>
            ) : (
              <div className="flex h-full min-h-[22rem] items-center justify-center px-6 text-center">
                <div>
                  <p className="text-base font-semibold text-slate-900">
                    {activityStatus === 'connecting' && (campaignRunning || isStopping)
                      ? 'Conectando con el agente...'
                      : 'Esperando actividad...'}
                  </p>
                  <p className="mt-2 text-sm leading-6 text-slate-600">
                    {activityStatus === 'connecting' && (campaignRunning || isStopping)
                      ? 'El panel está listo y seguirá consultando el endpoint de actividad del agente local.'
                      : 'Las nuevas entradas aparecerán aquí automáticamente a medida que avance la campaña.'}
                  </p>
                </div>
              </div>
            )}
          </div>
        </section>
      </div>

      <style jsx>{`
        @keyframes entrada-log {
          from {
            opacity: 0;
            transform: translateY(8px);
          }

          to {
            opacity: 1;
            transform: translateY(0);
          }
        }

        .campaign-log-entry {
          animation: entrada-log 220ms ease-out;
        }
      `}</style>
    </>
  );
}
