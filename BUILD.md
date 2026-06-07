# Como generar el .exe

## Build recomendado

Ejecuta desde la raiz del repo:

```bat
build_agent_exe.bat
```

Ese flujo ahora hace todo esto automaticamente:

- instala o actualiza las dependencias Python desde `requirements.txt`
- instala `PyInstaller` si falta
- instala `Chromium` de Playwright si falta
- valida `agent/.env`
- genera el `.exe` standalone

## Validacion antes de vender o distribuir

Antes de entregar un build nuevo, corre:

```bat
python -m compileall agent worker scripts
```

El runtime de Chrome queda protegido por defecto contra flags no soportados,
incluido `--disable-blink-features=AutomationControlled`. No actives
`INSTA_CLI_ALLOW_UNSUPPORTED_CHROME_FLAGS=1` en builds de cliente salvo que sea
una prueba tecnica controlada, porque ese opt-in vuelve a permitir el banner de
Chrome.

## Requisitos previos

- Tener Python disponible en Windows
- Tener `agent/.env` completo, porque el build lo embebe dentro del ejecutable

## Salida del build

El ejecutable queda en:

```text
build/standalone/dist/InstaCliOutboundAgent.exe
```

Ademas, el script copia una version al escritorio del usuario que corre el build.
