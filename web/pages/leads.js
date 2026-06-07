import { useEffect, useState } from 'react';
import Badge from '../components/Badge';
import EmptyState from '../components/EmptyState';
import FormField from '../components/FormField';
import NoticeBanner from '../components/NoticeBanner';
import SectionCard from '../components/SectionCard';
import StatCard from '../components/StatCard';
import { useAuth } from '../lib/auth';
import {
  deleteLead,
  deleteLeads,
  formatDateTime,
  formatServiceError,
  formatUsername,
  importLeads,
  LEAD_STATUS_OPTIONS,
  listLeads,
  saveLead,
} from '../lib/workspaceData';

const EMPTY_FORM = {
  username: '',
  status: 'libre',
  source: 'manual',
};

function getStatusMeta(status) {
  return LEAD_STATUS_OPTIONS.find((option) => option.value === status) || {
    label: status,
    tone: 'slate',
  };
}

export default function LeadsPage() {
  const { user } = useAuth();
  const [leads, setLeads] = useState([]);
  const [formValues, setFormValues] = useState(EMPTY_FORM);
  const [editingId, setEditingId] = useState(null);
  const [bulkText, setBulkText] = useState('');
  const [bulkStatus, setBulkStatus] = useState('libre');
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [loading, setLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [isImporting, setIsImporting] = useState(false);
  const [isBulkDeleting, setIsBulkDeleting] = useState(false);
  const [deletingId, setDeletingId] = useState(null);
  const [pageError, setPageError] = useState('');
  const [manualError, setManualError] = useState('');
  const [bulkError, setBulkError] = useState('');
  const [feedback, setFeedback] = useState('');

  async function loadLeads() {
    if (!user?.id) {
      setLeads([]);
      setLoading(false);
      return;
    }

    setLoading(true);
    setPageError('');

    try {
      const rows = await listLeads(user.id);
      setLeads(rows);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudieron cargar los leads en este momento.'));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadLeads();
  }, [user?.id]);

  function handleFieldChange(event) {
    const { name, value } = event.target;
    setFormValues((current) => ({ ...current, [name]: value }));
  }

  function resetForm() {
    setEditingId(null);
    setFormValues(EMPTY_FORM);
    setManualError('');
  }

  function handleEdit(lead) {
    setEditingId(lead.id);
    setFormValues({
      username: lead.username,
      status: lead.status,
      source: lead.source || 'manual',
    });
    setFeedback('');
    setManualError('');
  }

  async function handleManualSubmit(event) {
    event.preventDefault();
    setManualError('');
    setFeedback('');

    if (!formValues.username.trim()) {
      setManualError('El usuario es obligatorio.');
      return;
    }

    setIsSaving(true);

    try {
      await saveLead(user.id, {
        id: editingId,
        ...formValues,
      });

      setFeedback(editingId ? 'Registro actualizado correctamente.' : 'Lead agregado correctamente.');
      resetForm();
      await loadLeads();
    } catch (error) {
      setManualError(formatServiceError(error, 'No se pudo guardar este lead.'));
    } finally {
      setIsSaving(false);
    }
  }

  async function handleBulkSubmit(event) {
    event.preventDefault();
    setBulkError('');
    setFeedback('');

    const lines = bulkText.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);

    if (!lines.length) {
      setBulkError('Agrega al menos un usuario antes de importar.');
      return;
    }

    setIsImporting(true);

    try {
      const result = await importLeads(user.id, lines, bulkStatus);

      setBulkText('');

      if (!result.insertedCount && result.duplicateCount) {
        setFeedback('No se importaron leads nuevos porque todos los usuarios ya existian.');
      } else if (result.duplicateCount) {
        setFeedback(
          `Se importaron ${result.insertedCount} leads y se omitieron ${result.duplicateCount} duplicados.`
        );
      } else {
        setFeedback(`Se importaron ${result.insertedCount} leads correctamente.`);
      }

      await loadLeads();
    } catch (error) {
      setBulkError(formatServiceError(error, 'No se pudieron importar esos leads.'));
    } finally {
      setIsImporting(false);
    }
  }

  async function handleDelete(lead) {
    const confirmed = window.confirm(`Eliminar ${formatUsername(lead.username)} de esta lista de leads?`);

    if (!confirmed) {
      return;
    }

    setDeletingId(lead.id);
    setPageError('');
    setFeedback('');

    try {
      await deleteLead(user.id, lead.id);

      if (editingId === lead.id) {
        resetForm();
      }

      setFeedback('Lead eliminado correctamente.');
      await loadLeads();
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo eliminar este lead.'));
    } finally {
      setDeletingId(null);
    }
  }

  async function handleBulkDelete() {
    if (!filteredLeads.length) {
      return;
    }

    const selectedCount = filteredLeads.length;
    const statusMeta = statusFilter === 'all' ? null : getStatusMeta(statusFilter);
    const scopeLabel = statusMeta ? `los leads en estado ${statusMeta.label}` : 'todos los leads visibles';
    const searchLabel = normalizedSearch ? ` que coinciden con "${search.trim()}"` : '';
    const confirmed = window.confirm(
      `Eliminar ${selectedCount} lead${selectedCount === 1 ? '' : 's'} de ${scopeLabel}${searchLabel}? Esta accion tambien los elimina de local storage y no se puede deshacer.`
    );

    if (!confirmed) {
      return;
    }

    const leadIds = filteredLeads.map((lead) => lead.id);
    const deleteOptions = normalizedSearch
      ? {
          ids: leadIds,
          status: statusFilter,
        }
      : {
          status: statusFilter,
        };

    setIsBulkDeleting(true);
    setPageError('');
    setFeedback('');

    try {
      await deleteLeads(user.id, deleteOptions);

      if (editingId && leadIds.includes(editingId)) {
        resetForm();
      }

      setFeedback(
        `${selectedCount} lead${selectedCount === 1 ? '' : 's'} eliminado${selectedCount === 1 ? '' : 's'} correctamente.`
      );
      await loadLeads();
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo eliminar este grupo de leads.'));
    } finally {
      setIsBulkDeleting(false);
    }
  }

  const normalizedSearch = search.trim().toLowerCase();
  const filteredLeads = leads.filter((lead) => {
    const matchesStatus = statusFilter === 'all' ? true : lead.status === statusFilter;
    const matchesSearch = normalizedSearch
      ? lead.username.toLowerCase().includes(normalizedSearch)
      : true;

    return matchesStatus && matchesSearch;
  });

  const libreCount = leads.filter((lead) => lead.status === 'libre').length;
  const contactadoCount = leads.filter((lead) => lead.status === 'contactado').length;
  const rechazadoCount = leads.filter((lead) => lead.status === 'rechazado').length;
  const bulkDeleteLabel = filteredLeads.length
    ? `Eliminar ${filteredLeads.length === leads.length ? 'todos' : 'filtrados'} (${filteredLeads.length})`
    : 'Eliminar filtrados';

  return (
    <div className="space-y-6">
      <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="Total leads"
          tone="blue"
          value={String(leads.length)}
        />
        <StatCard
          label="Libre"
          tone="slate"
          value={String(libreCount)}
        />
        <StatCard
          label="Contactado"
          tone="emerald"
          value={String(contactadoCount)}
        />
        <StatCard
          label="Rechazado"
          tone="amber"
          value={String(rechazadoCount)}
        />
      </div>

      <div className="grid gap-6 xl:grid-cols-[0.95fr_1.35fr]">
        <SectionCard title="Agregar leads">
          <div className="space-y-6">
            {feedback ? <NoticeBanner tone="emerald">{feedback}</NoticeBanner> : null}

            <form className="space-y-4" onSubmit={handleManualSubmit}>
              <div className="flex items-center justify-between gap-3">
                <h4 className="text-base font-semibold text-slate-950">
                  {editingId ? 'Editar' : 'Agregar manualmente'}
                </h4>
                {editingId ? (
                  <button className="table-action" onClick={resetForm} type="button">
                    Cancelar edicion
                  </button>
                ) : null}
              </div>

              {manualError ? <NoticeBanner tone="red">{manualError}</NoticeBanner> : null}

              <FormField label="Usuario">
                <input
                  className="input-field"
                  name="username"
                  onChange={handleFieldChange}
                  placeholder="@usuario"
                  value={formValues.username}
                />
              </FormField>

              <FormField label="Estado">
                <select
                  className="select-field"
                  name="status"
                  onChange={handleFieldChange}
                  value={formValues.status}
                >
                  {LEAD_STATUS_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </FormField>

              <button className="btn-primary" disabled={isSaving} type="submit">
                {isSaving ? 'Guardando...' : editingId ? 'Guardar' : 'Agregar'}
              </button>
            </form>

            <div className="border-t border-slate-200 pt-6">
              <form className="space-y-4" onSubmit={handleBulkSubmit}>
                <h4 className="text-base font-semibold text-slate-950">Importación</h4>
                {bulkError ? <NoticeBanner tone="red">{bulkError}</NoticeBanner> : null}

                <FormField label="Usuarios" hint="Pega un usuario por línea. Los existentes se omiten.">
                  <textarea
                    className="textarea-field"
                    onChange={(event) => setBulkText(event.target.value)}
                    placeholder={'first.handle\nsecond.handle\nthird.handle'}
                    value={bulkText}
                  />
                </FormField>

                <FormField label="Estado importado">
                  <select
                    className="select-field"
                    onChange={(event) => setBulkStatus(event.target.value)}
                    value={bulkStatus}
                  >
                    {LEAD_STATUS_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </FormField>

                <button className="btn-secondary" disabled={isImporting} type="submit">
                  {isImporting ? 'Importando...' : 'Importar usuarios'}
                </button>
              </form>
            </div>
          </div>
        </SectionCard>

        <SectionCard
          action={
            <div className="flex flex-wrap gap-3">
              <button className="btn-secondary" disabled={loading || isBulkDeleting} onClick={loadLeads} type="button">
                Actualizar
              </button>
              <button
                className="btn-danger"
                disabled={loading || isBulkDeleting || deletingId !== null || !filteredLeads.length}
                onClick={handleBulkDelete}
                type="button"
              >
                {isBulkDeleting ? 'Eliminando...' : bulkDeleteLabel}
              </button>
            </div>
          }
          title="Lista de leads"
        >
          <div className="space-y-4">
            {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}

            <div className="grid gap-4 lg:grid-cols-[1fr_auto] lg:items-end">
              <FormField label="Buscar">
                <input
                  className="input-field"
                  onChange={(event) => setSearch(event.target.value)}
                  placeholder="Buscar usuario"
                  value={search}
                />
              </FormField>

              <div className="flex flex-wrap gap-2">
                <button
                  className={`filter-chip ${statusFilter === 'all' ? 'filter-chip-active' : ''}`}
                  onClick={() => setStatusFilter('all')}
                  type="button"
                >
                  Todos
                </button>
                {LEAD_STATUS_OPTIONS.map((option) => (
                  <button
                    className={`filter-chip ${statusFilter === option.value ? 'filter-chip-active' : ''}`}
                    key={option.value}
                    onClick={() => setStatusFilter(option.value)}
                    type="button"
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>

            {loading ? (
              <NoticeBanner tone="blue">Cargando leads desde local storage...</NoticeBanner>
            ) : leads.length === 0 ? (
              <EmptyState
                description="Agrega un lead manualmente o importa una lista para empezar."
                title="Todavía no hay leads"
              />
            ) : filteredLeads.length === 0 ? (
              <EmptyState
                description="No hay leads que coincidan con la búsqueda y el filtro actual."
                title="No hay coincidencias"
              />
            ) : (
              <div className="overflow-x-auto">
                <table className="min-w-full divide-y divide-slate-200 text-left">
                  <thead>
                    <tr className="text-xs uppercase tracking-[0.18em] text-slate-400">
                      <th className="pb-3 pr-4 font-semibold">USUARIO</th>
                      <th className="pb-3 pr-4 font-semibold">ESTADO</th>
                      <th className="pb-3 pr-4 font-semibold">FUENTE</th>
                      <th className="pb-3 pr-4 font-semibold">ACTUALIZADO</th>
                      <th className="pb-3 font-semibold">ACCIONES</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200">
                    {filteredLeads.map((lead) => {
                      const statusMeta = getStatusMeta(lead.status);

                      return (
                        <tr className="text-sm text-slate-700" key={lead.id}>
                          <td className="py-4 pr-4 font-semibold text-slate-950">
                            {formatUsername(lead.username)}
                          </td>
                          <td className="py-4 pr-4">
                            <Badge tone={statusMeta.tone}>{statusMeta.label}</Badge>
                          </td>
                          <td className="py-4 pr-4 capitalize">{lead.source}</td>
                          <td className="py-4 pr-4">{formatDateTime(lead.updatedAt)}</td>
                          <td className="py-4">
                            <div className="flex flex-wrap gap-3">
                              <button className="table-action" onClick={() => handleEdit(lead)} type="button">
                                Editar
                              </button>
                              <button
                                className="table-action text-red-700 hover:text-red-800"
                                disabled={deletingId === lead.id}
                                onClick={() => handleDelete(lead)}
                                type="button"
                              >
                                {deletingId === lead.id ? 'Eliminando...' : 'Eliminar'}
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </SectionCard>
      </div>
    </div>
  );
}
