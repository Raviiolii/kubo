# Kubo para Roku

Canal nativo (SceneGraph) del hub Kubo para la Roku TV. Reemplaza el "no hay Kodi
en Roku" con algo propio: un catálogo en español que **reproduce** el cine libre
del `content.json` de `~/kubo-app`, sin cuenta y sin laptop.

## Estado

- Probado en la 50" ATVIO (Roku OS 16.0.4): 18 títulos, playback MP4 real
  (`/query/media-player` → `state=play`), BACK regresa a la cuadrícula.
- Instalado como canal de desarrollo (`dev`), se lanza con `roku launch dev`.

## Uso

```
export ROKU_DEV_PASS=...      # la contraseña de developer mode de la TV
./resolve.py                  # (opcional) recalcula URLs de archive.org
./build.sh                    # empaqueta kubo.zip
./build.sh install            # instala y lanza en la TV
```

## Límites que impone Roku (no son bugs)

- **Un canal no puede lanzar otro canal**: Roku prohibió usar ECP desde dentro de
  un canal, así que Kubo no puede abrir Netflix/Pluto por ti. Por eso el canal
  reproduce contenido propio en vez de ser un lanzador.
- Sin root ni shell: developer mode = instalador + consola BrightScript + árbol
  de UI (`/query/app-ui`), nada más.
- El instalador usa **Digest** auth (`curl --digest -u rokudev:<pass>`); con Basic
  siempre da 401.
