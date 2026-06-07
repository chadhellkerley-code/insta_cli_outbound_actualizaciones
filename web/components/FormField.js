export default function FormField({ label, hint, children }) {
  return (
    <label className="block">
      <span className="label-text">{label}</span>
      {hint ? <span className="mt-1 block text-xs leading-5 text-slate-500">{hint}</span> : null}
      <div className="mt-3">{children}</div>
    </label>
  );
}
