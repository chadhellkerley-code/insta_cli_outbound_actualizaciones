import Link from 'next/link';

export default function AuthLayout({
  title,
  subtitle,
  footer,
  children,
}) {
  return (
    <div className="min-h-screen bg-[radial-gradient(circle_at_top_left,_rgba(59,130,246,0.18),_transparent_32%),linear-gradient(180deg,_#f8fbff_0%,_#eef4ff_45%,_#f8fafc_100%)]">
      <div className="mx-auto grid min-h-screen max-w-7xl items-center gap-8 px-6 py-8 lg:grid-cols-[1.1fr_0.9fr]">
        <section className="relative overflow-hidden rounded-[2rem] border border-blue-100 bg-slate-950 px-8 py-10 text-white shadow-2xl shadow-blue-100">
          <div className="absolute inset-0 bg-[radial-gradient(circle_at_top_left,_rgba(96,165,250,0.38),_transparent_35%),radial-gradient(circle_at_bottom_right,_rgba(59,130,246,0.22),_transparent_30%)]" />
          <div className="relative space-y-10">
            <div className="space-y-4">
              <div className="inline-flex items-center rounded-full border border-white/15 bg-white/10 px-3 py-1 text-xs font-semibold uppercase tracking-[0.18em] text-blue-100">
                SaaS deployment test
              </div>
              <div>
                <p className="text-sm font-semibold uppercase tracking-[0.18em] text-blue-200">
                  Insta CLI Outbound
                </p>
                <h1 className="mt-3 max-w-xl text-4xl font-semibold tracking-tight text-white">
                  Launch-ready control panel for outbound operations.
                </h1>
                <p className="mt-4 max-w-2xl text-base leading-7 text-slate-300">
                  Owner-managed access only. Sign in with your Firebase email/password account and
                  manage accounts, leads, messages, campaigns, and local agent visibility from one
                  clean dashboard.
                </p>
              </div>
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <div className="rounded-3xl border border-white/10 bg-white/5 p-5">
                <p className="text-sm font-semibold text-blue-100">Private owner access</p>
                <p className="mt-2 text-sm leading-6 text-slate-300">
                  Workspace users are created manually, with no self-serve signup path.
                </p>
              </div>
              <div className="rounded-3xl border border-white/10 bg-white/5 p-5">
                <p className="text-sm font-semibold text-blue-100">Clean deployment path</p>
                <p className="mt-2 text-sm leading-6 text-slate-300">
                  Pages-router structure stays simple and Vercel-friendly for the first real test.
                </p>
              </div>
            </div>

            <div className="rounded-3xl border border-white/10 bg-white/5 p-6">
              <p className="text-sm font-semibold uppercase tracking-[0.18em] text-blue-100">
                Included sections
              </p>
              <div className="mt-4 flex flex-wrap gap-3 text-sm text-slate-200">
                {['Dashboard', 'Accounts', 'Leads', 'Messages', 'Campaigns', 'Settings'].map(
                  (item) => (
                    <span
                      className="rounded-full border border-white/10 bg-white/10 px-3 py-2"
                      key={item}
                    >
                      {item}
                    </span>
                  )
                )}
              </div>
            </div>
          </div>
        </section>

        <section className="panel-surface mx-auto w-full max-w-lg">
          <div className="space-y-2">
            <Link className="text-sm font-semibold text-blue-600" href="/">
              Insta CLI Outbound
            </Link>
            <h2 className="text-3xl font-semibold tracking-tight text-slate-950">{title}</h2>
            <p className="text-sm leading-6 text-slate-600">{subtitle}</p>
          </div>

          <div className="mt-8">{children}</div>

          {footer ? <div className="mt-8 text-sm text-slate-600">{footer}</div> : null}
        </section>
      </div>
    </div>
  );
}
