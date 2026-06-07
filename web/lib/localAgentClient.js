const DEFAULT_AGENT_BASE_URL =
  process.env.NEXT_PUBLIC_LOCAL_AGENT_URL || 'https://127.0.0.1:43125';
const GENERIC_SERVICE_ERROR_PATTERNS = [
  /^local agent request failed(?:\s*\(\d+\))?\.?$/i,
  /^failed to fetch$/i,
  /^networkerror when attempting to fetch resource\.?$/i,
];
const OWNER_SYNC_CACHE_WINDOW_MS = 5000;
const DEVICE_SCOPE_STORAGE_KEY = 'insta_cli_agent_device_id';
const VALID_PROXY_PROTOCOLS = new Set(['http', 'https', 'socks4', 'socks5']);
let ownerSyncState = {
  key: '',
  promise: null,
  lastSuccessAt: 0,
};

function normalizeProxyProtocol(value = '') {
  const protocol = String(value || 'http').trim().toLowerCase().replace(/:\/\/$/, '').replace(/:$/, '');
  if (protocol === 'socks') {
    return 'socks5';
  }
  return VALID_PROXY_PROTOCOLS.has(protocol) ? protocol : 'http';
}

function parseProxyEndpoint({ host = '', port = '', protocol = '' } = {}) {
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
    port: normalizedPort === '' || normalizedPort === null || normalizedPort === undefined ? null : Number(normalizedPort),
    protocol: normalizedProtocol,
  };
}

function normalizeOptionalId(value) {
  if (value === null || value === undefined) {
    return null;
  }

  const normalized = String(value).trim();
  return normalized && normalized !== '0' ? normalized : null;
}

function sanitizeLoginStatus(value) {
  if (value === 'blocked') {
    return 'challenge';
  }
  if (value === 'connected' || value === 'challenge' || value === 'disconnected') {
    return value;
  }
  return 'disconnected';
}

function buildAgentUrl(path) {
  return `${DEFAULT_AGENT_BASE_URL}${path}`;
}

export function getLocalAgentBaseUrl() {
  return DEFAULT_AGENT_BASE_URL;
}

export function formatServiceError(error, fallbackMessage) {
  if (typeof error?.message === 'string' && error.message.trim()) {
    const message = error.message.trim();
    if (GENERIC_SERVICE_ERROR_PATTERNS.some((pattern) => pattern.test(message))) {
      return fallbackMessage;
    }
    return message;
  }

  return fallbackMessage;
}

function extractErrorMessage(value) {
  if (!value) {
    return '';
  }

  if (typeof value === 'string') {
    return value.trim();
  }

  if (Array.isArray(value)) {
    const parts = value
      .map((item) => extractErrorMessage(item))
      .filter((item) => typeof item === 'string' && item.trim());
    return parts.join(' | ');
  }

  if (typeof value === 'object') {
    if (typeof value.message === 'string' && value.message.trim()) {
      return value.message.trim();
    }
    if (typeof value.msg === 'string' && value.msg.trim()) {
      const location = Array.isArray(value.loc) ? value.loc.join('.') : '';
      return location ? `${location}: ${value.msg.trim()}` : value.msg.trim();
    }
    if (typeof value.detail === 'string' && value.detail.trim()) {
      return value.detail.trim();
    }
    if (value.detail) {
      return extractErrorMessage(value.detail);
    }
  }

  return '';
}

async function parseJsonSafely(response) {
  try {
    return await response.json();
  } catch (_) {
    return null;
  }
}

async function request(path, { method = 'GET', body, signal } = {}) {
  const headers = {};
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }

  const response = await fetch(buildAgentUrl(path), {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
    signal,
  });

  const payload = await parseJsonSafely(response);

  if (!response.ok) {
    throw new Error(
      extractErrorMessage(payload?.detail) ||
        extractErrorMessage(payload?.message) ||
        `Local agent request failed (${response.status}).`
    );
  }

  return payload;
}

function normalizeOwnerSyncOptions(options = {}) {
  if (typeof options === 'string' || typeof options === 'number') {
    return {
      ownerId: String(options).trim(),
      email: '',
    };
  }

  const ownerId = String(options?.ownerId || options?.owner_id || options?.id || '').trim();
  const email = String(options?.email || '').trim();
  return {
    ownerId,
    email,
  };
}

