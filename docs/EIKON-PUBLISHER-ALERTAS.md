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

## Archivo de horas: consultar sólo cuando toca

Con `EIKON_PUBLISHER_SCHEDULE_URI`, Eikón escribe
`{"version", "tenant", "written_at", "windows", "missed"}` (sólo horas) al
programar, sustituir, cancelar, retener, tomar y reportar. El temporizador de
server2 sigue corriendo cada minuto, lee ese objeto sin llamar a Eikón y sólo
llama (`publisher_worker/gate.py`):

- desde un minuto antes de una hora programada hasta que caduca, y después
  mientras un archivo sin aviso conserve la ventana vencida (si el archivo tiene
  aviso o sólo la recuerda, hasta una consulta buena 5 minutos posterior al
  vencimiento, por desfase de relojes);
- si el outbox tiene un intento sin cerrar;
- dos veces al día, desde las 08:50 y las 22:35 de Bogotá, lo que además
  refresca el archivo;
- si cambió el token o la última consulta no terminó bien, hasta que una salga
  bien;
- si el archivo falta, no se lee, no es válido, tiene más de 26 h o no se
  reescribió tras la última consulta: 22:40–00:59 y 06:00, 08:50, 08:55, 12:00 y
  18:00 (más las horas que ya conocía), con aviso.

Sin la variable, ambos lados se comportan como antes. Al programar, la hora se
escribe en el archivo antes de confirmar en la base y se refresca después. Si no
se puede escribir (plazo total de 10 s), no queda nada programado: la API y la
herramienta MCP responden `503 schedule_signal_unavailable` y **hay que repetir**
la misma solicitud. Repetir es idempotente. Una escritura sin confirmación deja
a lo sumo una ventana de más, que sólo causa consultas.

| Lado | Variable | Valor |
|---|---|---|
| Cloud Run | `EIKON_PUBLISHER_SCHEDULE_URI` | `gs://CUBO/tenant-{tenant}.json` (con `{tenant}` literal) |
| server2, `publisher-17.env` | `EIKON_PUBLISHER_SCHEDULE_URI` | `gs://CUBO/tenant-17.json` |
| server2, `publisher-17.env` | `EIKON_PUBLISHER_SCHEDULE_CREDENTIALS` | ruta del JSON de la cuenta lectora |

El cubo es propio y privado. La identidad de Cloud Run necesita
`roles/storage.objectUser` en él; la de server2, una cuenta de servicio aparte
con `roles/storage.legacyObjectReader` sólo en ese cubo (server2 sólo descarga ese
objeto, no lista). El JSON lleva el mismo dueño y
modo que el token del worker. server2 no necesita paquetes Python nuevos: usa
`httpx`, ya instalado, y `/usr/bin/openssl`.

El vigía avisa además si una publicación caduca sin enviarse (o «pudo caducar;
revisar» cuando el archivo no sirve y venció una hora conocida), si el
temporizador no está activo y habilitado en dos lecturas seguidas o lleva más de
10 minutos sin barrer, si el archivo no sirve, si un intento lleva más de 2 h sin
cerrar (server2 consulta cada minuto mientras tanto) y si server2 no responde por SSH: a los 2 minutos cerca de una
publicación o entre 22:30 y 00:59, a los 30 en otro momento.

### Probar que el aviso llega (en Kratos)

```bash
cd ~/.local/lib/eikon-publisher-watch
# Seis mensajes marcados [PRUEBA SIMULADA]; no toca server2 ni el estado real.
python3 -m publisher_worker.monitor simulate 17 --telegram-env ~/Documentos/red-servidores/.env
# Camino real de un SSH caído, con estado aparte; termina con monitor_failed.
echo '{"_ssh":{"since":0}}' > /tmp/eikon-prueba.json
python3 -m publisher_worker.monitor watch 17 --server no-existe.invalid \
  --state /tmp/eikon-prueba.json --telegram-env ~/Documentos/red-servidores/.env
```

Después de una renovación del grant no hay que borrar estado: al cambiar el token,
el siguiente barrido consulta aunque no toque, y repite hasta que una consulta
sale bien. Un barrido manual prueba así la credencial nueva.

## Renovación del grant

La credencial es opaca: su fecha no está codificada en el token. El snapshot lee
`/etc/eikon/worker-17.grant.json`, que contiene `grant_id`, `expires_at` (epoch UTC)
y `token_sha256`. El hash vincula la fecha a la credencial instalada; no se
devuelve por SSH. El archivo es root:root 0600, al lado de la credencial original.

Al renovar, comprobar la fecha en la autoridad, instalar el token con el proceso
existente y actualizar esos tres campos de forma atómica **en server2**. Leer
allí el token para calcular el hash; nunca imprimirlo ni pasarlo por argumentos,
mensajería o archivos temporales. No usar una fecha calculada a partir del mtime.
El permiso se renovó el 2026-12-27 y vence el 2027-01-26. La hora exacta se
comprueba en la autoridad (`publication_grants`) y en
`/etc/eikon/worker-17.grant.json`.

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
