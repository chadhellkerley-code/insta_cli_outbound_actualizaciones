import { useEffect, useState } from 'react';
import { useAuth } from '../lib/auth';
import { checkLocalAgentStatus } from '../lib/localAgentClient';

function getStatusStyles(status) {
  if (status === 'connected') {
    return 'border-emerald-200 bg-emerald-50 text-emerald-700';
  }

  if (status === 'booting') {
    return 'border-amber-200 bg-amber-50 text-amber-700';
  }

  if (status === 'checking') {
    return 'border-blue-200 bg-blue-50 text-blue-700';
  }

  return 'border-slate-200 bg-slate-100 text-slate-600';
}

export default function AgentStatusCard() {
  const { user } = useAuth();
  const [status, setStatus] = useState('checking');
  const [details, setDetails] = useState('Intentando conectar con el agente local desde este navegador.');

  async function checkStatus() {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), 3000);

    setStatus((current) => (current === 'connected' ? current : 'checking'));
    setDetails((current) =>
      current || 'Intentando conectar con el agente local desde este navegador.'
    );

    try {
      const payload = await checkLocalAgentStatus({
        signal: controller.signal,
        ownerId: user?.id,
        email: user?.email,
      });

      const isReady = payload?.ready !== false;
      setStatus(isReady ? 'connected' : 'booting');
      setDetails(
        payload?.message ||
          (isReady
            ? payload?.campaign_running
              ? 'El agente local está disponible y hay una campaña activa.'
              : 'El agente local está disponible y listo para recibir acciones.'
            : 'El agente local ya respondió y está terminando de iniciar sus servicios.')
      );
    } catch (error) {
      setStatus('offline');
      setDetails(
        error.name === 'AbortError'
          ? 'El agente local no respondió dentro de los 3 segundos.'
          : 'No se pudo establecer conexión con el agente local.'
      );
    } finally {
      window.clearTimeout(timeoutId);
    }
  }

  useEffect(() => {
    checkStatus();

    const intervalId = window.setInterval(
      checkStatus,
      status === 'connected' ? 15000 : 1500
    );

    return () => window.clearInterval(intervalId);
  }, [status, user?.email, user?.id]);

  return (
    <section className="panel-surface">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="space-y-3">
          <div>
            <p className="text-sm font-semibold text-slate-500">Agente local</p>
            <h2 className="mt-1 text-xl font-semibold text-slate-950">
              {status === 'connected'
                ? 'Conectado'
                : status === 'booting'
                  ? 'Iniciando'
                  : status === 'checking'
                    ? 'Verificando'
                    : 'Desconectado'}
            </h2>
          </div>

          <span
            className={`inline-flex w-fit items-center rounded-full border px-3 py-1 text-xs font-semibold ${getStatusStyles(
              status
            )}`}
          >
            {status === 'checking'
              ? 'Verificando conexión'
              : status === 'booting'
                ? 'Arrancando'
                : status === 'connected'
                  ? 'Conectado'
                  : 'Desconectado'}
          </span>

          <p className="max-w-2xl text-sm leading-6 text-slate-600">{details}</p>
        </div>

        <div className="flex flex-wrap gap-3">
          <button className="btn-primary" onClick={checkStatus} type="button">
            Reintentar conexión
          </button>
        </div>
      </div>
    </section>
  );
}