async function ensureLocalAgentOwner(options = {}) {
  const { ownerId, email } = normalizeOwnerSyncOptions(options);
  if (!ownerId) {
    return null;
  }

  const syncKey = `${ownerId}|${email}`;
  const now = Date.now();
  if (
    ownerSyncState.key === syncKey &&
    ownerSyncState.lastSuccessAt &&
    now - ownerSyncState.lastSuccessAt < OWNER_SYNC_CACHE_WINDOW_MS
  ) {
    return null;
  }

  if (ownerSyncState.key === syncKey && ownerSyncState.promise) {
    return ownerSyncState.promise;
  }

  const syncPromise = request('/api/setup/owner', {
    method: 'POST',
    body: {
      owner_id: ownerId,
      email: email || undefined,
    },
  })
    .then((payload) => {
      ownerSyncState = {
        key: syncKey,
        promise: null,
        lastSuccessAt: Date.now(),
      };
      return payload;
    })
    .catch((error) => {
      if (ownerSyncState.key === syncKey) {
        ownerSyncState = {
          key: '',
          promise: null,
          lastSuccessAt: 0,
        };
      }
      throw error;
    });

  ownerSyncState = {
    key: syncKey,
    promise: syncPromise,
    lastSuccessAt: ownerSyncState.key === syncKey ? ownerSyncState.lastSuccessAt : 0,
  };

  return syncPromise;
}

function mapAccount(row) {
  return {
    id: String(row.id ?? row.local_account_id),
    localAccountId: row.local_account_id ?? null,
    accountUuid: row.account_uuid || '',
    username: row.instagram_username || '',
    normalizedUsername: row.normalized_username || row.instagram_username || '',
    profileKey: row.profile_key || '',
    profileStatus: row.profile_status || 'missing',
    profileExists: Boolean(row.profile_exists),
    profileMatchesUsername: Boolean(row.profile_matches_username),
    cookiesFileExists: Boolean(row.cookies_file_exists),
    sessionStateFileExists: Boolean(row.session_state_file_exists),
    isActive: row.is_active !== false,
    assignedProxyId:
      row.assigned_proxy_id === null || row.assigned_proxy_id === undefined
        ? null
        : String(row.assigned_proxy_id),
    assignedProxyLabel: row.assigned_proxy_label || '',
    proxyStatus: row.proxy_status || (row.assigned_proxy_id ? 'assigned' : 'local'),
    proxyIsPoolProxy: Boolean(row.proxy_is_pool_proxy),
    proxyOwnedByAccountId:
      row.proxy_owned_by_account_id === null || row.proxy_owned_by_account_id === undefined
        ? null
        : String(row.proxy_owned_by_account_id),
    loginStatus: sanitizeLoginStatus(row.login_status),
    statusDetail: row.status_detail || '',
    loginJobState: row.login_job_state || 'idle',
    loginRequestedAt: row.login_requested_at || null,
    lastLoginAttemptAt: row.last_login_attempt_at || null,
    lastLoginResultAt: row.last_login_result_at || null,
    healthScore: Number(row.health_score || row.healthScore || 100),
    cooldownUntil: row.cooldown_until || row.cooldownUntil || null,
    cooldownReason: row.cooldown_reason || row.cooldownReason || '',
    inCooldown: Boolean(row.in_cooldown || row.inCooldown),
    cooldownRemainingSeconds: Number(
      row.cooldown_remaining_seconds || row.cooldownRemainingSeconds || 0
    ),
    restrictionCount: Number(row.restriction_count || row.restrictionCount || 0),
    lastRestrictionType: row.last_restriction_type || row.lastRestrictionType || '',
    lastRestrictionAt: row.last_restriction_at || row.lastRestrictionAt || null,
    readiness: mapReadiness(row.readiness),
    hasPassword: Boolean(row.has_password),
    hasTotp: Boolean(row.has_totp),
    hasProxy: Boolean(row.has_proxy),
    createdAt: row.created_at || null,
    updatedAt: row.updated_at || null,
  };
}

