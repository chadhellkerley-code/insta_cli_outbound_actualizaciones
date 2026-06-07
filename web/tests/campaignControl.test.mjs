import test from 'node:test';
import assert from 'node:assert/strict';

import {
  getStartCampaignErrorMessage,
  getStopCampaignUiStatus,
  isStartCampaignAccepted,
} from '../lib/campaignControl.mjs';

test('accepts started and running start responses', () => {
  assert.equal(isStartCampaignAccepted({ status: 'started' }), true);
  assert.equal(isStartCampaignAccepted({ status: 'running' }), true);
  assert.equal(isStartCampaignAccepted({ status: 'idle' }), false);
  assert.equal(isStartCampaignAccepted({ status: 'error' }), false);
});

test('maps expected start errors to user-friendly spanish copy', () => {
  assert.equal(
    getStartCampaignErrorMessage({ detail: 'No runtime accounts available' }),
    'No hay cuentas runtime disponibles para iniciar la campana. Revisa el estado de las cuentas y los logs previos.'
  );

  assert.equal(
    getStartCampaignErrorMessage({ message: 'No local campaign accounts matched the current selection.' }),
    'No hay cuentas locales disponibles para iniciar la campana con la seleccion actual.'
  );
});

test('maps local data startup failures to stable spanish messages', () => {
  assert.equal(
    getStartCampaignErrorMessage({
      detail: 'Unexpected local data response while reading workspace settings.',
    }),
    'No se pudo leer la configuracion local del workspace para iniciar la campana.'
  );

  assert.equal(
    getStartCampaignErrorMessage({
      detail: 'Local data request failed (500) while reading leads',
    }),
    'No se pudieron leer los leads libres locales para iniciar la campana.'
  );
});

test('preserves unknown start errors and generic fallback', () => {
  assert.equal(
    getStartCampaignErrorMessage({ detail: 'Custom backend failure' }),
    'Custom backend failure'
  );

  assert.equal(getStartCampaignErrorMessage({}), 'No se pudo iniciar la campana.');
});

test('resolves stop response status without forcing stopped on idle', () => {
  assert.equal(getStopCampaignUiStatus({ status: 'stopped' }), 'stopped');
  assert.equal(getStopCampaignUiStatus({ status: 'idle' }), 'idle');
  assert.equal(getStopCampaignUiStatus({ status: 'running' }), null);
  assert.equal(getStopCampaignUiStatus(null), null);
});
