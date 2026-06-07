import { useEffect, useMemo, useRef, useState } from 'react';
import FormField from '../components/FormField';
import NoticeBanner from '../components/NoticeBanner';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import {
  fetchWarmupActivity,
  fetchWarmupStatus,
  formatServiceError,
  getWarmupConfig,
  listAccounts as listLocalAccounts,
  saveWarmupConfig,
  startWarmup,
  stopWarmup,
} from '../lib/localAgentClient';

const WARMUP_POLL_MS = 3000;
const DEFAULT_BEHAVIOR_ENGINE = Object.freeze({
  enabled: false,
  useLeads: true,
  maxProfilesPerAccount: 8,
  probabilityViewReels: 18,
  probabilityScrollFeed: 18,
  probabilityOpenProfile: 18,
  probabilityViewProfilePosts: 10,
  probabilityLike: 12,
  probabilityFollow: 6,
  probabilityViewStories: 5,
  probabilityComment: 1,
  probabilityIdle: 12,
  minSecondsBetweenActions: 2,
  maxSecondsBetweenActions: 7,
  minSecondsViewingReels: 8,
  maxSecondsViewingReels: 25,
  minSecondsInProfile: 10,
  maxSecondsInProfile: 35,
  maxCommentsPerAccount: 0,
  maxFollowsPerAccount: 3,
  maxLikesPerAccount: 8,
  commentEnabled: false,
  commentTemplates: ['muy bueno', 'buen contenido', 'interesante', 'clave esto', '👏', '🔥'],
  openaiCommentsEnabled: false,
});
const EMPTY_WARMUP_SETTINGS = Object.freeze({
  accountIds: [],
  durationMinutes: 20,
  likesPerAccount: 8,
  followsPerAccount: 3,
  failureThreshold: 3,
  behaviorEngine: DEFAULT_BEHAVIOR_ENGINE,
  createdAt: null,
  updatedAt: null,
});

function getWarmupAccountId(account) {
  return String(account?.localAccountId ?? account?.id ?? '');
}

function formatDateTime(value) {
  if (!value) {
    return 'Nunca';
  }

  return new Intl.DateTimeFormat('es-UY', {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(value));
}

function normalizeDraft(settings) {
  const behavior = {
    ...DEFAULT_BEHAVIOR_ENGINE,
    ...(settings?.behaviorEngine || {}),
  };
  return {
    accountIds: (settings?.accountIds || []).map((value) => String(value)),
    durationMinutes: String(settings?.durationMinutes ?? EMPTY_WARMUP_SETTINGS.durationMinutes),
    likesPerAccount: String(settings?.likesPerAccount ?? EMPTY_WARMUP_SETTINGS.likesPerAccount),
    followsPerAccount: String(settings?.followsPerAccount ?? EMPTY_WARMUP_SETTINGS.followsPerAccount),
    failureThreshold: String(settings?.failureThreshold ?? EMPTY_WARMUP_SETTINGS.failureThreshold),
    behaviorEngine: {
      enabled: Boolean(behavior.enabled),
      useLeads: Boolean(behavior.useLeads),
      maxProfilesPerAccount: String(behavior.maxProfilesPerAccount),
      probabilityViewReels: String(behavior.probabilityViewReels),
      probabilityScrollFeed: String(behavior.probabilityScrollFeed),
      probabilityOpenProfile: String(behavior.probabilityOpenProfile),
      probabilityViewProfilePosts: String(behavior.probabilityViewProfilePosts),
      probabilityLike: String(behavior.probabilityLike),
      probabilityFollow: String(behavior.probabilityFollow),
      probabilityViewStories: String(behavior.probabilityViewStories),
      probabilityComment: String(behavior.probabilityComment),
      probabilityIdle: String(behavior.probabilityIdle),
      minSecondsBetweenActions: String(behavior.minSecondsBetweenActions),
      maxSecondsBetweenActions: String(behavior.maxSecondsBetweenActions),
      minSecondsViewingReels: String(behavior.minSecondsViewingReels),
      maxSecondsViewingReels: String(behavior.maxSecondsViewingReels),
      minSecondsInProfile: String(behavior.minSecondsInProfile),
      maxSecondsInProfile: String(behavior.maxSecondsInProfile),
      maxCommentsPerAccount: String(behavior.maxCommentsPerAccount),
      maxFollowsPerAccount: String(behavior.maxFollowsPerAccount || settings?.followsPerAccount || 0),
      maxLikesPerAccount: String(behavior.maxLikesPerAccount || settings?.likesPerAccount || 0),
      commentEnabled: Boolean(behavior.commentEnabled),
      commentTemplatesInput: (behavior.commentTemplates || DEFAULT_BEHAVIOR_ENGINE.commentTemplates).join('\n'),
      openaiCommentsEnabled: Boolean(behavior.openaiCommentsEnabled),
    },
  };
}

function formatStatusLabel(status) {
  if (status === 'running') {
    return 'Ejecutando';
  }
  if (status === 'stopping') {
    return 'Deteniendo';
  }
  if (status === 'completed') {
    return 'Completado';
  }
  if (status === 'stopped') {
    return 'Detenido';
  }
  if (status === 'error') {
    return 'Con error';
  }
  return 'Inactivo';
}

function statusTone(status) {
  if (status === 'running') {
    return 'emerald';
  }
  if (status === 'stopping') {
    return 'amber';
  }
  if (status === 'error') {
    return 'red';
  }
  if (status === 'completed') {
    return 'blue';
  }
  return 'slate';
}

function formatActivityTime(value) {
  if (!value) {
    return '--:--:--';
  }

  return new Intl.DateTimeFormat('es-UY', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  }).format(new Date(value));
}

