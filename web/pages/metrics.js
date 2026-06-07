import { useEffect, useMemo, useState } from 'react';
import Badge from '../components/Badge';
import EmptyState from '../components/EmptyState';
import NoticeBanner from '../components/NoticeBanner';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import {
  fetchCampaignStatus,
  fetchDailyMetrics,
  formatServiceError,
  getLocalAgentBaseUrl,
} from '../lib/localAgentClient';

const ARGENTINA_TIMEZONE = 'America/Argentina/Buenos_Aires';
const POLL_INTERVAL_MS = 5000;
const RANGE_PRESETS = [
  { id: 'today', label: 'Hoy', days: 1 },
  { id: '7d', label: '7 dias', days: 7 },
  { id: '14d', label: '14 dias', days: 14 },
  { id: '30d', label: '30 dias', days: 30 },
  { id: 'custom', label: 'Personalizado', days: null },
];
const WEEKDAYS = [
  { id: 1, shortLabel: 'L', label: 'Lunes' },
  { id: 2, shortLabel: 'M', label: 'Martes' },
  { id: 3, shortLabel: 'M', label: 'Miercoles' },
  { id: 4, shortLabel: 'J', label: 'Jueves' },
  { id: 5, shortLabel: 'V', label: 'Viernes' },
  { id: 6, shortLabel: 'S', label: 'Sabado' },
  { id: 7, shortLabel: 'D', label: 'Domingo' },
];
const CLEANUP_CONFIRMATION =
  'Esto va a borrar los registros locales anteriores a los ultimos 30 dias. No afecta los leads, solo el historial local de metricas.';

function getArgentinaTodayKey() {
  const parts = new Intl.DateTimeFormat('en-CA', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    timeZone: ARGENTINA_TIMEZONE,
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
}

function addDays(dayKey, amount) {
  const [year, month, day] = String(dayKey || '').split('-').map((value) => Number(value));
  if (!year || !month || !day) {
    return getArgentinaTodayKey();
  }
  const date = new Date(Date.UTC(year, month - 1, day + amount));
  return date.toISOString().slice(0, 10);
}

function getPresetDateRange(presetId) {
  const today = getArgentinaTodayKey();
  const preset = RANGE_PRESETS.find((item) => item.id === presetId);
  const days = preset?.days || 1;
  return {
    from: addDays(today, -(days - 1)),
    to: today,
  };
}

function getWeekdayValues(mode, manualWeekdays) {
  if (mode === 'business') {
    return [1, 2, 3, 4, 5];
  }
  if (mode === 'weekend') {
    return [6, 7];
  }
  if (mode === 'manual') {
    return [...manualWeekdays].sort((a, b) => a - b);
  }
  return [];
}

function buildMetricsQuery(range, weekdays) {
  const params = new URLSearchParams({
    from: range.from,
    to: range.to,
  });
  if (weekdays.length) {
    params.set('weekdays', weekdays.join(','));
  }
  return params.toString();
}

async function readLocalAgentError(response) {
  try {
    const payload = await response.json();
    return (
      payload?.detail?.message ||
      payload?.detail ||
      payload?.message ||
      `Local agent request failed (${response.status}).`
    );
  } catch (_) {
    return `Local agent request failed (${response.status}).`;
  }
}

async function fetchDmEventsRange(query) {
  const response = await fetch(`${getLocalAgentBaseUrl()}/metrics/dm-events?${query}`);
  if (!response.ok) {
    throw new Error(await readLocalAgentError(response));
  }
  return response.json();
}

function downloadBlob(blob, filename) {
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
}

function formatTime(value) {
  if (!value) {
    return '--:--:--';
  }

  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return '--:--:--';
  }

  return new Intl.DateTimeFormat('es-AR', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
    timeZone: ARGENTINA_TIMEZONE,
  }).format(parsed);
}

function formatDate(value) {
  if (!value) {
    return '--/--/----';
  }

  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return '--/--/----';
  }

  return new Intl.DateTimeFormat('es-AR', {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
    timeZone: ARGENTINA_TIMEZONE,
  }).format(parsed);
}

function formatHandle(value, fallback) {
  const normalized = String(value || '').trim().replace(/^@+/, '');
  if (!normalized) {
    return fallback;
  }
  return `@${normalized}`;
}

