# Kubo OS

El "sistema operativo" que sí se puede controlar: **CoreELEC / LibreELEC** (Kodi
como OS) en un box barato por HDMI. Este directorio es el aprovisionamiento: deja
cualquier Kodi en español, con el hub Kubo y el webserver abierto, en un comando.

La Roku TV **no** entra aquí: su bootloader es firmado y no acepta código sin
firmar, así que no existe (ni existirá) forma de meterle otro OS. La TV es el
monitor; el OS vive en el aparato de HDMI.

## Hardware

| Opción | Costo aprox. | Notas |
|---|---|---|
| S905X4 (HK1 RBOX X4 / X96 X4) + CoreELEC en microSD | ~MX$1,000 | el plan del HANDOFF; CoreELEC desde SD, SSH, CEC |
| Raspberry Pi 5 + LibreELEC | ~MX$2,000+ | Linux completo, más caro |
| Laptop + HDMI (hoy) | $0 | `kubo tv`; ocupa la laptop |

## Uso

```
# 1. el box arranca CoreELEC/LibreELEC con el webserver de Kodi activo
# 2. desde la laptop:
./provision.sh --host http://192.168.68.50:8080
```

Eso deja idioma es-MX, país México, webserver sin auth (LAN de casa) y verifica
todo por JSON-RPC. Para addons, con el `userdata` montado:

```
./provision.sh --host http://192.168.68.50:8080 \
               --addons ~/kubo/repo/addons --profile /mnt/box/.kodi
```

## Trampas conocidas

- **No cambiar `services.webserverport` en caliente**: Kodi renegocia el bind y
  se queda en un puerto raro (visto 8095) con respuestas 204 vacías hasta
  reiniciarlo.
- En esta laptop el 8080 IPv4 lo tiene Villa Gym, así que Kodi vive en
  `http://[::1]:8080` (IPv6). En el box será `http://<ip>:8080` normal.
- El instalador de Roku usa Digest (`curl --digest`); el de Kodi no.
