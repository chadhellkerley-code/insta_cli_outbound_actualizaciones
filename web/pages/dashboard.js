import { useEffect, useState } from 'react';
import AgentStatusCard from '../components/AgentStatusCard';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import { fetchCampaignStatus } from '../lib/localAgentClient';
import { listAccounts } from '../lib/workspaceData';

function formatDuration(totalSeconds) {
  const safeSeconds = Math.max(0, Number(totalSeconds || 0));
  const hours = String(Math.floor(safeSeconds / 3600)).padStart(2, '0');
  const minutes = String(Math.floor((safeSeconds % 3600) / 60)).padStart(2, '0');
  const seconds = String(Math.floor(safeSeconds % 60)).padStart(2, '0');
  return `${hours}:${minutes}:${seconds}`;
}

export default function DashboardPage() {
  const { user } = useAuth();
  const [totalAccounts, setTotalAccounts] = useState(0);
  const [dailyStats, setDailyStats] = useState({
    messagesSentToday: 0,
    messagesFailedToday: 0,
    activeSecondsToday: 0,
  });

  useEffect(() => {
    let cancelled = false;

    async function loadAccounts() {
      if (!user?.id) {
        if (!cancelled) {
          setTotalAccounts(0);
        }
        return;
      }

      try {
        const accounts = await listAccounts(user.id);
        if (!cancelled) {
          setTotalAccounts(Array.isArray(accounts) ? accounts.length : 0);
        }
      } catch (_) {
        if (!cancelled) {
          setTotalAccounts(0);
        }
      }
    }

    loadAccounts();
    const intervalId = window.setInterval(loadAccounts, 30000);

    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
    };
  }, [user?.id]);

  useEffect(() => {
    let cancelled = false;

    async function loadDailyStats() {
      try {
        const payload = await fetchCampaignStatus({
          ownerId: user?.id,
          email: user?.email,
        });
        const daily = payload?.daily || {};

        if (!cancelled) {
          setDailyStats({
            messagesSentToday: Number(daily.messagesSentToday || 0),
            messagesFailedToday: Number(daily.messagesFailedToday || 0),
            activeSecondsToday: Number(daily.activeSecondsToday || 0),
          });
        }
      } catch (_) {
        if (!cancelled) {
          setDailyStats({
            messagesSentToday: 0,
            messagesFailedToday: 0,
            activeSecondsToday: 0,
          });
        }
      }
    }

    if (!user?.id) {
      setDailyStats({
        messagesSentToday: 0,
        messagesFailedToday: 0,
        activeSecondsToday: 0,
      });
      return undefined;
    }

    loadDailyStats();
    const intervalId = window.setInterval(loadDailyStats, 1000);

    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
    };
  }, [user?.email, user?.id]);

  return (
    <div className="space-y-6">
      <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-4">
        <StatCard label="Cuentas totales" tone="blue" value={String(totalAccounts)} />
        <StatCard
          label="Mensajes enviados hoy"
          tone="emerald"
          value={String(dailyStats.messagesSentToday)}
        />
        <StatCard
          label="Mensajes fallidos hoy"
          tone="amber"
          value={String(dailyStats.messagesFailedToday)}
        />
        <StatCard
          label="Tiempo activo"
          tone="slate"
          value={formatDuration(dailyStats.activeSecondsToday)}
        />
      </div>

      <AgentStatusCard />
    </div>
  );
}
