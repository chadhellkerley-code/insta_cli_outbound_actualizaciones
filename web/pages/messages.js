import { useEffect, useState } from 'react';
import EmptyState from '../components/EmptyState';
import FormField from '../components/FormField';
import NoticeBanner from '../components/NoticeBanner';
import SectionCard from '../components/SectionCard';
import { useAuth } from '../lib/auth';
import {
  deleteMessageVariant,
  formatDateTime,
  formatServiceError,
  listMessageVariants,
  saveMessageVariant,
} from '../lib/workspaceData';

const EMPTY_FORM = {
  title: '',
  body: '',
};

function truncateText(value, maxLength = 100) {
  if (value.length <= maxLength) {
    return value;
  }

  return `${value.slice(0, maxLength - 1)}...`;
}

export default function MessagesPage() {
  const { user } = useAuth();
  const [variants, setVariants] = useState([]);
  const [formValues, setFormValues] = useState(EMPTY_FORM);
  const [editingId, setEditingId] = useState(null);
  const [loading, setLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [deletingId, setDeletingId] = useState(null);
  const [pageError, setPageError] = useState('');
  const [formError, setFormError] = useState('');
  const [feedback, setFeedback] = useState('');

  async function loadVariants() {
    if (!user?.id) {
      setVariants([]);
      setLoading(false);
      return;
    }

    setLoading(true);
    setPageError('');

    try {
      const rows = await listMessageVariants(user.id);
      setVariants(rows);
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudieron cargar los mensajes en este momento.'));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadVariants();
  }, [user?.id]);

  function handleChange(event) {
    const { name, value } = event.target;
    setFormValues((current) => ({ ...current, [name]: value }));
  }

  function resetForm() {
    setEditingId(null);
    setFormValues(EMPTY_FORM);
    setFormError('');
  }

  function handleEdit(variant) {
    setEditingId(variant.id);
    setFormValues({
      title: variant.title,
      body: variant.body,
    });
    setFeedback('');
    setFormError('');
  }

  async function handleSubmit(event) {
    event.preventDefault();
    setFormError('');
    setFeedback('');

    if (!formValues.title.trim()) {
      setFormError('El nombre es obligatorio.');
      return;
    }

    if (!formValues.body.trim()) {
      setFormError('El mensaje es obligatorio.');
      return;
    }

    setIsSaving(true);

    try {
      await saveMessageVariant(user.id, {
        id: editingId,
        ...formValues,
      });

      setFeedback(editingId ? 'Mensaje actualizado correctamente.' : 'Mensaje creado correctamente.');
      resetForm();
      await loadVariants();
    } catch (error) {
      setFormError(formatServiceError(error, 'No se pudo guardar este mensaje.'));
    } finally {
      setIsSaving(false);
    }
  }

  async function handleDelete(variant) {
    const confirmed = window.confirm(`Eliminar el mensaje "${variant.title}"?`);

    if (!confirmed) {
      return;
    }

    setDeletingId(variant.id);
    setPageError('');
    setFeedback('');

    try {
      await deleteMessageVariant(user.id, variant.id);

      if (editingId === variant.id) {
        resetForm();
      }

      setFeedback('Mensaje eliminado correctamente.');
      await loadVariants();
    } catch (error) {
      setPageError(formatServiceError(error, 'No se pudo eliminar ese mensaje.'));
    } finally {
      setDeletingId(null);
    }
  }

  return (
    <div className="space-y-6">
      <div className="grid gap-6 xl:grid-cols-[0.95fr_1.35fr]">
        <SectionCard title={editingId ? 'Editar mensaje' : 'Crear mensaje'}>
          <form className="space-y-4" onSubmit={handleSubmit}>
            {feedback ? <NoticeBanner tone="emerald">{feedback}</NoticeBanner> : null}
            {formError ? <NoticeBanner tone="red">{formError}</NoticeBanner> : null}

            <FormField label="Nombre">
              <input
                className="input-field"
                name="title"
                onChange={handleChange}
                placeholder="Ej: Saludo inicial"
                value={formValues.title}
              />
            </FormField>

            <FormField label="Mensaje">
              <textarea
                className="textarea-field"
                name="body"
                onChange={handleChange}
                placeholder="Escribi tu mensaje aca..."
                value={formValues.body}
              />
            </FormField>

            <div className="rounded-3xl border border-slate-200 bg-slate-50 p-4">
              <div className="flex items-center justify-between gap-3">
                <h4 className="text-sm font-semibold text-slate-950">Vista previa</h4>
                <span className="text-xs font-medium uppercase tracking-[0.18em] text-slate-500">
                  {formValues.body.trim().length} caracteres
                </span>
              </div>
              <p className="mt-3 whitespace-pre-wrap text-sm leading-6 text-slate-700">
                {formValues.body.trim() || 'La vista previa aparecera aca mientras escribis.'}
              </p>
            </div>

            <div className="flex flex-wrap gap-3 pt-2">
              <button className="btn-primary" disabled={isSaving} type="submit">
                {isSaving ? 'Guardando...' : editingId ? 'Guardar mensaje' : 'Crear mensaje'}
              </button>
              {editingId ? (
                <button className="btn-secondary" onClick={resetForm} type="button">
                  Cancelar edicion
                </button>
              ) : null}
            </div>
          </form>
        </SectionCard>

        <SectionCard
          action={
            <button className="btn-secondary" disabled={loading} onClick={loadVariants} type="button">
              Actualizar
            </button>
          }
          title="Mis mensajes"
        >
          <div className="space-y-4">
            {pageError ? <NoticeBanner tone="red">{pageError}</NoticeBanner> : null}

            {loading ? (
              <NoticeBanner tone="blue">Cargando mensajes desde local storage...</NoticeBanner>
            ) : variants.length === 0 ? (
              <EmptyState
                description="Crea algunos mensajes para empezar a armar tu biblioteca."
                title="Todavia no hay mensajes"
              />
            ) : (
              <div className="overflow-x-auto">
                <table className="min-w-full divide-y divide-slate-200 text-left">
                  <thead>
                    <tr className="text-xs uppercase tracking-[0.18em] text-slate-400">
                      <th className="pb-3 pr-4 font-semibold">N°</th>
                      <th className="pb-3 pr-4 font-semibold">Vista previa</th>
                      <th className="pb-3 pr-4 font-semibold">Largo</th>
                      <th className="pb-3 pr-4 font-semibold">Actualizado</th>
                      <th className="pb-3 font-semibold">Acciones</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200">
                    {variants.map((variant, index) => (
                      <tr className="text-sm text-slate-700" key={variant.id}>
                        <td className="py-4 pr-4 font-semibold text-slate-950">{index + 1}</td>
                        <td className="py-4 pr-4 text-slate-600">{truncateText(variant.body)}</td>
                        <td className="py-4 pr-4">{variant.body.length} caracteres</td>
                        <td className="py-4 pr-4">{formatDateTime(variant.updatedAt)}</td>
                        <td className="py-4">
                          <div className="flex flex-wrap gap-3">
                            <button className="table-action" onClick={() => handleEdit(variant)} type="button">
                              Editar
                            </button>
                            <button
                              className="table-action text-red-700 hover:text-red-800"
                              disabled={deletingId === variant.id}
                              onClick={() => handleDelete(variant)}
                              type="button"
                            >
                              {deletingId === variant.id ? 'Eliminando...' : 'Eliminar'}
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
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
