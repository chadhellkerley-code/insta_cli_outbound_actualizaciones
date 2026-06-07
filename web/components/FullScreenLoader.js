export default function FullScreenLoader({ label = 'Loading...' }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-100 px-6">
      <div className="panel-surface max-w-md text-center">
        <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-full border border-blue-100 bg-blue-50">
          <div className="h-6 w-6 animate-spin rounded-full border-2 border-blue-600 border-t-transparent" />
        </div>
        <h1 className="mt-6 text-xl font-semibold text-slate-950">{label}</h1>
        <p className="mt-2 text-sm leading-6 text-slate-600">
          Preparing your workspace and checking authentication.
        </p>
      </div>
    </div>
  );
}
