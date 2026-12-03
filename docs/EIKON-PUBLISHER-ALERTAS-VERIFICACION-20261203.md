# Evidencia: alertas del publicador, 3 de diciembre de 2026

Código de ejecución: `46ed57e3bc175a62b68b48ec88689e2036aeed8b`.
PR: https://github.com/stevenvo780/creador-imagenes-de-marca/pull/4,
apilado sobre el PR #3. Revisión independiente final: sin hallazgos P1/P2 pendientes.

## Server2 y avisos

1. Los originales instalados coincidían por SHA256 con el worktree inicial.
   Respaldo root 0700 en `/opt/eikon/backups/publisher-alerts-20261203/`.
2. Tras instalar, los SHA256 de `client.py`, `__main__.py` y `monitor.py`
   coinciden entre repo y `/opt/eikon/publisher_worker/`.
3. Ciclo real en unidad QA con configuración existente y el mismo outbox:
   `claims_response: http_status=200`, `state=idle`, `processed=0`,
   `Result=success`, `ExecMainStatus=0`. No hubo publicaciones en ese ciclo.
4. Otra unidad QA, con token y outbox sintéticos y `httpx.MockTransport`:
   `state=failed`, `reason=claims_unavailable`, `http_status=403`,
   `Result=exit-code`, `ExecMainStatus=1`. Activó `OnFailure`, cuyo journal
   confirmó `failure_recorded`. El 403 no hizo ninguna petición de red real.
5. El monitor aceptó ese marcador y Telegram respondió correctamente al aviso
   identificado como prueba simulada. Otro aviso con vencimiento ficticio a seis
   días también fue aceptado por Telegram. Eso no acredita lectura por Steven.
6. Las señales de QA se archivaron en el respaldo privado y se utilizó un estado
   de dedup separado para las pruebas. No retrasan la primera alarma real.
7. Ambos timers están activos. El watcher instalado en Kratos deja repetidamente
   `monitor_ok`, `notifications_sent=0`, `Result=success`, `ExecMainStatus=0`.
   El snapshot limpio confirma `failure_at=0`, grant válido y servicio correcto.

Consulta de sólo lectura a la autoridad: grant 7, tenant 17, política 3,
sin revocación, vencimiento **2026-12-30T23:10:58Z**. Los metadatos se calcularon
en server2, al lado del token original. No se renovó ninguna credencial o política.

## Pruebas y límites

- Suite completa con SQLite y PostgreSQL efímero en `docker-lab`:
  **2258 aprobadas, 2 omitidas, 2114.76 segundos**. Las dos omisiones son demos
  de ranking no generadas (`tests/test_ranking_isotype_penalty.py`, líneas 63 y 104).
  Los cuatro casos añadidos después de iniciar esa corrida se comprobaron en la
  ejecución final de 20 regresiones; el descubrimiento actual reúne 2264 casos.
- La corrida adicional de cobertura en un contenedor mínimo encontró inicialmente
  ausencia de `libatomic`/Chromium. Se instalaron sólo allí y esos fallos desaparecieron.
  Esa corrida redundante se canceló tras terminar la suite completa anterior;
  no se presenta una medición final de cobertura.

- Regresiones finales del arreglo: **20 aprobadas**; incluyen códigos no 2xx,
  salida del proceso, umbral de siete días, rotación del token, configuración
  ilegible, dedup y persistencia de entregas parciales.
- Frontend: **71 aprobadas** y build correcto.
- Ruff 0.15: `check .` correcto y formato de los 19 archivos del worker correcto.
  Mypy en el entorno existente, FastAPI 0.143: **105 módulos sin errores**.
- La base tiene diferencias de formato en dos archivos ajenos al arreglo.
  Ruff 0.16/0.17 añade 43 RUF036 sobre código sin modificar; Mypy con FastAPI
  0.165 recién instalado marca 21 incompatibilidades en `webapp/app.py`.
  Estos límites se dejaron explícitos en el PR, sin modificar ese código.
- GitHub Actions del PR #4, run `47139162227`, no arrancó sus tres jobs:
  `The job was not started because your account is locked due to a billing issue.`
  GitGuardian pasó. No se modificó facturación ni se reintentó el bloqueo.

La ficha `pen-mx3wqwe39759` conserva pendientes de revisión del Coordinador,
facturación de GitHub y renovaciones por Steven/owner: conexión Instagram antes
del 11-dic según el contexto de la ficha, y política/grant antes del 30-dic.
Ver [operación y reversión](EIKON-PUBLISHER-ALERTAS.md).