function isMissingDailyMetricsEndpoint(error) {
  const message = String(error?.message || '').trim().toLowerCase();
  return message === 'not found' || message.includes('(404)');
}

function getEventStatusMeta(status) {
  const normalized = String(status || '').trim().toLowerCase();
  if (normalized === 'sent' || normalized === 'already_sent') {
    return { label: 'Enviado', tone: 'emerald', showDetail: false };
  }
  if (normalized === 'pending_confirmation') {
    return { label: 'Pendiente', tone: 'amber', showDetail: true };
  }
  if (normalized === 'already_pending_confirmation') {
    return { label: 'Omitido', tone: 'slate', showDetail: true };
  }
  return { label: 'Fallido', tone: 'red', showDetail: true };
}

export default function MetricsPage() {
  const { user } = useAuth();
  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [cleaning, setCleaning] = useState(false);
  const [pageError, setPageError] = useState('');
  const [actionNotice, setActionNotice] = useState('');
  const [compatibilityNotice, setCompatibilityNotice] = useState('');
  const [metrics, setMetrics] = useState({
    messagesSentToday: 0,
    messagesFailedToday: 0,
    events: [],
  });
  const [rangePreset, setRangePreset] = useState('today');
  const [customRange, setCustomRange] = useState(() => getPresetDateRange('today'));
  const [weekdayMode, setWeekdayMode] = useState('all');
  const [manualWeekdays, setManualWeekdays] = useState([1, 2, 3, 4, 5]);
  const selectedRange = useMemo(
    () => (rangePreset === 'custom' ? customRange : getPresetDateRange(rangePreset)),
    [customRange, rangePreset]
  );
  const selectedWeekdays = useMemo(
    () => getWeekdayValues(weekdayMode, manualWeekdays),
    [manualWeekdays, weekdayMode]
  );
  const metricsQuery = useMemo(
    () => buildMetricsQuery(selectedRange, selectedWeekdays),
    [selectedRange, selectedWeekdays]
  );

  useEffect(() => {
    let cancelled = false;

    async function loadMetrics() {
      if (!user?.id) {
        if (!cancelled) {
          setMetrics({
            messagesSentToday: 0,
            messagesFailedToday: 0,
            events: [],
          });
          setLoading(false);
        }
        return;
      }

      if (!selectedRange.from || !selectedRange.to || selectedRange.from > selectedRange.to) {
        if (!cancelled) {
          setPageError('Selecciona un rango de fechas valido.');
          setLoading(false);
        }
        return;
      }

      try {
        let payload;

        try {
          const [rangePayload, campaignStatus] = await Promise.all([
            fetchDmEventsRange(metricsQuery),
            fetchCampaignStatus({
              ownerId: user.id,
              email: user.email,
            }).catch(() => null),
          ]);
          payload = {
            ...rangePayload,
            messagesSentToday: Number(campaignStatus?.daily?.messagesSentToday || 0),
            messagesFailedToday: Number(campaignStatus?.daily?.messagesFailedToday || 0),
          };
          if (!cancelled) {
            setCompatibilityNotice('');
          }
        } catch (error) {
          if (!isMissingDailyMetricsEndpoint(error)) {
            throw error;
          }

          const [dailyPayload, campaignStatus] = await Promise.all([
            fetchDailyMetrics({
              ownerId: user.id,
              email: user.email,
            }).catch(() => null),
            fetchCampaignStatus({
              ownerId: user.id,
              email: user.email,
            }),
          ]);
          payload = dailyPayload || {
            messagesSentToday: Number(campaignStatus?.daily?.messagesSentToday || 0),
            messagesFailedToday: Number(campaignStatus?.daily?.messagesFailedToday || 0),
            events: [],
          };

          if (!cancelled) {
            setCompatibilityNotice(
              'El agente local que esta corriendo todavia no expone el detalle filtrable. Ya te mostramos los totales de hoy, pero para rango, CSV y limpieza hace falta reiniciarlo o actualizarlo.'
            );
          }
        }

        if (!cancelled) {
          setMetrics({
            messagesSentToday: Number(payload?.messagesSentToday || 0),
            messagesFailedToday: Number(payload?.messagesFailedToday || 0),
            events: Array.isArray(payload?.events) ? payload.events : [],
          });
          setPageError('');
        }
      } catch (error) {
        if (!cancelled) {
          setPageError(formatServiceError(error, 'No se pudieron cargar las metricas del rango.'));
          setCompatibilityNotice('');
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }

    loadMetrics();
    const intervalId = window.setInterval(loadMetrics, POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
    };
  }, [metricsQuery, selectedRange.from, selectedRange.to, user?.email, user?.id]);

  async function handleExportCsv() {
    if (!selectedRange.from || !selectedRange.to || selectedRange.from > selectedRange.to) {
      setPageError('Selecciona un rango de fechas valido.');
      return;
    }

    setExporting(true);
    setPageError('');
    try {
      const response = await fetch(
        `${getLocalAgentBaseUrl()}/metrics/dm-events/export?${metricsQuery}`
      );
      if (!response.ok) {
        throw new Error(await readLocalAgentError(response));
      }
      const blob = await response.blob();
      downloadBlob(blob, `dm-events-${selectedRange.from}-to-${selectedRange.to}.csv`);
      setActionNotice('CSV generado con los envios del rango seleccionado.');
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo exportar el CSV.'));
    } finally {
      setExporting(false);
    }
  }

  async function handleCleanup() {
    if (!window.confirm(CLEANUP_CONFIRMATION)) {
      return;
    }

    setCleaning(true);
    setPageError('');
    try {
      const response = await fetch(`${getLocalAgentBaseUrl()}/metrics/cleanup`, {
        method: 'POST',
      });
      if (!response.ok) {
        throw new Error(await readLocalAgentError(response));
      }
      const payload = await response.json();
      setActionNotice(
        `Limpieza lista: ${Number(payload?.deletedDmEvents || 0)} eventos y ${Number(
          payload?.deletedDailyMetrics || 0
        )} metricas diarias anteriores a ${payload?.cutoffDayKey || 'la fecha limite'}.`
      );
      const refreshed = await fetchDmEventsRange(metricsQuery);
      setMetrics((current) => ({
        messagesSentToday: current.messagesSentToday,
        messagesFailedToday: current.messagesFailedToday,
        events: Array.isArray(refreshed?.events) ? refreshed.events : [],
      }));
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo limpiar el historial local.'));
    } finally {
      setCleaning(false);
    }
  }

  function toggleManualWeekday(dayId) {
    setManualWeekdays((current) => {
      if (current.includes(dayId)) {
        if (current.length === 1) {
          return current;
        }
        return current.filter((value) => value !== dayId);
      }
      return [...current, dayId].sort((a, b) => a - b);
    });
  }

  return (
    <div className="space-y-6">
      {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}
      {actionNotice ? <NoticeBanner tone="emerald">{actionNotice}</NoticeBanner> : null}
      {compatibilityNotice ? <NoticeBanner tone="blue">{compatibilityNotice}</NoticeBanner> : null}

      <div className="grid gap-6 md:grid-cols-2">
        <StatCard
          label="Mensajes enviados hoy"
          tone="emerald"
          value={String(metrics.messagesSentToday)}
          hint="Conteo global local entre todas las cuentas que enviaron hoy."
        />
        <StatCard
          label="Mensajes fallidos hoy"
          tone="amber"
          value={String(metrics.messagesFailedToday)}
          hint="Solo cuenta errores reales; los envios pendientes de confirmacion no se mezclan aca."
        />
      </div>

      <section className="panel-surface">
        <div className="border-b border-slate-200 pb-5">
          <div>
            <h3 className="text-lg font-semibold text-slate-950">Detalle filtrable</h3>
            <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-600">
              Cada fila muestra que cuenta intento escribirle a que username.
            </p>
          </div>

          <div className="mt-5 flex flex-col gap-4 xl:flex-row xl:items-end xl:justify-between">
            <div className="space-y-3">
              <div className="flex flex-wrap gap-2">
                {RANGE_PRESETS.map((preset) => (
                  <button
                    className={`filter-chip ${rangePreset === preset.id ? 'filter-chip-active' : ''}`}
                    key={preset.id}
                    onClick={() => setRangePreset(preset.id)}
                    type="button"
                  >
                    {preset.label}
                  </button>
                ))}
              </div>

              {rangePreset === 'custom' ? (
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className="space-y-1">
                    <span className="label-text">Desde</span>
                    <input
                      className="input-field"
                      max={customRange.to || undefined}
                      onChange={(event) =>
                        setCustomRange((current) => ({ ...current, from: event.target.value }))
                      }
                      type="date"
                      value={customRange.from}
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="label-text">Hasta</span>
                    <input
                      className="input-field"
                      min={customRange.from || undefined}
                      onChange={(event) =>
                        setCustomRange((current) => ({ ...current, to: event.target.value }))
                      }
                      type="date"
                      value={customRange.to}
                    />
                  </label>
                </div>
              ) : null}

              <div className="flex flex-col gap-3 lg:flex-row lg:items-center">
                <select
                  className="select-field max-w-xs"
                  onChange={(event) => setWeekdayMode(event.target.value)}
                  value={weekdayMode}
                >
                  <option value="all">Todos los dias</option>
                  <option value="business">Lunes a viernes</option>
                  <option value="weekend">Fines de semana</option>
                  <option value="manual">Seleccion manual</option>
                </select>

                {weekdayMode === 'manual' ? (
                  <div className="flex flex-wrap gap-2">
                    {WEEKDAYS.map((day) => (
                      <label
                        className={`filter-chip cursor-pointer ${
                          manualWeekdays.includes(day.id) ? 'filter-chip-active' : ''
                        }`}
                        key={day.id}
                        title={day.label}
                      >
                        <input
                          checked={manualWeekdays.includes(day.id)}
                          className="sr-only"
                          onChange={() => toggleManualWeekday(day.id)}
                          type="checkbox"
                        />
                        {day.shortLabel}
                      </label>
                    ))}
                  </div>
                ) : null}
              </div>
            </div>

            <div className="flex flex-wrap gap-2">
              <button
                className="btn-secondary"
                disabled={loading || exporting}
                onClick={handleExportCsv}
                type="button"
              >
                {exporting ? 'Generando...' : 'CSV'}
              </button>
              <button
                className="btn-danger"
                disabled={cleaning}
                onClick={handleCleanup}
                type="button"
              >
                {cleaning ? 'Limpiando...' : 'Limpiar'}
              </button>
            </div>
          </div>
        </div>

        <div className="mt-6">
          {loading ? (
            <NoticeBanner tone="blue">Cargando metricas locales...</NoticeBanner>
          ) : metrics.events.length ? (
            <div className="overflow-x-auto">
              <div className="min-w-[820px] overflow-hidden rounded-3xl border border-slate-200">
                <div className="grid grid-cols-[120px_110px_minmax(0,1fr)_minmax(0,1fr)_120px] gap-4 bg-slate-50 px-5 py-3 text-xs font-semibold uppercase tracking-[0.18em] text-slate-500">
                  <span>Fecha</span>
                  <span>Hora</span>
                  <span>Cuenta</span>
                  <span>Username</span>
                  <span>Estado</span>
                </div>
                <div className="divide-y divide-slate-200 bg-white">
                  {metrics.events.map((event) => {
                    const statusMeta = getEventStatusMeta(event.status);

                    return (
                      <div
                        className="grid grid-cols-[120px_110px_minmax(0,1fr)_minmax(0,1fr)_120px] gap-4 px-5 py-4 text-sm text-slate-700"
                        key={event.id}
                      >
                        <span className="font-medium text-slate-500">
                          {formatDate(event.timestamp)}
                        </span>
                        <span className="font-medium text-slate-500">
                          {formatTime(event.timestamp)}
                        </span>
                        <span className="truncate font-semibold text-slate-950">
                          {formatHandle(event.accountUsername, 'Sin cuenta')}
                        </span>
                        <div className="min-w-0">
                          <p className="truncate font-medium text-slate-950">
                            {formatHandle(event.leadUsername, 'Sin username')}
                          </p>
                          {statusMeta.showDetail && event.failureDetail ? (
                            <p className="mt-1 truncate text-xs text-slate-500">
                              {event.failureDetail}
                            </p>
                          ) : null}
                        </div>
                        <div>
                          <Badge tone={statusMeta.tone}>{statusMeta.label}</Badge>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            </div>
          ) : (
            <EmptyState
              title="No hay actividad en este rango"
              description="Cuando las cuentas envien DMs dentro de los filtros seleccionados vas a ver aca el detalle por cuenta y username."
            />
          )}
        </div>
      </section>
    </div>
  );
}
