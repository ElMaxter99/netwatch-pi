<h1 align="center">📡 Netwatch Pi</h1>
<p align="center"><strong>Cuando Internet se corta, deja un registro que puedes enseñar.</strong></p>
<p align="center">Raspberry Pi OS / Linux · Python 3.12 · Docker Compose · SQLite</p>
<p align="center">
  <a href="#arranque">Arranque rápido</a> ·
  <a href="#diagnostico">Leer los cortes</a> ·
  <a href="#exportar">Exportar evidencias</a> ·
  <a href="#alertas-por-correo">Alertas por correo</a>
</p>

---

Netwatch mide la conexión **desde dentro de casa, por Ethernet**. Cada **15 segundos** compara la respuesta del router, dos conexiones externas por IP y la resolución DNS. Guarda el resultado con fecha y zona horaria, aunque en ese momento no haya Internet.

> **V2:** historial persistente, API local de solo lectura y alertas opcionales por correo. El monitor no requiere cuenta externa si las alertas están desactivadas. No abre un puerto accesible desde la red.

```mermaid
flowchart LR
    Pi["Raspberry Pi por Ethernet"] --> R["Router: ping"]
    Pi --> W["Internet: TCP a dos IP"]
    Pi --> D["Resolución DNS"]
    R --> S["Muestra con hora local"]
    W --> S
    D --> S
    S --> DB[(SQLite)]
    DB --> API["Estado y CSV en localhost"]
```

<a id="arranque"></a>

## Arranque rápido

En la Raspberry, con Docker Engine y el complemento Compose instalados:

```bash
git clone https://github.com/ElMaxter99/netwatch-pi.git
cd netwatch-pi
cp -n .env.example .env
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8788/status | python3 -m json.tool
```

En una conexión sana, busca **`monitor: ok`**, las dos rutas por **`eth0`** y **`estado: OK`**. Si la primera consulta devuelve 503, espera unos segundos a que se guarde la primera muestra. Si no arranca, mira `docker compose logs --tail=50 netwatch`.

| URL en `127.0.0.1:8788` | Qué responde |
|---|---|
| `/healthz` | ¿El monitor está guardando muestras nuevas? 200 si sí, 503 si no. Puede dar 200 aunque Internet esté caído. |
| `/status` | Última muestra, hora, interfaz y diagnóstico orientativo. |
| `/export.csv?hours=24` | Descarga del histórico; admite entre 1 y 168 horas. |

## Operar Netwatch con un solo comando

En la carpeta del repo, ejecuta `./netwatchctl.sh help` para ver las opciones. También puedes invocarlo por su ruta absoluta desde cualquier carpeta.

| Comando | Qué hace |
|---|---|
| `./netwatchctl.sh status` / `check` | Estado de Docker / última muestra de red. |
| `./netwatchctl.sh start` / `stop` | Arranca y espera a que esté sano / detiene solo Netwatch. |
| `./netwatchctl.sh reboot` | Reinicia el contenedor. No reinicia la Raspberry ni vuelve a leer `.env`. |
| `./netwatchctl.sh apply` | Recrea el contenedor después de editar `.env`, sin reconstruir la imagen. |
| `./netwatchctl.sh update` | Hace `git pull --ff-only`, reconstruye y espera a que el servicio esté sano. |
| `./netwatchctl.sh rebuild` | Reconstruye desde el código local, sin hacer `git pull`. |
| `./netwatchctl.sh logs` / `follow` | Últimas líneas / logs en directo. |
| `./netwatchctl.sh mail-test` | Envía un correo real al destinatario configurado. |

Ningún comando elimina el volumen SQLite. Si Git detecta una divergencia, `update` se detiene antes de reconstruir. Con el alias `reboot`, el arranque del contenedor puede tardar unos segundos; comprueba el estado con `check`.

<a id="diagnostico"></a>

## Cómo leer un corte