function mapReadiness(row) {
  if (!row || typeof row !== 'object') {
    return {
      status: 'not_ready',
      summary: '',
      checkedAt: null,
      hasRuntimeSnapshot: false,
      hasSessionCookies: false,
      hasSessionStorageState: false,
      fingerprintStatus: 'unchecked',
      fingerprintSummary: '',
      fingerprintMismatches: [],
      blockers: [],
      warnings: [],
      expectedFingerprint: {
        profileKey: '',
        locale: '',
        timezoneId: '',
        userAgent: '',
      },
      observedFingerprint: {
        userAgent: '',
        locale: '',
        timezoneId: '',
        source: 'unchecked',
      },
    };
  }

  return {
    status: row.status || 'not_ready',
    summary: row.summary || '',
    checkedAt: row.checked_at || row.checkedAt || null,
    hasRuntimeSnapshot: Boolean(row.has_runtime_snapshot ?? row.hasRuntimeSnapshot),
    hasSessionCookies: Boolean(row.has_session_cookies ?? row.hasSessionCookies),
    hasSessionStorageState: Boolean(
      row.has_session_storage_state ?? row.hasSessionStorageState
    ),
    fingerprintStatus: row.fingerprint_status || row.fingerprintStatus || 'unchecked',
    fingerprintSummary: row.fingerprint_summary || row.fingerprintSummary || '',
    fingerprintMismatches: row.fingerprint_mismatches || row.fingerprintMismatches || [],
    blockers: row.blockers || [],
    warnings: row.warnings || [],
    expectedFingerprint: {
      profileKey:
        row.expected_fingerprint?.profile_key || row.expectedFingerprint?.profileKey || '',
      locale: row.expected_fingerprint?.locale || row.expectedFingerprint?.locale || '',
      timezoneId:
        row.expected_fingerprint?.timezone_id || row.expectedFingerprint?.timezoneId || '',
      userAgent:
        row.expected_fingerprint?.user_agent || row.expectedFingerprint?.userAgent || '',
    },
    observedFingerprint: {
      userAgent:
        row.observed_fingerprint?.user_agent || row.observedFingerprint?.userAgent || '',
      locale: row.observed_fingerprint?.locale || row.observedFingerprint?.locale || '',
      timezoneId:
        row.observed_fingerprint?.timezone_id || row.observedFingerprint?.timezoneId || '',
      source: row.observed_fingerprint?.source || row.observedFingerprint?.source || 'unchecked',
    },
  };
}

function mapProxy(row) {
  return {
    id: String(row.id ?? row.local_proxy_id),
    localProxyId: row.local_proxy_id ?? null,
    host: row.host || '',
    port: Number(row.port),
    username: row.username || '',
    protocol: row.protocol || 'http',
    label: row.label || '',
    isPoolProxy: Boolean(row.is_pool_proxy),
    ownedByAccountId:
      row.owned_by_account_id === null || row.owned_by_account_id === undefined
        ? null
        : String(row.owned_by_account_id),
    hasPassword: Boolean(row.has_password),
    assignedAccountCount: Number(row.assigned_account_count || 0),
    createdAt: row.created_at || null,
    updatedAt: row.updated_at || null,
  };
}

function mapImportResult(result) {
  return {
    totalRows: result?.total_rows || 0,
    createdCount: result?.created_count || 0,
    updatedCount: result?.updated_count || 0,
    skippedCount: result?.skipped_count || 0,
    invalidCount: 0,
    invalidRows: [],
    skipped: (result?.skipped || []).map((item) => ({
      rowNumber: item.rowNumber ?? item.row_number,
      row: item.row ?? item.rowNumber ?? item.row_number,
      error: item.error || '',
      assignedToAccountId:
        item.assigned_to_account_id === null || item.assigned_to_account_id === undefined
          ? null
          : Number(item.assigned_to_account_id),
      reason: item.reason,
    })),
  };
}

function syncAgentDeviceScope(payload) {
  const deviceId = String(payload?.device_id || payload?.deviceId || '').trim();
  if (!deviceId || typeof window === 'undefined') {
    return;
  }

  const previousDeviceId = String(window.sessionStorage.getItem(DEVICE_SCOPE_STORAGE_KEY) || '').trim();
  if (previousDeviceId && previousDeviceId !== deviceId) {
    for (const key of Object.keys(window.sessionStorage)) {
      if (key.startsWith('insta_cli_')) {
        window.sessionStorage.removeItem(key);
      }
    }
  }

  window.sessionStorage.setItem(DEVICE_SCOPE_STORAGE_KEY, deviceId);
}

export async function checkLocalAgentStatus({ signal, ownerId, email } = {}) {
  await ensureLocalAgentOwner({ ownerId, email });
  const payload = await request('/status', { signal });
  syncAgentDeviceScope(payload);
  return payload;
}

export async function syncLocalAgentOwner(ownerId, email) {
  return ensureLocalAgentOwner({ ownerId, email });
}

export async function listAccounts(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/accounts');
  return (payload?.accounts || []).map(mapAccount);
}