export default function WarmupPage() {
  const { user } = useAuth();
  const [accounts, setAccounts] = useState([]);
  const [warmupConfig, setWarmupConfig] = useState({
    exists: false,
    settings: EMPTY_WARMUP_SETTINGS,
  });
  const [warmupStatus, setWarmupStatus] = useState({
    status: 'idle',
    summary: {
      accountsTotal: 0,
      accountsCompleted: 0,
      likesCompleted: 0,
      followsCompleted: 0,
      commentsCompleted: 0,
      reelsViewed: 0,
      feedScrolls: 0,
      profilesVisited: 0,
      storiesViewed: 0,
      restarts: 0,
      hardFailures: 0,
      skippedAccounts: 0,
    },
    accounts: [],
    currentAccountUsername: '',
    currentSurface: '',
    lastError: '',
  });
  const [activityEntries, setActivityEntries] = useState([]);
  const [draft, setDraft] = useState(normalizeDraft(EMPTY_WARMUP_SETTINGS));
  const [loadingPage, setLoadingPage] = useState(true);
  const [pageError, setPageError] = useState('');
  const [controlError, setControlError] = useState('');
  const [feedback, setFeedback] = useState('');
  const [isConfigOpen, setIsConfigOpen] = useState(false);
  const [isSavingConfig, setIsSavingConfig] = useState(false);
  const [isTogglingWarmup, setIsTogglingWarmup] = useState(false);
  const logViewportRef = useRef(null);
  const shouldAutoScrollRef = useRef(true);

  const connectedAccounts = useMemo(
    () => accounts.filter((account) => account.isActive !== false && account.loginStatus === 'connected'),
    [accounts]
  );

  const selectedConnectedAccounts = useMemo(() => {
    const selectedIds = new Set(draft.accountIds);
    return connectedAccounts.filter((account) => selectedIds.has(getWarmupAccountId(account)));
  }, [connectedAccounts, draft.accountIds]);

  async function loadSnapshot({ showError = false } = {}) {
    if (!user?.id) {
      return;
    }

    const options = {
      ownerId: user.id,
      email: user.email || '',
    };

    const [accountsResult, configResult, statusResult, activityResult] = await Promise.allSettled([
      listLocalAccounts(options),
      getWarmupConfig(options),
      fetchWarmupStatus(options),
      fetchWarmupActivity(options),
    ]);

    if (accountsResult.status === 'fulfilled') {
      setAccounts(accountsResult.value);
    }

    if (configResult.status === 'fulfilled') {
      setWarmupConfig(configResult.value);
    }

    if (statusResult.status === 'fulfilled') {
      setWarmupStatus(statusResult.value);
    }

    if (activityResult.status === 'fulfilled') {
      setActivityEntries(activityResult.value);
    }

    const resultEntries = [
      {
        result: accountsResult,
        fallbackMessage: 'No se pudieron cargar las cuentas locales para warmup.',
      },
      {
        result: configResult,
        fallbackMessage: 'No se pudo cargar la configuracion local de warmup.',
      },
      {
        result: statusResult,
        fallbackMessage: 'No se pudo cargar el estado local de warmup.',
      },
      {
        result: activityResult,
        fallbackMessage: 'No se pudo cargar la actividad local de warmup.',
      },
    ];
    const firstRejected = resultEntries.find((entry) => entry.result.status === 'rejected');

    if (!firstRejected) {
      setPageError('');
      return;
    }

    if (showError) {
      setPageError(
        formatServiceError(firstRejected.result.reason, firstRejected.fallbackMessage)
      );
    }
  }

  useEffect(() => {
    if (!user?.id) {
      setLoadingPage(false);
      return;
    }

    let mounted = true;

    async function initialize() {
      setLoadingPage(true);
      try {
        await loadSnapshot({ showError: true });
      } finally {
        if (mounted) {
          setLoadingPage(false);
        }
      }
    }

    initialize();

    return () => {
      mounted = false;
    };
  }, [user?.id]);

  useEffect(() => {
    if (!user?.id) {
      return undefined;
    }

    const intervalId = window.setInterval(() => {
      loadSnapshot().catch(() => null);
    }, WARMUP_POLL_MS);

    return () => window.clearInterval(intervalId);
  }, [user?.id]);

  useEffect(() => {
    if (!isConfigOpen) {
      setDraft(normalizeDraft(warmupConfig.settings));
    }
  }, [isConfigOpen, warmupConfig.settings]);

  useEffect(() => {
    const viewport = logViewportRef.current;
    if (!viewport || !shouldAutoScrollRef.current) {
      return;
    }

    viewport.scrollTop = viewport.scrollHeight;
  }, [activityEntries.length]);

  function handleLogScroll() {
    const viewport = logViewportRef.current;
    if (!viewport) {
      return;
    }

    const distanceToBottom = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight;
    shouldAutoScrollRef.current = distanceToBottom < 72;
  }

  function openConfigModal() {
    setControlError('');
    setFeedback('');
    const connectedIds = new Set(connectedAccounts.map((account) => getWarmupAccountId(account)));
    const nextDraft = normalizeDraft(warmupConfig.settings);
    nextDraft.accountIds = nextDraft.accountIds.filter((value) => connectedIds.has(value));
    setDraft(nextDraft);
    setIsConfigOpen(true);
  }

  function closeConfigModal() {
    setIsConfigOpen(false);
  }

  function toggleDraftAccount(accountId) {
    const normalizedId = String(accountId);
    setDraft((current) => {
      const nextIds = current.accountIds.includes(normalizedId)
        ? current.accountIds.filter((value) => value !== normalizedId)
        : [...current.accountIds, normalizedId];

      return {
        ...current,
        accountIds: nextIds,
      };
    });
  }

  function handleDraftChange(event) {
    const { name, value } = event.target;
    setDraft((current) => ({
      ...current,
      [name]: value,
    }));
  }

  function handleBehaviorChange(event) {
    const { checked, name, type, value } = event.target;
    setDraft((current) => ({
      ...current,
      behaviorEngine: {
        ...current.behaviorEngine,
        [name]: type === 'checkbox' ? checked : value,
      },
    }));
  }

  async function handleSaveConfig() {
    setControlError('');
    setFeedback('');

    if (!draft.accountIds.length) {
      setControlError('Selecciona al menos una cuenta conectada para guardar la configuracion.');
      return;
    }

    const payload = {
      accountIds: draft.accountIds,
      durationMinutes: Number(draft.durationMinutes),
      likesPerAccount: Number(draft.likesPerAccount),
      followsPerAccount: Number(draft.followsPerAccount),
      failureThreshold: Number(draft.failureThreshold),
      behaviorEngine: {
        ...draft.behaviorEngine,
        maxProfilesPerAccount: Number(draft.behaviorEngine.maxProfilesPerAccount),
        probabilityViewReels: Number(draft.behaviorEngine.probabilityViewReels),
        probabilityScrollFeed: Number(draft.behaviorEngine.probabilityScrollFeed),
        probabilityOpenProfile: Number(draft.behaviorEngine.probabilityOpenProfile),
        probabilityViewProfilePosts: Number(draft.behaviorEngine.probabilityViewProfilePosts),
        probabilityLike: Number(draft.behaviorEngine.probabilityLike),
        probabilityFollow: Number(draft.behaviorEngine.probabilityFollow),
        probabilityViewStories: Number(draft.behaviorEngine.probabilityViewStories),
        probabilityComment: Number(draft.behaviorEngine.probabilityComment),
        probabilityIdle: Number(draft.behaviorEngine.probabilityIdle),
        minSecondsBetweenActions: Number(draft.behaviorEngine.minSecondsBetweenActions),
        maxSecondsBetweenActions: Number(draft.behaviorEngine.maxSecondsBetweenActions),
        minSecondsViewingReels: Number(draft.behaviorEngine.minSecondsViewingReels),
        maxSecondsViewingReels: Number(draft.behaviorEngine.maxSecondsViewingReels),
        minSecondsInProfile: Number(draft.behaviorEngine.minSecondsInProfile),
        maxSecondsInProfile: Number(draft.behaviorEngine.maxSecondsInProfile),
        maxCommentsPerAccount: Number(draft.behaviorEngine.maxCommentsPerAccount),
        maxFollowsPerAccount: Number(draft.behaviorEngine.maxFollowsPerAccount),
        maxLikesPerAccount: Number(draft.behaviorEngine.maxLikesPerAccount),
        commentTemplates: draft.behaviorEngine.commentTemplatesInput
          .split('\n')
          .map((value) => value.trim())
          .filter(Boolean),
      },
    };

    const numericValues = [
      payload.durationMinutes,
      payload.likesPerAccount,
      payload.followsPerAccount,
      payload.failureThreshold,
      payload.behaviorEngine.maxProfilesPerAccount,
      payload.behaviorEngine.probabilityViewReels,
      payload.behaviorEngine.probabilityScrollFeed,
      payload.behaviorEngine.probabilityOpenProfile,
      payload.behaviorEngine.probabilityViewProfilePosts,
      payload.behaviorEngine.probabilityLike,
      payload.behaviorEngine.probabilityFollow,
      payload.behaviorEngine.probabilityViewStories,
      payload.behaviorEngine.probabilityComment,
      payload.behaviorEngine.probabilityIdle,
      payload.behaviorEngine.minSecondsBetweenActions,
      payload.behaviorEngine.maxSecondsBetweenActions,
      payload.behaviorEngine.minSecondsViewingReels,
      payload.behaviorEngine.maxSecondsViewingReels,
      payload.behaviorEngine.minSecondsInProfile,
      payload.behaviorEngine.maxSecondsInProfile,
      payload.behaviorEngine.maxCommentsPerAccount,
      payload.behaviorEngine.maxFollowsPerAccount,
      payload.behaviorEngine.maxLikesPerAccount,
    ];

    const invalidNumber = numericValues.some(
      (value) => Array.isArray(value) ? false : Number.isNaN(value)
    );

    if (invalidNumber) {
      setControlError('Todos los campos numericos de warmup deben ser validos.');
      return;
    }

    setIsSavingConfig(true);

    try {
      const saved = await saveWarmupConfig(payload, {
        ownerId: user.id,
        email: user.email || '',
      });
      setWarmupConfig(saved);
      setFeedback('Configuracion de warmup guardada localmente en SQLite.');
      setControlError('');
    } catch (error) {
      setControlError(formatServiceError(error, 'No se pudo guardar la configuracion de warmup.'));
    } finally {
      setIsSavingConfig(false);
    }
  }

  async function handleToggleWarmup() {
    setControlError('');
    setFeedback('');
    setIsTogglingWarmup(true);

    try {
      const options = {
        ownerId: user.id,
        email: user.email || '',
      };

      if (warmupStatus.status === 'running' || warmupStatus.status === 'stopping') {
        await stopWarmup(options);
      } else {
        if (!warmupConfig.exists) {
          setControlError('Antes de activar warmup tenes que guardar una configuracion local.');
          setIsTogglingWarmup(false);
          return;
        }
        await startWarmup(options);
      }

      await loadSnapshot();
    } catch (error) {
      setControlError(
        formatServiceError(
          error,
          warmupStatus.status === 'running' || warmupStatus.status === 'stopping'
            ? 'No se pudo detener warmup.'
            : 'No se pudo activar warmup.'
        )
      );
    } finally {
      setIsTogglingWarmup(false);
    }
  }

  return (
    <>
      <div className="space-y-6">
        {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}
        {controlError ? <NoticeBanner tone="red">{controlError}</NoticeBanner> : null}
        {feedback ? <NoticeBanner tone="emerald">{feedback}</NoticeBanner> : null}
        {!warmupConfig.exists && !loadingPage ? (
          <NoticeBanner tone="amber">
            Warmup solo se puede activar cuando ya existe una configuracion guardada localmente.
          </NoticeBanner>
        ) : null}

        <section className="panel-surface">
          <div className="flex flex-col gap-6 lg:flex-row lg:items-start lg:justify-between">
            <div className="space-y-3">
              <div className="flex flex-wrap items-center gap-3">
                <h1 className="text-3xl font-semibold tracking-tight text-slate-950">Warmup</h1>
                <span className={`rounded-full px-3 py-1 text-xs font-semibold ${
                  statusTone(warmupStatus.status) === 'emerald'
                    ? 'bg-emerald-100 text-emerald-700'
                    : statusTone(warmupStatus.status) === 'amber'
                    ? 'bg-amber-100 text-amber-700'
                    : statusTone(warmupStatus.status) === 'red'
                    ? 'bg-red-100 text-red-700'
                    : statusTone(warmupStatus.status) === 'blue'
                    ? 'bg-blue-100 text-blue-700'
                    : 'bg-slate-100 text-slate-700'
                }`}>
                  {formatStatusLabel(warmupStatus.status)}
                </span>
              </div>
              <p className="max-w-3xl text-sm leading-6 text-slate-600">
                Ejecuta calentamiento cuenta por cuenta. Puede usar el modo clasico o el Behavior Engine
                probabilistico para alternar reels, feed, perfiles, likes, follows, historias, pausas y comentarios
                avanzados sin enviar mensajes outbound.
              </p>
            </div>

            <div className="flex flex-wrap gap-3">
              <button
                className="btn-primary"
                disabled={loadingPage || isTogglingWarmup}
                onClick={handleToggleWarmup}
                type="button"
              >
                {warmupStatus.status === 'running' || warmupStatus.status === 'stopping'
                  ? isTogglingWarmup
                    ? 'Deteniendo...'
                    : 'Detener'
                  : isTogglingWarmup
                  ? 'Activando...'
                  : 'Activar'}
              </button>
              <button className="btn-secondary" onClick={openConfigModal} type="button">
                Configurar
              </button>
            </div>
          </div>
        </section>

        <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-4">
          <StatCard
            hint="Cuentas incluidas en la corrida actual"
            label="Cuentas"
            tone="blue"
            value={String(warmupStatus.summary.accountsTotal || 0)}
          />
          <StatCard
            hint="Cuentas ya terminadas u omitidas"
            label="Completadas"
            tone="emerald"
            value={String(warmupStatus.summary.accountsCompleted || 0)}
          />
          <StatCard
            hint="Likes ejecutados durante el warmup"
            label="Likes"
            tone="slate"
            value={String(warmupStatus.summary.likesCompleted || 0)}
          />
          <StatCard
            hint="Follows ejecutados durante el warmup"
            label="Follows"
            tone="amber"
            value={String(warmupStatus.summary.followsCompleted || 0)}
          />
          <StatCard
            hint="Comentarios publicados solo si la opcion avanzada esta activa"
            label="Comentarios"
            tone="slate"
            value={String(warmupStatus.summary.commentsCompleted || 0)}
          />
          <StatCard
            hint="Reels vistos por sesiones dinamicas"
            label="Reels"
            tone="blue"
            value={String(warmupStatus.summary.reelsViewed || 0)}
          />
          <StatCard
            hint="Perfiles visitados desde leads o surfaces"
            label="Perfiles"
            tone="emerald"
            value={String(warmupStatus.summary.profilesVisited || 0)}
          />
          <StatCard
            hint="Historias vistas cuando estuvieron disponibles"
            label="Historias"
            tone="amber"
            value={String(warmupStatus.summary.storiesViewed || 0)}
          />
        </div>

        <section className="panel-surface space-y-6">
          <div className="grid gap-4 lg:grid-cols-[1.1fr_0.9fr]">
            <div className="rounded-[1.75rem] border border-slate-200 bg-slate-50 px-5 py-5">
              <p className="text-xs font-semibold uppercase tracking-[0.18em] text-slate-500">
                Configuracion guardada
              </p>
              <div className="mt-4 grid gap-3 sm:grid-cols-2">
                <div>
                  <p className="text-sm text-slate-500">Duracion</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupConfig.settings.durationMinutes || 0} min
                  </p>
                </div>
                <div>
                  <p className="text-sm text-slate-500">Umbral de fallos</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupConfig.settings.failureThreshold || 0}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-slate-500">Likes por cuenta</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupConfig.settings.likesPerAccount || 0}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-slate-500">Follows por cuenta</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupConfig.settings.followsPerAccount || 0}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-slate-500">Behavior Engine</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupConfig.settings.behaviorEngine?.enabled ? 'Activo' : 'Inactivo'}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-slate-500">Usar leads</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupConfig.settings.behaviorEngine?.useLeads ? 'Si' : 'No'}
                  </p>
                </div>
              </div>
              <p className="mt-4 text-sm text-slate-500">
                Ultima actualizacion: {formatDateTime(warmupConfig.settings.updatedAt)}
              </p>
            </div>

            <div className="rounded-[1.75rem] border border-slate-200 bg-white px-5 py-5">
              <p className="text-xs font-semibold uppercase tracking-[0.18em] text-slate-500">
                Estado actual
              </p>
              <p className="mt-4 text-lg font-semibold text-slate-950">
                {warmupStatus.currentAccountUsername
                  ? `Procesando @${warmupStatus.currentAccountUsername}`
                  : 'Sin cuenta activa'}
              </p>
              <p className="mt-2 text-sm leading-6 text-slate-600">
                {warmupStatus.currentSurface
                  ? `Surface activa: ${warmupStatus.currentSurface}.`
                  : 'El runner todavia no abrio una surface activa.'}
              </p>
              <div className="mt-4 grid gap-3 sm:grid-cols-2">
                <div>
                  <p className="text-sm text-slate-500">Reinicios</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupStatus.summary.restarts || 0}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-slate-500">Fallos duros</p>
                  <p className="mt-1 text-lg font-semibold text-slate-950">
                    {warmupStatus.summary.hardFailures || 0}
                  </p>
                </div>
              </div>
              {warmupStatus.lastError ? (
                <p className="mt-4 text-sm font-medium text-red-600">{warmupStatus.lastError}</p>
              ) : null}
            </div>
          </div>

          <div className="rounded-[1.75rem] border border-slate-200 bg-white px-5 py-5">
            <div className="flex items-center justify-between gap-3">
              <div>
                <h2 className="text-lg font-semibold text-slate-950">Actividad</h2>
                <p className="mt-2 text-sm leading-6 text-slate-600">
                  Registro persistente de la actividad de warmup guardado localmente.
                </p>
              </div>
              <div className="text-sm text-slate-500">
                {activityEntries.length} evento(s)
              </div>
            </div>

            <div
              className="mt-6 h-[420px] overflow-y-auto rounded-[1.5rem] border border-slate-200 bg-slate-950/[0.04] px-4 py-4"
              onScroll={handleLogScroll}
              ref={logViewportRef}
            >
              {activityEntries.length ? (
                <div className="space-y-3">
                  {activityEntries.map((entry) => (
                    <div
                      className="rounded-2xl border border-white/80 bg-white/90 px-4 py-3 shadow-[0_12px_32px_-24px_rgba(15,23,42,0.65)]"
                      key={entry.id}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="flex items-center gap-3">
                          <span className={`rounded-full px-2 py-1 text-xs font-semibold ${
                            entry.level === 'error'
                              ? 'bg-red-100 text-red-700'
                              : entry.level === 'warning'
                              ? 'bg-amber-100 text-amber-700'
                              : 'bg-blue-100 text-blue-700'
                          }`}>
                            {entry.level}
                          </span>
                          <span className="text-sm font-medium text-slate-900">
                            {entry.accountUsername ? `@${entry.accountUsername}` : 'Sistema'}
                          </span>
                        </div>
                        <span className="text-xs font-medium uppercase tracking-[0.16em] text-slate-400">
                          {formatActivityTime(entry.createdAt)}
                        </span>
                      </div>
                      <p className="mt-3 text-sm leading-6 text-slate-700">{entry.message}</p>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="flex h-full min-h-[20rem] items-center justify-center px-6 text-center">
                  <div>
                    <p className="text-base font-semibold text-slate-900">Todavia no hay actividad registrada</p>
                    <p className="mt-2 text-sm leading-6 text-slate-600">
                      Cuando guardes configuracion o inicies warmup, los eventos van a aparecer aca.
                    </p>
                  </div>
                </div>
              )}
            </div>
          </div>
        </section>
      </div>

      {isConfigOpen ? (
        <div className="fixed inset-0 z-50 overflow-y-auto bg-slate-950/45 px-3 py-4 sm:px-6">
          <div className="mx-auto flex max-h-[calc(100dvh-2rem)] w-full max-w-5xl flex-col overflow-hidden rounded-[1.75rem] border border-white/80 bg-white shadow-[0_32px_90px_-48px_rgba(15,23,42,0.8)]">
            <div className="flex shrink-0 items-center justify-between border-b border-slate-200 bg-white px-6 py-5">
              <div>
                <h2 className="text-xl font-semibold text-slate-950">Configurar warmup</h2>
                <p className="mt-1 text-sm text-slate-600">
                  Selecciona cuentas conectadas y defini el ritmo local de la automatizacion.
                </p>
              </div>
              <button className="btn-secondary" onClick={closeConfigModal} type="button">
                Cerrar
              </button>
            </div>

            <div
              className="min-h-0 flex-1 overflow-y-auto overscroll-contain bg-slate-50/70"
              style={{ scrollbarGutter: 'stable' }}
            >
              <div className="grid gap-0 lg:grid-cols-[1.05fr_0.95fr]">
                <div className="border-b border-slate-200 bg-white px-6 py-6 lg:border-b-0 lg:border-r">
                  <p className="text-sm font-semibold text-slate-900">Cuentas conectadas</p>
                  <p className="mt-2 text-sm leading-6 text-slate-600">
                    Solo se muestran cuentas conectadas para evitar guardar una seleccion invalida.
                  </p>

                  <div className="mt-5 max-h-[360px] overflow-y-auto rounded-[1.25rem] border border-slate-200 bg-slate-50 p-3">
                    {connectedAccounts.length ? (
                      <div className="space-y-2">
                        {connectedAccounts.map((account) => {
                          const warmupAccountId = getWarmupAccountId(account);
                          const selected = draft.accountIds.includes(warmupAccountId);
                          return (
                            <label
                              className={`flex cursor-pointer items-center justify-between rounded-2xl border px-4 py-3 transition ${
                                selected
                                  ? 'border-blue-200 bg-blue-50'
                                  : 'border-slate-200 bg-white hover:border-blue-200'
                              }`}
                              key={account.id}
                            >
                              <div>
                                <p className="text-sm font-semibold text-slate-950">@{account.username}</p>
                                <p className="mt-1 text-xs text-slate-500">
                                  Estado local: {account.loginStatus}
                                </p>
                              </div>
                              <input
                                checked={selected}
                                onChange={() => toggleDraftAccount(warmupAccountId)}
                                type="checkbox"
                              />
                            </label>
                          );
                        })}
                      </div>
                    ) : (
                      <div className="flex min-h-[220px] items-center justify-center px-6 text-center">
                        <div>
                          <p className="text-base font-semibold text-slate-900">No hay cuentas conectadas</p>
                          <p className="mt-2 text-sm leading-6 text-slate-600">
                            Conecta cuentas desde el panel de cuentas antes de guardar warmup.
                          </p>
                        </div>
                      </div>
                    )}
                  </div>

                  <p className="mt-4 text-sm text-slate-500">
                    Seleccionadas ahora: {selectedConnectedAccounts.length}
                  </p>
                </div>

                <div className="bg-white px-6 py-6">
                <div className="space-y-4">
                  <FormField label="Tiempo total por cuenta (minutos)">
                    <input
                      className="input-field"
                      min="1"
                      name="durationMinutes"
                      onChange={handleDraftChange}
                      type="number"
                      value={draft.durationMinutes}
                    />
                  </FormField>

                  <FormField label="Cantidad de like por cuenta">
                    <input
                      className="input-field"
                      min="0"
                      name="likesPerAccount"
                      onChange={handleDraftChange}
                      type="number"
                      value={draft.likesPerAccount}
                    />
                  </FormField>

                  <FormField label="Cantidad de follow por cuenta">
                    <input
                      className="input-field"
                      min="0"
                      name="followsPerAccount"
                      onChange={handleDraftChange}
                      type="number"
                      value={draft.followsPerAccount}
                    />
                  </FormField>

                  <FormField label="Umbral de fallos">
                    <input
                      className="input-field"
                      min="1"
                      name="failureThreshold"
                      onChange={handleDraftChange}
                      type="number"
                      value={draft.failureThreshold}
                    />
                  </FormField>
                </div>

                <div className="mt-7 border-t border-slate-200 pt-6">
                  <div className="flex items-start justify-between gap-4">
                    <div>
                      <p className="text-sm font-semibold text-slate-900">Comportamiento dinamico</p>
                      <p className="mt-2 text-sm leading-6 text-slate-600">
                        Selecciona acciones por peso, limites y estado de sesion.
                      </p>
                    </div>
                    <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
                      <input
                        checked={draft.behaviorEngine.enabled}
                        name="enabled"
                        onChange={handleBehaviorChange}
                        type="checkbox"
                      />
                      Activar
                    </label>
                  </div>

                  <div className="mt-5 space-y-4">
                    <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
                      <input
                        checked={draft.behaviorEngine.useLeads}
                        name="useLeads"
                        onChange={handleBehaviorChange}
                        type="checkbox"
                      />
                      Usar leads como fuente de perfiles
                    </label>

                    <FormField label="Cantidad maxima de perfiles a visitar por cuenta">
                      <input
                        className="input-field"
                        min="0"
                        name="maxProfilesPerAccount"
                        onChange={handleBehaviorChange}
                        type="number"
                        value={draft.behaviorEngine.maxProfilesPerAccount}
                      />
                    </FormField>

                    <div className="grid gap-4 sm:grid-cols-2">
                      <FormField label="Prob. ver reels">
                        <input className="input-field" min="0" name="probabilityViewReels" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityViewReels} />
                      </FormField>
                      <FormField label="Prob. scrollear feed">
                        <input className="input-field" min="0" name="probabilityScrollFeed" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityScrollFeed} />
                      </FormField>
                      <FormField label="Prob. abrir perfil">
                        <input className="input-field" min="0" name="probabilityOpenProfile" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityOpenProfile} />
                      </FormField>
                      <FormField label="Prob. mirar posts">
                        <input className="input-field" min="0" name="probabilityViewProfilePosts" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityViewProfilePosts} />
                      </FormField>
                      <FormField label="Prob. like">
                        <input className="input-field" min="0" name="probabilityLike" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityLike} />
                      </FormField>
                      <FormField label="Prob. follow">
                        <input className="input-field" min="0" name="probabilityFollow" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityFollow} />
                      </FormField>
                      <FormField label="Prob. historias">
                        <input className="input-field" min="0" name="probabilityViewStories" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityViewStories} />
                      </FormField>
                      <FormField label="Prob. comentar">
                        <input className="input-field" min="0" name="probabilityComment" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityComment} />
                      </FormField>
                      <FormField label="Prob. pausa/idle">
                        <input className="input-field" min="0" name="probabilityIdle" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.probabilityIdle} />
                      </FormField>
                    </div>

                    <div className="grid gap-4 sm:grid-cols-2">
                      <FormField label="Min seg. entre acciones">
                        <input className="input-field" min="0" name="minSecondsBetweenActions" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.minSecondsBetweenActions} />
                      </FormField>
                      <FormField label="Max seg. entre acciones">
                        <input className="input-field" min="0" name="maxSecondsBetweenActions" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.maxSecondsBetweenActions} />
                      </FormField>
                      <FormField label="Min seg. viendo reels">
                        <input className="input-field" min="1" name="minSecondsViewingReels" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.minSecondsViewingReels} />
                      </FormField>
                      <FormField label="Max seg. viendo reels">
                        <input className="input-field" min="1" name="maxSecondsViewingReels" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.maxSecondsViewingReels} />
                      </FormField>
                      <FormField label="Min seg. en perfil">
                        <input className="input-field" min="1" name="minSecondsInProfile" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.minSecondsInProfile} />
                      </FormField>
                      <FormField label="Max seg. en perfil">
                        <input className="input-field" min="1" name="maxSecondsInProfile" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.maxSecondsInProfile} />
                      </FormField>
                    </div>

                    <div className="grid gap-4 sm:grid-cols-3">
                      <FormField label="Max likes">
                        <input className="input-field" min="0" name="maxLikesPerAccount" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.maxLikesPerAccount} />
                      </FormField>
                      <FormField label="Max follows">
                        <input className="input-field" min="0" name="maxFollowsPerAccount" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.maxFollowsPerAccount} />
                      </FormField>
                      <FormField label="Max comentarios">
                        <input className="input-field" min="0" name="maxCommentsPerAccount" onChange={handleBehaviorChange} type="number" value={draft.behaviorEngine.maxCommentsPerAccount} />
                      </FormField>
                    </div>

                    <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
                      <input
                        checked={draft.behaviorEngine.commentEnabled}
                        name="commentEnabled"
                        onChange={handleBehaviorChange}
                        type="checkbox"
                      />
                      Habilitar comentarios
                    </label>

                    <FormField label="Comentarios rotativos">
                      <textarea
                        className="input-field min-h-[130px]"
                        name="commentTemplatesInput"
                        onChange={handleBehaviorChange}
                        value={draft.behaviorEngine.commentTemplatesInput}
                      />
                    </FormField>

                    <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
                      <input
                        checked={draft.behaviorEngine.openaiCommentsEnabled}
                        name="openaiCommentsEnabled"
                        onChange={handleBehaviorChange}
                        type="checkbox"
                      />
                      Preparar comentarios con OpenAI mas adelante
                    </label>
                  </div>
                </div>

                <div className="sticky bottom-0 -mx-6 mt-6 flex flex-wrap gap-3 border-t border-slate-200 bg-white/95 px-6 py-4 backdrop-blur">
                  <button
                    className="btn-primary"
                    disabled={isSavingConfig}
                    onClick={handleSaveConfig}
                    type="button"
                  >
                    {isSavingConfig ? 'Guardando...' : 'Guardar'}
                  </button>
                  <button className="btn-secondary" onClick={closeConfigModal} type="button">
                    Cerrar
                  </button>
                </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
