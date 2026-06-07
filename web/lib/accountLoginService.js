import {
  fetchLoginStatus as fetchLocalLoginStatus,
  loginAllAccounts,
  loginSelectedAccounts,
} from './localAgentClient';

export async function startAccountLogin({ accountIds, ownerId, email }) {
  return loginSelectedAccounts(accountIds, { ownerId, email });
}

export async function startAllAccountLogins({ ownerId, email } = {}) {
  return loginAllAccounts({ ownerId, email });
}

export async function fetchLoginStatus({ accountIds, ownerId, email }) {
  return fetchLocalLoginStatus(accountIds, { ownerId, email });
}
