export default function StatCard({ label, value, hint, tone = 'blue' }) {
  const toneClasses = {
    blue: 'from-blue-500 to-blue-600',
    slate: 'from-slate-700 to-slate-900',
    emerald: 'from-emerald-500 to-emerald-600',
    amber: 'from-amber-400 to-amber-500',
  };

  return (
    <div className="panel-surface relative overflow-hidden">
      <div
        className={`absolute inset-x-0 top-0 h-1 bg-gradient-to-r ${toneClasses[tone] || toneClasses.blue}`}
      />
      <p className="text-sm font-semibold text-slate-500">{label}</p>
      <h3 className="mt-3 text-3xl font-semibold tracking-tight text-slate-950">{value}</h3>
      <p className="mt-2 text-sm leading-6 text-slate-600">{hint}</p>
    </div>
  );
}