export async function saveAccount(values, options = {}) {
  await ensureLocalAgentOwner(options);
  const inlineProxy = values.proxy ? parseProxyEndpoint(values.proxy) : null;
  const body = {
    instagram_username: values.username?.trim() || '',
    password: values.password || '',
    secret_totp: values.secretTotp?.trim() || '',
    assigned_proxy_id: normalizeOptionalId(values.assignedProxyId),
    proxy: values.proxy
      ? {
          host: inlineProxy.host,
          port: Number(inlineProxy.port),
          username: values.proxy.username?.trim() || '',
          password: values.proxy.password || '',
          protocol: inlineProxy.protocol,
        }
      : null,
  };
  if (values.isActive !== undefined) {
    body.is_active = Boolean(values.isActive);
  }

  const payload = values.id
    ? await request(`/accounts/${values.id}`, { method: 'PUT', body })
    : await request('/accounts', { method: 'POST', body });

  return mapAccount(payload.account);
}

export async function deleteAccount(id, options = {}) {
  await ensureLocalAgentOwner(options);
  await request(`/accounts/${id}`, { method: 'DELETE' });
}

export async function deleteAccounts(accountIds, options = {}) {
  await ensureLocalAgentOwner(options);
  const normalizedIds = [...new Set((accountIds || []).map((value) => String(value).trim()).filter(Boolean))];
  const payload = await request('/accounts/delete', {
    method: 'POST',
    body: {
      accountIds: normalizedIds,
      account_ids: normalizedIds,
    },
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || normalizedIds.length),
    deletedCount: Number(payload?.deleted_count || payload?.deletedCount || 0),
    deletedIds: (payload?.deleted_ids || payload?.deletedIds || []).map((value) => String(value)),
    failures: (payload?.failures || []).map((item) => ({
      id: String(item?.id || ''),
      error: item?.error || '',
      statusCode: Number(item?.status_code || item?.statusCode || 0),
    })),
    message: payload?.message || '',
  };
}

export async function importAccounts(rows, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/accounts/import', {
    method: 'POST',
    body: {
      rows: rows.map((row) => {
        const endpoint = parseProxyEndpoint({
          host: row.host || '',
          port: row.port,
          protocol: row.proxyProtocol,
        });
        return {
          rowNumber: row.rowNumber,
          username: row.username,
          password: row.password,
          secretTotp: row.secretTotp || '',
          host: endpoint.host || '',
          port: endpoint.port,
          proxy_username: row.proxyUsername || '',
          proxy_password: row.proxyPassword || '',
          protocol: endpoint.protocol,
        };
      }),
    },
  });

  return mapImportResult(payload.result);
}

export async function queueAccountLoginRequests(accountIds, options = {}) {
  return loginSelectedAccounts(accountIds, options);
}

function mapAccountStatus(row) {
  return {
    accountId: String(row.account_id ?? row.accountId),
    loginStatus: sanitizeLoginStatus(row.login_status || row.loginStatus),
    statusDetail: row.status_detail || row.statusDetail || '',
    loginJobState: row.login_job_state || row.loginJobState || 'idle',
    loginRequestedAt: row.login_requested_at || row.loginRequestedAt || null,
    lastLoginAttemptAt: row.last_login_attempt_at || row.lastLoginAttemptAt || null,
    lastLoginResultAt: row.last_login_result_at || row.lastLoginResultAt || null,
    healthScore: Number(row.health_score || row.healthScore || 100),
    cooldownUntil: row.cooldown_until || row.cooldownUntil || null,
    cooldownReason: row.cooldown_reason || row.cooldownReason || '',
    inCooldown: Boolean(row.in_cooldown || row.inCooldown),
    cooldownRemainingSeconds: Number(
      row.cooldown_remaining_seconds || row.cooldownRemainingSeconds || 0
    ),
    restrictionCount: Number(row.restriction_count || row.restrictionCount || 0),
    lastRestrictionType: row.last_restriction_type || row.lastRestrictionType || '',
    lastRestrictionAt: row.last_restriction_at || row.lastRestrictionAt || null,
    readiness: mapReadiness(row.readiness),
  };
}

export async function loginSelectedAccounts(accountIds, options = {}) {
  await ensureLocalAgentOwner(options);
  const normalizedIds = (accountIds || []).map((value) => String(value));
  const payload = await request('/accounts/login', {
    method: 'POST',
    body: {
      accountIds: normalizedIds,
      account_ids: normalizedIds,
    },
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || 0),
    accounts: (payload?.accounts || []).map(mapAccount),
    message: payload?.message || '',
  };
}

export async function loginAllAccounts(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/accounts/login-all', {
    method: 'POST',
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || 0),
    accounts: (payload?.accounts || []).map(mapAccount),
    message: payload?.message || '',
  };
}

