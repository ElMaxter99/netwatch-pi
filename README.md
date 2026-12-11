# netwatch-pi · V1

Monitor de conectividad IPv4 para Raspberry Pi OS / Linux. Guarda una muestra cada 15 s en SQLite y expone una API de solo lectura en localhost. No envía correos ni expone un puerto a la red.

## Arrancar en la Raspberry

Requiere Docker Engine con el complemento Compose. Desde esta carpeta:

```bash
docker compose version
test -e .env || cp .env.example .env
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8788/healthz
curl -fsS http://127.0.0.1:8788/status | python3 -m json.tool
```

Si usas otro puerto, cambia `PORT` en `.env` y en los comandos. Si tienes otra interfaz Ethernet, cambia `EXPECTED_INTERFACE`. La red de host permite observar la ruta real de Linux; el servicio sigue escuchando solo en `127.0.0.1`. No declares `ports:` ni abras el puerto en el router. El único permiso adicional es `NET_RAW` para el ping.

## Validar y sustituir el script anterior

1. Deja funcionando el script antiguo durante la comprobación. Verifica que `/healthz` devuelve `"monitor": "ok"` y que `/status` muestra `eth0` para ambos destinos, ping al router `OK` y estado `OK` cuando la conexión está bien.
2. Espera al menos 45 s. Exporta el CSV y comprueba que las horas avanzan de 15 en 15 segundos:
   ```bash
   curl -fsS 'http://127.0.0.1:8788/export.csv?hours=1' -o netwatch.csv
   tail -n 5 netwatch.csv
   ```
3. Prueba que el histórico sobrevive al recrear el servicio:
   ```bash
   docker compose up -d --force-recreate
   ```
   Espera a que vuelva a responder `/healthz`, exporta otra vez y comprueba que siguen las filas anteriores. No uses `docker compose down -v`: borra el volumen.
4. Solo cuando hayas validado lo anterior, localiza el script viejo:
   ```bash
   pgrep -af '[p]ython3 monitor-digi.py'
   ```
   Sustituye PID por el número obtenido. Comprueba el comando con `ps -p PID -o args=` y solo si es el script viejo, ejecuta `kill PID`. Conserva su CSV: no se importa automáticamente.

No desconectes el cable de la Raspberry mientras la administras por SSH. Si quieres testar una caída real en una ventana segura, con acceso local y sin perjudicar otros servicios, interrumpe solo la WAN y conserva conectada la LAN. Lo esperado: `/healthz` sigue en OK y `/status` cambia a `SALIDA_IPV4_FALLA` si el router responde y fallan ambos destinos externos. Restaura la WAN y verifica recuperación.

## Cómo leerlo

| Ruta | Uso |
|---|---|
| `/healthz` | HTTP 200 si guarda muestras nuevas; 503 si se queda atrás. No confunde Internet caído con monitor caído. |
| `/status` | Última muestra, hora con desfase, interfaces y diagnóstico orientativo. |
| `/export.csv?hours=24` | CSV acotado a las últimas 1–168 h. Por defecto, 24 h. |

- `SALIDA_IPV4_FALLA`: el router responde por la ruta esperada, pero fallan ambas conexiones externas. Si se repite en varias filas, adjúntalo a DIGI junto al intervalo local y al historial de UptimeRobot. No identifica por sí solo si la causa es el router, la WAN o el operador.
- `SIN_RUTA_IPV4`, `INTERFAZ_NO_ESPERADA` o `RUTAS_DISTINTAS`: primero revisa ruta, cable, VPN o interfaz. No lo clasifiques como caída del proveedor.
- `SONDA_EXTERNA_PARCIAL`: falla un solo destino. No equivale a caída general.
- `FALLO_LOCAL_O_SALIDA` o `PING_ROUTER_ANOMALO`: revisa LAN/router y compara con la referencia en un día normal.
- `RESOLUCION_FALLA`: ambas IP responden, pero el contenedor no logra resolver el nombre de control. Puede haber caché y el resolver puede diferir del de otros dispositivos.

Para entrar desde Windows sin cambiar el router ni abrir un puerto LAN, abre un túnel desde PowerShell y conserva esa ventana abierta:

```powershell
ssh -N -L 8788:127.0.0.1:8788 USUARIO@HOST_DE_LA_PI
```

Luego abre `http://127.0.0.1:8788/status` en el navegador (o cambia el nombre de host por el que ya usas para SSH).

## Datos y próximas fases

El volumen `netwatch_data` conserva SQLite; la retención por defecto es de 30 días. Cambia las variables mediante el ejemplo de `.env`. No subas el fichero real de entorno, los datos SQLite, los CSV ni los logs a GitHub.

Siguiente: alertas con SMTP o Resend, credenciales en variables de entorno y cola persistente para poder enviar al volver Internet. Después: panel y Nginx, con control de acceso antes de publicar. V1 no incluye esas funciones.

## Pruebas

```bash
python3 -m unittest discover -s tests -v
```
