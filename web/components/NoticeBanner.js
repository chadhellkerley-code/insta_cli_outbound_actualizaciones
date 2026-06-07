const toneClasses = {
  blue: 'border-blue-200 bg-blue-50 text-blue-800',
  emerald: 'border-emerald-200 bg-emerald-50 text-emerald-800',
  amber: 'border-amber-200 bg-amber-50 text-amber-800',
  red: 'border-red-200 bg-red-50 text-red-800',
  slate: 'border-slate-200 bg-slate-50 text-slate-700',
};

export default function NoticeBanner({ children, tone = 'slate' }) {
  return (
    <div className={`rounded-2xl border px-4 py-3 text-sm ${toneClasses[tone] || toneClasses.slate}`}>
      {children}
    </div>
  );
}
