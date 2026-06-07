import { useEffect, useState } from 'react';
import FormField from '../components/FormField';
import NoticeBanner from '../components/NoticeBanner';
import SectionCard from '../components/SectionCard';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import {
  DEFAULT_WORKSPACE_SETTINGS,
  formatDateTime,
  formatServiceError,
  getAccountsPerWorker,
  getSimultaneousWorkers,
  getWorkspaceSettings,
  saveWorkspaceSettings,
} from '../lib/workspaceData';

const EMPTY_FORM = {
  messagesPerAccount: String(DEFAULT_WORKSPACE_SETTINGS.messagesPerAccount),
  minDelaySeconds: String(DEFAULT_WORKSPACE_SETTINGS.minDelaySeconds),
  maxDelaySeconds: String(DEFAULT_WORKSPACE_SETTINGS.maxDelaySeconds),
  maxFailures: String(DEFAULT_WORKSPACE_SETTINGS.maxFailures),
  simultaneousWorkers: String(getSimultaneousWorkers(DEFAULT_WORKSPACE_SETTINGS)),
  accountsPerWorker: String(getAccountsPerWorker(DEFAULT_WORKSPACE_SETTINGS)),
};

function normalizeSettingsForm(settings) {
  return {
    messagesPerAccount: String(settings.messagesPerAccount),
    minDelaySeconds: String(settings.minDelaySeconds),
    maxDelaySeconds: String(settings.maxDelaySeconds),
    maxFailures: String(settings.maxFailures),
    simultaneousWorkers: String(getSimultaneousWorkers(settings)),
    accountsPerWorker: String(getAccountsPerWorker(settings)),
  };
}