export async function refreshSelectedAccountRuntimeMetadata(accountIds, options = {}) {
  await ensureLocalAgentOwner(options);
  const normalizedIds = (accountIds || []).map((value) => String(value));
  const payload = await request('/accounts/runtime-metadata/refresh', {
    method: 'POST',
    body: {
      accountIds: normalizedIds,
      account_ids: normalizedIds,
    },
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || 0),
    accounts: (payload?.accounts || []).map(mapAccount),
    message: payload?.message || '',
  };
}

export async function refreshAllAccountRuntimeMetadata(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/accounts/runtime-metadata/refresh-all', {
    method: 'POST',
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || 0),
    accounts: (payload?.accounts || []).map(mapAccount),
    message: payload?.message || '',
  };
}

export async function checkSelectedAccountReadiness(accountIds, options = {}) {
  await ensureLocalAgentOwner(options);
  const normalizedIds = (accountIds || []).map((value) => String(value));
  const payload = await request('/accounts/readiness/check', {
    method: 'POST',
    body: {
      accountIds: normalizedIds,
      account_ids: normalizedIds,
    },
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || 0),
    accounts: (payload?.accounts || []).map(mapAccount),
    message: payload?.message || '',
  };
}

export async function checkAllAccountReadiness(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/accounts/readiness/check-all', {
    method: 'POST',
  });

  return {
    requestedCount: Number(payload?.requested_count || payload?.requestedCount || 0),
    accounts: (payload?.accounts || []).map(mapAccount),
    message: payload?.message || '',
  };
}

export async function openLocalAccount(accountId, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request(`/accounts/${accountId}/open`, {
    method: 'POST',
  });

  return {
    opened: Boolean(payload?.opened),
    account: payload?.account ? mapAccount(payload.account) : null,
    message: payload?.message || '',
  };
}

export async function openProfile(username, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/open-profile', {
    method: 'POST',
    body: {
      username: username?.trim() || '',
    },
  });

  return {
    opened: Boolean(payload?.opened),
    message: payload?.message || '',
  };
}

export async function openProfileAndScan(username, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/open-profile-and-scan', {
    method: 'POST',
    body: {
      username: username?.trim() || '',
    },
  });

  return {
    newUsername: payload?.new_username || payload?.newUsername || '',
    message: payload?.message || '',
  };
}

export async function updateLocalAccountUsername(oldUsername, newUsername, options = {}) {
  await ensureLocalAgentOwner(options);
  return request('/update-username', {
    method: 'PATCH',
    body: {
      old_username: oldUsername?.trim() || '',
      new_username: newUsername?.trim() || '',
    },
  });
}

export async function fetchAccountStatuses(accountIds = [], options = {}) {
  await ensureLocalAgentOwner(options);
  const normalizedIds = accountIds.map((value) => String(value));
  const payload =
    accountIds && accountIds.length
      ? await request('/accounts/statuses', {
          method: 'POST',
          body: {
            accountIds: normalizedIds,
            account_ids: normalizedIds,
          },
        })
      : await request('/accounts/statuses');

  return {
    accounts: (payload?.accounts || []).map(mapAccountStatus),
    runtime: payload?.runtime || {},
  };
}

export async function fetchCampaignStatus(options = {}) {
  await ensureLocalAgentOwner(options);
  return request('/campaign-status');
}

export async function fetchDailyMetrics(options = {}) {
  await ensureLocalAgentOwner(options);
  return request('/metrics/daily');
}

function mapWarmupConfig(row) {
  const behaviorSource = row?.behavior_engine || row?.behaviorEngine || {};
  return {
    accountIds: (row?.account_ids || row?.accountIds || []).map((value) => String(value)),
    durationMinutes: Number(row?.duration_minutes || row?.durationMinutes || 0),
    likesPerAccount: Number(row?.likes_per_account || row?.likesPerAccount || 0),
    followsPerAccount: Number(row?.follows_per_account || row?.followsPerAccount || 0),
    failureThreshold: Number(row?.failure_threshold || row?.failureThreshold || 0),
    behaviorEngine: mapWarmupBehaviorEngine(behaviorSource),
    createdAt: row?.created_at || row?.createdAt || null,
    updatedAt: row?.updated_at || row?.updatedAt || null,
  };
}