| Lo que ves en varias muestras | Qué comprobar |
|---|---|
| **`SALIDA_IPV4_FALLA`** | El router responde por Ethernet y fallan ambos destinos externos. Es el patrón más útil para soporte de fibra, aunque no identifica por sí solo la causa. |
| `SIN_RUTA_IPV4`, `INTERFAZ_NO_ESPERADA` o `RUTAS_DISTINTAS` | Comprueba cable, interfaz, rutas o VPN antes de atribuirlo al operador. |
| `FALLO_LOCAL_O_SALIDA` o `PING_ROUTER_ANOMALO` | Compara el ping al router con una referencia normal y revisa la red local. |
| `SONDA_EXTERNA_PARCIAL` | Solo falló un destino externo. No lo cuentes como caída general. |
| `RESOLUCION_FALLA` | Las IP responden, pero el contenedor no ha podido resolver el nombre de control. Revisa DNS y ten en cuenta la caché. |
| **`OK` por cable, pero fallan dispositivos por Wi-Fi** | Revisa el Wi-Fi por separado. Netwatch no mide la radio ni los dispositivos inalámbricos. |

Las sondas externas intentan abrir **TCP/443** hacia `1.1.1.1` y `8.8.8.8`; no necesitan DNS. Si **solo** falla un monitor externo como UptimeRobot mientras Netwatch marca `OK`, revisa también el servicio publicado, el dominio y la IP pública.

<a id="exportar"></a>

## Exportar evidencias para soporte

```bash
curl -fsS 'http://127.0.0.1:8788/export.csv?hours=24' -o netwatch.csv
tail -n 5 netwatch.csv
```

Anota **inicio y fin aproximados del corte**, qué dispositivos fallaron y qué siguió funcionando por cable. Para el proveedor, adjunta las filas del intervalo con un minuto antes y después y, si coincide, el historial de UptimeRobot. Usa la misma zona horaria en ambos registros. Una fila suelta o un hueco sin muestras no bastan para atribuir un corte.

## Alertas por correo

Actualiza el repositorio y amplía tu `.env` local. Elige **solo un proveedor**. Si no activas ninguno, `ALERT_PROVIDER=off` deja el monitor como estaba.

### Opción A · Resend

Usa un remitente de un dominio verificado en Resend y una clave con permiso de envío. Sustituye los valores de ejemplo:

```dotenv
ALERT_PROVIDER=resend
ALERT_FROM=monitor@example.com
ALERT_TO=tu-correo@example.net
RESEND_API_KEY='re_TU_CLAVE'
```

