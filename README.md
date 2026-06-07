# Insta CLI Outbound

Panel web y agente local para operaciones outbound con cuentas de Instagram.

La fuente de verdad de datos es SQLite local. Las cuentas, proxies, leads,
mensajes, configuracion, metricas, sesiones y perfiles de navegador se guardan
en la maquina donde corre el agente.

## Estructura

```text
web/       Next.js UI
agent/     FastAPI local + launcher
worker/    SQLite, Playwright, campanas, warmup y runtime
scripts/   utilidades locales
data/      base SQLite en modo desarrollo
profiles/  perfiles persistentes de Chrome en modo desarrollo
cookies/   snapshots de cookies en modo desarrollo
runtime/   session state y runtime local en modo desarrollo
```

## Datos Locales

El agente usa `INSTA_CLI_BASE` como carpeta base. Si no esta definido, usa la
raiz del proyecto. El launcher de Windows usa por defecto:

```text
C:\Users\<usuario>\InstaCliOutbound
```

Rutas principales:

```text
<base>\data\instacli.db
<base>\profiles\<cuenta>
<base>\cookies\<cuenta>-cookies.json
<base>\runtime\<cuenta>-state.json
<base>\browsers\managed-chrome
```

## Web

```sh
cd web
npm install
npm run dev
```

Build:

```sh
npm run build
npm start
```

## Agente Local

```sh
cd agent
python launcher.py --base-dir C:\Users\Usuario\InstaCliOutbound --port 43125
```

El agente expone la API en:

```text
https://127.0.0.1:43125
```

## Verificacion

```sh
cd web
npm test

cd ..
python -m unittest test_account_cleanup.py test_audit_local_state.py
```

## Notas

- Google Chrome local es requerido para perfiles persistentes.
- Firebase Auth maneja el login del panel.
- SQLite local maneja los datos operativos.
