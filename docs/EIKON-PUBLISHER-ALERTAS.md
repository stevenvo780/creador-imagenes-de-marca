# Fallos y vencimiento del worker de Eikon

El worker de `publisher_worker/`, instalado en `/opt/eikon/publisher_worker` de
server2, rechaza cualquier respuesta no 2xx de `POST /worker/claims`. Conserva
el resultado de los destinos ya procesados, registra `state=failed`, motivo
`claims_unavailable` y código HTTP, y termina con salida 1. Los errores de
transporte de claims también fallan. Las publicaciones retenidas por reglas
de negocio conservan su comportamiento; no se concede ninguna autorización nueva.

## Avisos instalados

- `eikon-publisher@17.service` tiene `OnFailure=eikon-publisher-alert@17.service`.
  El segundo servicio escribe una señal persistente en
  `/var/lib/eikon-publisher-alert-17/failure.json`, incluso si el siguiente ciclo
  funciona. No contiene tokens, cuerpos HTTP, URLs ni contenido de publicaciones.
- En Kratos, el timer **de usuario Steven** `eikon-publisher-watch.timer` consulta
  cada minuto por el SSH existente el snapshot seguro de server2. Ejecuta por
  ruta absoluta `sudo -n /opt/eikon/.venv/bin/python -I
  /opt/eikon/publisher_worker/monitor.py snapshot 17`, sin depender del cwd remoto.
- Usa el bot ya configurado en `~/Documentos/red-servidores/.env`, claves
  `TG_TOKEN` y `TG_CHAT`. No se copian credenciales a server2 ni a otra ubicación.
  El programa sólo confirma entrega cuando Telegram devuelve `ok=true`; eso
  acredita aceptación de la API, no lectura por Steven.
- Las fallas se avisan inmediatamente en el siguiente barrido, como máximo una
  vez por hora. Un evento retenido por ese límite se entrega posteriormente.
  Las entregas confirmadas se guardan individualmente; los errores de Telegram
  se reintentan al siguiente barrido y sólo dejan `monitor_failed` en el journal.
- Vencimiento menor a siete días, o ya vencido: recordatorio diario. Metadatos
  ausentes, ilegibles o que no corresponden al token actual también alertan.
  La caída de Kratos o del propio monitor impide Telegram; revisar su timer/journal
  en las comprobaciones de salud de la flota. No se añade un servicio de pago.

## Renovación del grant

La credencial es opaca: su fecha no está codificada en el token. El snapshot lee
`/etc/eikon/worker-17.grant.json`, que contiene `grant_id`, `expires_at` (epoch UTC)
y `token_sha256`. El hash vincula la fecha a la credencial instalada; no se
devuelve por SSH. El archivo es root:root 0600, al lado de la credencial original.

Al renovar, comprobar la fecha en la autoridad, instalar el token con el proceso
existente y actualizar esos tres campos de forma atómica **en server2**. Leer
allí el token para calcular el hash; nunca imprimirlo ni pasarlo por argumentos,
mensajería o archivos temporales. No usar una fecha calculada a partir del mtime.
La fecha inicial se verificó mediante consulta de sólo lectura a
`publication_grants`: grant 7, tenant 17, política 3, no revocado,
`2026-12-30T23:10:58Z`. Esto no renueva el grant ni la política.

## Comprobación y reversión

```bash
ssh server2 'systemctl show eikon-publisher@17.service -p Result -p ExecMainStatus'
ssh server2 'sudo -n /opt/eikon/.venv/bin/python -I /opt/eikon/publisher_worker/monitor.py snapshot 17'
systemctl --user status eikon-publisher-watch.timer
journalctl --user-unit=eikon-publisher-watch.service -n 10 --no-pager
```

La suite incluye 401/403, otros no 2xx, timeout, éxito vacío, salida y logs del
proceso, límite de siete días, token rotado, configuración ilegible, deduplicado
y entregas parciales. `pytest` y el gate de CI incluyen `publisher_worker/tests`.
No requieren publicaciones reales. Para PostgreSQL usar sólo una BD de prueba;
la verificación de esta entrega usa contenedor efímero en `DOCKER_CONTEXT=lab`.

Respaldo privado previo de server2:
`/opt/eikon/backups/publisher-alerts-20261203/` (root 0700). Contiene los originales
de `client.py`, `__main__.py` y `eikon-publisher@.service`; no copia credenciales ni
outbox. Para revertir:

1. En Kratos: `systemctl --user disable --now eikon-publisher-watch.timer` y
   `systemctl --user stop eikon-publisher-watch.service`.
2. En server2: detener `eikon-publisher@17.timer`, esperar que el servicio termine,
   restaurar con `cp -a` los dos Python al directorio `publisher_worker/` y la
   unidad a `/etc/systemd/system/`, desde ese respaldo.
3. `sudo systemctl daemon-reload` y `sudo systemctl start eikon-publisher@17.timer`;
   comprobar un ciclo y `Result=success`. Los nuevos archivos de monitor pueden
   conservarse inactivos. No tocar token, grant, política, datos ni outbox.

El timer de Kratos usa `Linger=yes`, ya existente. Su instalación de código es
`~/.local/lib/eikon-publisher-watch/`; las unidades viven en
`~/.config/systemd/user/`; el estado privado en `~/.local/state/eikon-publisher-watch/`.
