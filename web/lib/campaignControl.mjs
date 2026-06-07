const START_SUCCESS_STATUSES = new Set(['started', 'running']);
const STOP_UI_STATUSES = new Set(['stopped', 'idle']);

const START_ERROR_MESSAGE_MAP = new Map([
  ['no free leads', 'No hay leads libres para iniciar la campana.'],
  ['no message variants', 'No hay mensajes cargados para iniciar la campana.'],
  [
    'missing workspace owner id',
    'No se pudo resolver el owner_id del workspace. Volve a iniciar sesion e intenta de nuevo.',
  ],
  [
    'no runtime accounts available',
    'No hay cuentas runtime disponibles para iniciar la campana. Revisa el estado de las cuentas y los logs previos.',
  ],
  [
    'no local campaign accounts matched the current selection.',
    'No hay cuentas locales disponibles para iniciar la campana con la seleccion actual.',
  ],
  [
    'no accounts available to start campaign',
    'No hay cuentas disponibles para iniciar la campana.',
  ],
]);

function readDetail(value) {
  if (!value) {
    return '';
  }

  if (typeof value === 'string') {
    return value.trim();
  }

  if (typeof value?.message === 'string' && value.message.trim()) {
    return value.message.trim();
  }

  if (typeof value?.detail === 'string' && value.detail.trim()) {
    return value.detail.trim();
  }

  if (typeof value?.error === 'string' && value.error.trim()) {
    return value.error.trim();
  }

  return '';
}

function readStatus(payload) {
  return String(payload?.status || '')
    .trim()
    .toLowerCase();
}

function getLocalDataStartErrorMessage(detail) {
  const normalized = detail.toLowerCase();

  if (
    normalized.includes('client_user_id') ||
    normalized.includes('auth_user_id') ||
    normalized.includes('current scope')
  ) {
    return 'No se pudo resolver el workspace activo. Volve a iniciar sesion e intenta de nuevo.';
  }

  if (normalized.includes('workspace settings') || normalized.includes('workspace_settings')) {
    return 'No se pudo leer la configuracion local del workspace para iniciar la campana.';
  }

  if (normalized.includes('message variants') || normalized.includes('message_variants')) {
    return 'No se pudieron leer las plantillas locales de mensaje para iniciar la campana.';
  }

  if (normalized.includes('leads')) {
    return 'No se pudieron leer los leads libres locales para iniciar la campana.';
  }

  return 'No se pudieron cargar los datos locales de la campana. Revisa el agente local y la base SQLite.';
}

export function isStartCampaignAccepted(payload) {
  return START_SUCCESS_STATUSES.has(readStatus(payload));
}

export function getStopCampaignUiStatus(payload) {
  const status = readStatus(payload);
  return STOP_UI_STATUSES.has(status) ? status : null;
}

export function getStartCampaignErrorMessage(payload) {
  const detail = readDetail(payload);

  if (!detail) {
    return 'No se pudo iniciar la campana.';
  }

  const normalized = detail.toLowerCase();
  if (START_ERROR_MESSAGE_MAP.has(normalized)) {
    return START_ERROR_MESSAGE_MAP.get(normalized);
  }

  if (
    normalized.startsWith('local data request failed') ||
    normalized.startsWith('local data returned invalid json') ||
    normalized.startsWith('unexpected local data response')
  ) {
    return getLocalDataStartErrorMessage(detail);
  }

  return detail;
}