export default function SettingsPage() {
  const { user } = useAuth();
  const [formValues, setFormValues] = useState(EMPTY_FORM);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [hasSavedSettings, setHasSavedSettings] = useState(false);
  const [lastSavedAt, setLastSavedAt] = useState(null);
  const [pageError, setPageError] = useState('');
  const [feedback, setFeedback] = useState('');

  async function loadSettings() {
    if (!user?.id) {
      setLoading(false);
      return;
    }

    setLoading(true);
    setPageError('');

    try {
      const result = await getWorkspaceSettings(user.id);
      setHasSavedSettings(result.exists);
      setLastSavedAt(result.settings.updatedAt);
      setFormValues(normalizeSettingsForm(result.settings));
    } catch (error) {
      setPageError(formatServiceError(error, 'Unable to load workspace settings.'));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadSettings();
  }, [user?.id]);

  function handleChange(event) {
    const { name, value } = event.target;
    setFormValues((current) => ({ ...current, [name]: value }));
  }

  async function handleSubmit(event) {
    event.preventDefault();
    setPageError('');
    setFeedback('');

    const numericValues = {
      messagesPerAccount: Number(formValues.messagesPerAccount),
      minDelaySeconds: Number(formValues.minDelaySeconds),
      maxDelaySeconds: Number(formValues.maxDelaySeconds),
      maxFailures: Number(formValues.maxFailures),
      simultaneousWorkers: Number(formValues.simultaneousWorkers),
      accountsPerWorker: Number(formValues.accountsPerWorker),
    };

    const hasInvalidNumber = Object.values(numericValues).some(
      (value) => Number.isNaN(value) || !Number.isInteger(value)
    );

    if (hasInvalidNumber) {
      setPageError('Every settings field must be a whole number.');
      return;
    }

    if (numericValues.messagesPerAccount <= 0) {
      setPageError('Messages per account must be greater than zero.');
      return;
    }

    if (numericValues.minDelaySeconds < 0 || numericValues.maxDelaySeconds < 0) {
      setPageError('Delay values cannot be negative.');
      return;
    }

    if (numericValues.maxDelaySeconds < numericValues.minDelaySeconds) {
      setPageError('Max delay must be greater than or equal to min delay.');
      return;
    }

    if (numericValues.maxFailures < 0) {
      setPageError('Max failures cannot be negative.');
      return;
    }

    if (numericValues.simultaneousWorkers < 1 || numericValues.simultaneousWorkers > 10) {
      setPageError('Workers simultaneos must be between 1 and 10.');
      return;
    }

    if (numericValues.accountsPerWorker < 1 || numericValues.accountsPerWorker > 10) {
      setPageError('Cuentas por worker must be between 1 and 10.');
      return;
    }

    setSaving(true);

    try {
      const savedSettings = await saveWorkspaceSettings(user.id, numericValues);
      setFormValues(normalizeSettingsForm(savedSettings));
      setHasSavedSettings(true);
      setLastSavedAt(savedSettings.updatedAt);
      setFeedback('Workspace settings saved successfully.');
    } catch (error) {
      setPageError(formatServiceError(error, 'Unable to save workspace settings.'));
    } finally {
      setSaving(false);
    }
  }

  const messagesPerAccount = Number(formValues.messagesPerAccount || 0);
  const minDelaySeconds = Number(formValues.minDelaySeconds || 0);
  const maxDelaySeconds = Number(formValues.maxDelaySeconds || 0);
  const maxFailures = Number(formValues.maxFailures || 0);

  return (
    <div className="space-y-6">
      <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-4">
        <StatCard
          hint="Cantidad maxima de mensajes por cuenta"
          label="Messages per account"
          tone="blue"
          value={String(messagesPerAccount)}
        />
        <StatCard
          hint="Retraso minimo entre mensajes"
          label="Min delay"
          tone="emerald"
          value={`${minDelaySeconds}s`}
        />
        <StatCard
          hint="Retraso maximo entre mensajes"
          label="Max delay"
          tone="slate"
          value={`${maxDelaySeconds}s`}
        />
        <StatCard
          hint="Fallos consecutivos antes de detener la cuenta"
          label="Max failures"
          tone="amber"
          value={String(maxFailures)}
        />
      </div>

      <div className="grid gap-6 xl:grid-cols-[1.2fr_0.8fr]">
        <SectionCard title="Campaign defaults">
          <form className="space-y-4" onSubmit={handleSubmit}>
            {feedback ? <NoticeBanner tone="emerald">{feedback}</NoticeBanner> : null}
            {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}
            {!loading && !hasSavedSettings ? (
              <NoticeBanner tone="amber">
                No saved settings row exists yet. The form is showing local defaults until you save.
              </NoticeBanner>
            ) : null}
            {loading ? <NoticeBanner tone="blue">Loading workspace settings from local storage...</NoticeBanner> : null}

            <div className="grid gap-4 md:grid-cols-2">
              <FormField label="Messages per account">
                <input
                  className="input-field"
                  min="1"
                  name="messagesPerAccount"
                  onChange={handleChange}
                  type="number"
                  value={formValues.messagesPerAccount}
                />
              </FormField>

              <FormField label="Max failures">
                <input
                  className="input-field"
                  min="0"
                  name="maxFailures"
                  onChange={handleChange}
                  type="number"
                  value={formValues.maxFailures}
                />
              </FormField>

              <FormField label="Min delay (seconds)">
                <input
                  className="input-field"
                  min="0"
                  name="minDelaySeconds"
                  onChange={handleChange}
                  type="number"
                  value={formValues.minDelaySeconds}
                />
              </FormField>

              <FormField label="Max delay (seconds)">
                <input
                  className="input-field"
                  min="0"
                  name="maxDelaySeconds"
                  onChange={handleChange}
                  type="number"
                  value={formValues.maxDelaySeconds}
                />
              </FormField>

              <FormField label="Workers simultáneos">
                <input
                  className="input-field"
                  max="10"
                  min="1"
                  name="simultaneousWorkers"
                  onChange={handleChange}
                  type="number"
                  value={formValues.simultaneousWorkers}
                />
              </FormField>

              <FormField label="Cuentas por worker">
                <input
                  className="input-field"
                  max="10"
                  min="1"
                  name="accountsPerWorker"
                  onChange={handleChange}
                  type="number"
                  value={formValues.accountsPerWorker}
                />
              </FormField>
            </div>

            <div className="flex flex-wrap gap-3 pt-2">
              <button className="btn-primary" disabled={saving || loading} type="submit">
                {saving ? 'Saving...' : 'Save settings'}
              </button>
              <button className="btn-secondary" disabled={loading} onClick={loadSettings} type="button">
                Reload
              </button>
            </div>
          </form>
        </SectionCard>

      </div>
    </div>
  );
}