[Configurar dominios en Resend](https://resend.com/docs/dashboard/domains/introduction)

### Opción B · SMTP

Usa los valores de tu proveedor. El puerto por defecto es **587 para STARTTLS** o **465 para TLS directo** (`SMTP_SECURITY=ssl`). Si tu relay no requiere autenticación, omite tanto usuario como contraseña. El servidor debe ofrecer TLS con un certificado válido.

```dotenv
ALERT_PROVIDER=smtp
ALERT_FROM=monitor@example.com
ALERT_TO=tu-correo@example.net
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USER=monitor@example.com
SMTP_PASSWORD='TU_CONTRASEÑA_O_CLAVE_DE_APP'
```

`ALERT_TO` admite una dirección. Mantén las claves en tu Raspberry; no compartas tu `.env` ni la salida completa de `docker compose config`.

### Aplicar y verificar

```bash
git pull --ff-only
# Edita .env con uno de los bloques anteriores.
docker compose up -d --build
docker compose exec netwatch python alerts.py --test
curl -fsS http://127.0.0.1:8788/status | python3 -m json.tool
```

El comando `--test` **sí envía un correo real a la dirección que configuraste**, sin crear una incidencia. Comprueba que llega a la bandeja. Si `/status` muestra `alertas.proveedor: error_config`, consulta `docker compose logs --tail=50 netwatch`; el monitor sigue registrando muestras aunque no pueda activar el correo.

**Cuándo avisa:** tras **3 muestras seguidas** con el router accesible y ambas sondas IPv4 externas caídas. Envía recuperación tras **2 muestras** con las dos sondas externas de nuevo accesibles. DNS, Wi-Fi y fallos de una sola sonda no disparan por sí solos estos avisos.

Si no puede enviar durante el corte, conserva los avisos en SQLite y los reintenta, en orden, al volver la conexión. El texto muestra la hora de las muestras, no la del envío. Una configuración errónea o una interrupción de SMTP/Resend puede retrasarlos. Se genera un evento de cada tipo por incidencia; el envío puede repetirse si el proveedor lo aceptó pero el monitor no recibió la respuesta. Resend deduplica reintentos de la misma clave durante su ventana documentada.

## Configuración

| Variable de `.env` | Por defecto | Para qué sirve |
|---|---|---|
| `PORT` | `8788` | Puerto local de la API. |
| `CHECK_INTERVAL` | `15` | Segundos entre muestras; mínimo 10. |
| `EXPECTED_INTERFACE` | `eth0` | Interfaz Ethernet que se espera usar. |
| `MONITOR_TZ` | `Europe/Madrid` | Zona horaria de las muestras y el CSV. |
| `RETENTION_DAYS` | `30` | Días que se guardan en SQLite. |

El volumen `netwatch_data` conserva el histórico al recrear el contenedor. **`docker compose down -v` lo borra.** No publiques el `.env` real, los CSV, la base de datos ni los logs.

En Docker sobre Linux, `network_mode: host` permite observar las rutas que usa la Pi. La API solo escucha en `127.0.0.1`. No añadas `ports:` ni abras el puerto en el router. Se eliminan las capacidades del contenedor salvo `NET_RAW`, necesaria para el ping.

<details>
<summary><strong>Consultar el estado desde Windows sin exponer la API</strong></summary>

En PowerShell, abre un túnel SSH y deja esa ventana abierta:

```powershell
ssh -N -L 8788:127.0.0.1:8788 USUARIO@HOST_DE_LA_PI
```

Abre [el estado local](http://127.0.0.1:8788/status) en el navegador. Sustituye el usuario y el host por los que ya usas para entrar en tu Pi.

</details>

<details>
<summary><strong>Validar el despliegue y retirar el script anterior</strong></summary>

1. Si el script antiguo sigue activo, mantenlo hasta validar el contenedor. Espera al menos 45 segundos, exporta y comprueba que las horas avanzan de 15 en 15 segundos.
2. Ejecuta `docker compose up -d --force-recreate`. Cuando `/healthz` vuelva a responder, exporta otra vez: deben seguir las filas anteriores.
3. Identifica el proceso antiguo con `pgrep -af '[p]ython3 monitor-digi\.py'`. Verifica su comando con `ps -p PID -o args=` y solo entonces páralo con `kill PID`. Conserva su CSV; Netwatch no lo importa automáticamente.

Si quieres probar una caída real, hazlo con acceso local y sin perjudicar otros servicios. Interrumpe solo la WAN y conserva la LAN conectada: `/healthz` debería seguir en OK y `/status` registrar la pérdida de salida si el router responde y fallan las dos IP. Restaura la WAN y comprueba la recuperación. No desconectes el cable de la Pi si dependes de SSH.

</details>

## Pruebas y próximos pasos

```bash
python3 -m unittest discover -s tests -v
```

- [x] Sondeo por Ethernet, histórico, diagnóstico y exportación.
- [x] Alertas SMTP o Resend por entorno, con cola persistente y correo de prueba.
- [ ] Panel para ver cortes y descargar datos; Nginx con acceso autenticado si se publica.

[Documentación de la red de host en Docker](https://docs.docker.com/compose/how-tos/networking/#change-the-network-mode)