function mapWarmupBehaviorEngine(row) {
  return {
    enabled: Boolean(row?.enabled),
    useLeads: row?.use_leads === undefined && row?.useLeads === undefined
      ? true
      : Boolean(row?.use_leads ?? row?.useLeads),
    maxProfilesPerAccount: Number(row?.max_profiles_per_account || row?.maxProfilesPerAccount || 0),
    probabilityViewReels: Number(row?.probability_view_reels || row?.probabilityViewReels || 0),
    probabilityScrollFeed: Number(row?.probability_scroll_feed || row?.probabilityScrollFeed || 0),
    probabilityOpenProfile: Number(row?.probability_open_profile || row?.probabilityOpenProfile || 0),
    probabilityViewProfilePosts: Number(
      row?.probability_view_profile_posts || row?.probabilityViewProfilePosts || 0
    ),
    probabilityLike: Number(row?.probability_like || row?.probabilityLike || 0),
    probabilityFollow: Number(row?.probability_follow || row?.probabilityFollow || 0),
    probabilityViewStories: Number(row?.probability_view_stories || row?.probabilityViewStories || 0),
    probabilityComment: Number(row?.probability_comment || row?.probabilityComment || 0),
    probabilityIdle: Number(row?.probability_idle || row?.probabilityIdle || 0),
    minSecondsBetweenActions: Number(row?.min_seconds_between_actions || row?.minSecondsBetweenActions || 0),
    maxSecondsBetweenActions: Number(row?.max_seconds_between_actions || row?.maxSecondsBetweenActions || 0),
    minSecondsViewingReels: Number(row?.min_seconds_viewing_reels || row?.minSecondsViewingReels || 0),
    maxSecondsViewingReels: Number(row?.max_seconds_viewing_reels || row?.maxSecondsViewingReels || 0),
    minSecondsInProfile: Number(row?.min_seconds_in_profile || row?.minSecondsInProfile || 0),
    maxSecondsInProfile: Number(row?.max_seconds_in_profile || row?.maxSecondsInProfile || 0),
    maxCommentsPerAccount: Number(row?.max_comments_per_account || row?.maxCommentsPerAccount || 0),
    maxFollowsPerAccount: Number(row?.max_follows_per_account || row?.maxFollowsPerAccount || 0),
    maxLikesPerAccount: Number(row?.max_likes_per_account || row?.maxLikesPerAccount || 0),
    commentEnabled: Boolean(row?.comment_enabled || row?.commentEnabled),
    commentTemplates: row?.comment_templates || row?.commentTemplates || [],
    openaiCommentsEnabled: Boolean(row?.openai_comments_enabled || row?.openaiCommentsEnabled),
  };
}

function mapWarmupAccountState(row) {
  return {
    accountId: String(row?.account_id ?? row?.accountId ?? ''),
    username: row?.username || '',
    status: row?.status || 'pending',
    likesCompleted: Number(row?.likes_completed || row?.likesCompleted || 0),
    likesTarget: Number(row?.likes_target || row?.likesTarget || 0),
    followsCompleted: Number(row?.follows_completed || row?.followsCompleted || 0),
    followsTarget: Number(row?.follows_target || row?.followsTarget || 0),
    commentsCompleted: Number(row?.comments_completed || row?.commentsCompleted || 0),
    commentsTarget: Number(row?.comments_target || row?.commentsTarget || 0),
    reelsViewed: Number(row?.reels_viewed || row?.reelsViewed || 0),
    feedScrolls: Number(row?.feed_scrolls || row?.feedScrolls || 0),
    profilesVisited: Number(row?.profiles_visited || row?.profilesVisited || 0),
    storiesViewed: Number(row?.stories_viewed || row?.storiesViewed || 0),
    consecutiveFailures: Number(row?.consecutive_failures || row?.consecutiveFailures || 0),
    startedAt: row?.started_at || row?.startedAt || null,
    finishedAt: row?.finished_at || row?.finishedAt || null,
    lastError: row?.last_error || row?.lastError || '',
  };
}

function mapWarmupEvent(row) {
  return {
    id: Number(row?.id || 0),
    runId: row?.run_id || row?.runId || '',
    level: row?.level || 'info',
    eventType: row?.event_type || row?.eventType || 'info',
    accountId:
      row?.account_id === null || row?.account_id === undefined
        ? null
        : String(row.account_id),
    accountUsername: row?.account_username || row?.accountUsername || '',
    message: row?.message || '',
    createdAt: row?.created_at || row?.createdAt || null,
  };
}

export async function getWarmupConfig(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/warmup/config');
  return {
    exists: Boolean(payload?.exists),
    settings: mapWarmupConfig(payload?.settings || {}),
  };
}

export async function saveWarmupConfig(values, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/warmup/config', {
    method: 'POST',
    body: {
      accountIds: (values?.accountIds || []).map((value) => String(value)),
      durationMinutes: Number(values?.durationMinutes),
      likesPerAccount: Number(values?.likesPerAccount),
      followsPerAccount: Number(values?.followsPerAccount),
      failureThreshold: Number(values?.failureThreshold),
      behaviorEngine: values?.behaviorEngine || {},
    },
  });

  return {
    exists: Boolean(payload?.exists),
    settings: mapWarmupConfig(payload?.settings || {}),
  };
}

