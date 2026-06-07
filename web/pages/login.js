import Link from 'next/link';
import { useRouter } from 'next/router';
import { useEffect, useState } from 'react';
import { useAuth } from '../lib/auth';
import { getSafeRedirectPath } from '../lib/routes';

export default function LoginPage() {
  const router = useRouter();
  const { signIn } = useAuth();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);

  // Mensajes de error del middleware
  const errorMessages = {
    account_disabled: 'Tu cuenta fue desactivada. Contactá al administrador.',
    account_expired: 'Tu suscripción venció. Contactá al administrador.',
  };

  useEffect(() => {
    const errorParam = router.query.error;
    if (errorParam && errorMessages[errorParam]) {
      setError(errorMessages[errorParam]);
    }
  }, [router.query.error]);

  async function handleSubmit(event) {
    event.preventDefault();
    setError('');
    setIsSubmitting(true);

    const { error: signInError } = await signIn({ email, password });

    if (signInError) {
      setError(signInError.message);
      setIsSubmitting(false);
      return;
    }

    router.replace(getSafeRedirectPath(router.query.next));
  }

  return (
    <div className="min-h-screen bg-[radial-gradient(circle_at_top_left,_rgba(59,130,246,0.18),_transparent_32%),linear-gradient(180deg,_#f8fbff_0%,_#eef4ff_45%,_#f8fafc_100%)]">
      <div className="mx-auto grid min-h-screen max-w-7xl items-center gap-8 px-6 py-8 lg:grid-cols-[1.1fr_0.9fr]">
        <section className="relative overflow-hidden rounded-[2rem] border border-blue-100 bg-slate-950 px-8 py-10 text-white shadow-2xl shadow-blue-100">
          <div className="absolute inset-0 bg-[radial-gradient(circle_at_top_left,_rgba(96,165,250,0.38),_transparent_35%),radial-gradient(circle_at_bottom_right,_rgba(59,130,246,0.22),_transparent_30%)]" />
          <div className="relative space-y-10">
            <div className="space-y-4">
              <div>
                <p className="text-sm font-semibold uppercase tracking-[0.18em] text-blue-200">
                  Insta CLI Outbound
                </p>
                <h1 className="mt-3 max-w-xl text-4xl font-semibold tracking-tight text-white">
                  Sistema Outbound — Generación de conversaciones.
                </h1>
                <p className="mt-4 max-w-2xl text-base leading-7 text-slate-300">
                  Acceso exclusivo para personas dentro del servicio. Iniciá sesión con tu correo y
                  contraseña, gestioná cuentas, clientes potenciales, mensajes y campañas. Potenciá
                  tus ventas con nuestro sistema Outbound.
                </p>
              </div>
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <div className="rounded-3xl border border-white/10 bg-white/5 p-5">
                <p className="text-sm font-semibold text-blue-100">Acceso privado</p>
                <p className="mt-2 text-sm leading-6 text-slate-300">
                  Los usuarios son creados y administrados por el owner. Contacto: +5493541566001
                </p>
              </div>
              <div className="rounded-3xl border border-white/10 bg-white/5 p-5">
                <p className="text-sm font-semibold text-blue-100">Plataforma completa</p>
                <p className="mt-2 text-sm leading-6 text-slate-300">
                  Gestioná tus cuentas, leads, mensajes y campañas desde un solo lugar.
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
            <h2 className="text-3xl font-semibold tracking-tight text-slate-950">Bienvenido</h2>
            <p className="text-sm leading-6 text-slate-600">
              Iniciá sesión con tu correo electrónico y contraseña.
            </p>
          </div>

          <div className="mt-8">
            <form className="space-y-5" onSubmit={handleSubmit}>
              <div>
                <label className="mb-2 block text-sm font-semibold text-slate-700" htmlFor="email">
                  Email
                </label>
                <input
                  autoComplete="email"
                  className="input-field"
                  id="email"
                  onChange={(event) => setEmail(event.target.value)}
                  placeholder="owner@example.com"
                  required
                  type="email"
                  value={email}
                />
              </div>

              <div>
                <label className="mb-2 block text-sm font-semibold text-slate-700" htmlFor="password">
                  Password
                </label>
                <input
                  autoComplete="current-password"
                  className="input-field"
                  id="password"
                  onChange={(event) => setPassword(event.target.value)}
                  placeholder="Enter your password"
                  required
                  type="password"
                  value={password}
                />
              </div>

              {error ? (
                <div className="rounded-2xl border border-red-100 bg-red-50 px-4 py-3 text-sm text-red-700">
                  {error}
                </div>
              ) : null}

              <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-600">
                Si aún no tenés credenciales, contactá al owner: +5493541566001 para que pueda
                crearlas.
              </div>

              <button
                className="btn-primary w-full justify-center"
                disabled={isSubmitting}
                type="submit"
              >
                {isSubmitting ? 'Ingresando...' : 'Ingresar'}
              </button>
            </form>
          </div>

          <div className="mt-8 text-sm text-slate-600">
            El acceso es administrado por el owner. Los usuarios son creados manualmente por el
            propietario del workspace.
          </div>
        </section>
      </div>
    </div>
  );
}