export async function fetchWarmupStatus(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/warmup/status');
  return {
    status: payload?.status || 'idle',
    runId: payload?.run_id || payload?.runId || '',
    startedAt: payload?.started_at || payload?.startedAt || null,
    finishedAt: payload?.finished_at || payload?.finishedAt || null,
    currentAccountId:
      payload?.current_account_id === null || payload?.current_account_id === undefined
        ? null
        : String(payload.current_account_id),
    currentAccountUsername: payload?.current_account_username || payload?.currentAccountUsername || '',
    currentSurface: payload?.current_surface || payload?.currentSurface || '',
    configExists: Boolean(payload?.config_exists || payload?.configExists),
    savedConfig: mapWarmupConfig(payload?.saved_config || payload?.savedConfig || {}),
    config: mapWarmupConfig(payload?.config || {}),
    summary: {
      accountsTotal: Number(payload?.summary?.accounts_total || payload?.summary?.accountsTotal || 0),
      accountsCompleted: Number(
        payload?.summary?.accounts_completed || payload?.summary?.accountsCompleted || 0
      ),
      likesCompleted: Number(payload?.summary?.likes_completed || payload?.summary?.likesCompleted || 0),
      followsCompleted: Number(
        payload?.summary?.follows_completed || payload?.summary?.followsCompleted || 0
      ),
      commentsCompleted: Number(
        payload?.summary?.comments_completed || payload?.summary?.commentsCompleted || 0
      ),
      reelsViewed: Number(payload?.summary?.reels_viewed || payload?.summary?.reelsViewed || 0),
      feedScrolls: Number(payload?.summary?.feed_scrolls || payload?.summary?.feedScrolls || 0),
      profilesVisited: Number(payload?.summary?.profiles_visited || payload?.summary?.profilesVisited || 0),
      storiesViewed: Number(payload?.summary?.stories_viewed || payload?.summary?.storiesViewed || 0),
      restarts: Number(payload?.summary?.restarts || 0),
      hardFailures: Number(payload?.summary?.hard_failures || payload?.summary?.hardFailures || 0),
      skippedAccounts: Number(
        payload?.summary?.skipped_accounts || payload?.summary?.skippedAccounts || 0
      ),
    },
    accounts: (payload?.accounts || []).map(mapWarmupAccountState),
    lastError: payload?.last_error || payload?.lastError || '',
  };
}

export async function fetchWarmupActivity(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/warmup/activity');
  return (payload?.events || []).map(mapWarmupEvent);
}

export async function startWarmup(options = {}) {
  await ensureLocalAgentOwner(options);
  return request('/warmup/start', {
    method: 'POST',
  });
}

export async function stopWarmup(options = {}) {
  await ensureLocalAgentOwner(options);
  return request('/warmup/stop', {
    method: 'POST',
  });
}

export async function fetchLoginStatus(accountIds = [], options = {}) {
  const payload = await fetchAccountStatuses(accountIds, options);
  return payload.accounts;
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
  return ['libre', 'contactado', 'rechazado'].includes(value) ? value : 'libre';
}

function mapLead(row) {
  return {
    id: String(row.id),
    username: row.username || row.normalized_username || '',
    status: sanitizeLeadStatus(row.status),
    source: row.source || 'manual',
    createdAt: row.created_at || row.createdAt || null,
    updatedAt: row.updated_at || row.updatedAt || row.created_at || null,
  };
}

function mapMessageVariant(row) {
  return {
    id: String(row.id),
    title: row.title || 'Mensaje',
    body: row.body || row.template || '',
    createdAt: row.created_at || row.createdAt || null,
    updatedAt: row.updated_at || row.updatedAt || row.created_at || null,
  };
}

function mapWorkspaceSettings(row = {}) {
  return {
    messagesPerAccount: Number(row.messages_per_account || row.messagesPerAccount || 25),
    minDelaySeconds: Number(row.min_delay_seconds || row.minDelaySeconds || 45),
    maxDelaySeconds: Number(row.max_delay_seconds || row.maxDelaySeconds || 120),
    maxFailures: Number(row.max_failures || row.maxFailures || 3),
    simultaneousWorkers: Number(row.simultaneous_workers || row.simultaneousWorkers || 2),
    accountsPerWorker: Number(row.accounts_per_worker || row.accountsPerWorker || 3),
    createdAt: row.created_at || row.createdAt || null,
    updatedAt: row.updated_at || row.updatedAt || null,
  };
}

export async function listProxies(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/proxies');
  return (payload?.proxies || []).map(mapProxy);
}

export async function saveProxy(values, options = {}) {
  await ensureLocalAgentOwner(options);
  const endpoint = parseProxyEndpoint(values);
  const body = {
    host: endpoint.host,
    port: Number(endpoint.port),
    username: values.username?.trim() || '',
    password: values.password || '',
    protocol: endpoint.protocol,
  };

  const payload = values.id
    ? await request(`/proxies/${values.id}`, { method: 'PUT', body })
    : await request('/proxies', { method: 'POST', body });

  return mapProxy(payload.proxy);
}

export async function deleteProxy(id, options = {}) {
  await ensureLocalAgentOwner(options);
  await request(`/proxies/${id}`, { method: 'DELETE' });
}

export async function importProxies(rows, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/proxies/import', {
    method: 'POST',
    body: {
      rows: rows.map((row) => {
        const endpoint = parseProxyEndpoint(row);
        return {
          rowNumber: row.rowNumber,
          host: endpoint.host,
          port: Number(endpoint.port),
          username: row.username || '',
          password: row.password || '',
          protocol: endpoint.protocol,
        };
      }),
    },
  });

  return mapImportResult(payload.result);
}

export async function updateAccountProxyAssignment(accountId, assignedProxyId, options = {}) {
  const accounts = await listAccounts(options);
  const existing = accounts.find((account) => String(account.id) === String(accountId));

  if (!existing) {
    throw new Error('That local account no longer exists.');
  }

  return saveAccount(
    {
      id: accountId,
      username: existing.username,
      password: '',
      secretTotp: '',
      assignedProxyId,
    },
    options
  );
}

export async function listLeads(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/leads');
  return (payload?.leads || []).map(mapLead);
}

export async function saveLead(values, options = {}) {
  await ensureLocalAgentOwner(options);
  const body = {
    username: values.username?.trim() || '',
    status: sanitizeLeadStatus(values.status),
    source: values.source || 'manual',
  };
  const payload = values.id
    ? await request(`/leads/${values.id}`, { method: 'PUT', body })
    : await request('/leads', { method: 'POST', body });
  return mapLead(payload.lead);
}

export async function importLeads(usernames, status = 'libre', options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/leads/import', {
    method: 'POST',
    body: {
      usernames,
      status: sanitizeLeadStatus(status),
    },
  });
  return {
    insertedCount: Number(payload?.inserted_count || payload?.insertedCount || 0),
    duplicateCount: Number(payload?.duplicate_count || payload?.duplicateCount || 0),
  };
}

export async function deleteLead(id, options = {}) {
  await ensureLocalAgentOwner(options);
  await request(`/leads/${id}`, { method: 'DELETE' });
}

export async function deleteLeads({ ids = [], status = 'all' } = {}, options = {}) {
  await ensureLocalAgentOwner(options);
  await request('/leads/delete', {
    method: 'POST',
    body: {
      ids: (ids || []).map((id) => String(id)),
      status,
    },
  });
}

export async function listMessageVariants(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/message-variants');
  return (payload?.message_variants || payload?.messageVariants || []).map(mapMessageVariant);
}

export async function saveMessageVariant(values, options = {}) {
  await ensureLocalAgentOwner(options);
  const body = {
    title: values.title?.trim() || 'Mensaje',
    body: values.body?.trim() || '',
  };
  const payload = values.id
    ? await request(`/message-variants/${values.id}`, { method: 'PUT', body })
    : await request('/message-variants', { method: 'POST', body });
  return mapMessageVariant(payload.message_variant || payload.messageVariant);
}

export async function deleteMessageVariant(id, options = {}) {
  await ensureLocalAgentOwner(options);
  await request(`/message-variants/${id}`, { method: 'DELETE' });
}

export async function getWorkspaceSettings(options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/workspace-settings');
  return {
    exists: Boolean(payload?.exists),
    settings: mapWorkspaceSettings(payload?.settings || {}),
  };
}

export async function saveWorkspaceSettings(values, options = {}) {
  await ensureLocalAgentOwner(options);
  const payload = await request('/workspace-settings', {
    method: 'POST',
    body: {
      messagesPerAccount: Number(values.messagesPerAccount),
      minDelaySeconds: Number(values.minDelaySeconds),
      maxDelaySeconds: Number(values.maxDelaySeconds),
      maxFailures: Number(values.maxFailures),
      simultaneousWorkers: Number(values.simultaneousWorkers),
      accountsPerWorker: Number(values.accountsPerWorker),
    },
  });
  return mapWorkspaceSettings(payload?.settings || {});
}
