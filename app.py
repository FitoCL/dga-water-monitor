"""
DGA Water Monitor - servidor web ASGI (FastAPI + Uvicorn).

Seguridad:
  * Por defecto escucha sólo en 127.0.0.1 (variable DGA_HOST para exponerlo en red).
  * Endpoints de escritura protegidos con token CSRF + verificación de Origin.
  * Token de administrador opcional (DGA_ADMIN_TOKEN) para modificar umbrales / sincronizar.
  * Validación estricta con Pydantic, límite de tamaño de petición (8 KB) y enfriamiento en /api/sync.
  * Cabeceras de seguridad (CSP sin scripts inline, anti-clickjacking, nosniff, etc.).
  * Servidor ASGI de producción (Uvicorn, escalable en Linux con Gunicorn + UvicornWorker).
"""

import hmac
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, List, Optional
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from dga_service import CODE_RE, DATA_DIR, REGIONES, finite_number, service
from email_alerts import EmailAlertManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_CONTENT_LENGTH = 8 * 1024  # 8 KB: suficiente para cualquier petición legítima

email_manager = EmailAlertManager(os.path.join(DATA_DIR, "email_subscriptions.db"))
service.on_alerts_callback = email_manager.process_alerts


def _load_or_create_csrf() -> str:
    path = os.path.join(DATA_DIR, ".csrf_token")
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            if len(tok) >= 32:
                return tok
        except OSError:
            pass
    tok = secrets.token_urlsafe(32)
    with open(path, "w", encoding="utf-8") as f:
        f.write(tok)
    return tok


CSRF_TOKEN = _load_or_create_csrf()              # persiste entre reinicios del servidor
ADMIN_TOKEN = os.environ.get("DGA_ADMIN_TOKEN", "").strip() or None
SYNC_INTERVAL = max(30, int(os.environ.get("DGA_SYNC_INTERVAL", "60")))
REGION_PARAM = set(REGIONES) | {"all"}
VALID_HISTORY_PERIODS = ("24h", "7d", "30d", "60d", "90d", "365d")

CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",       # Leaflet aplica estilos inline a los marcadores
    "img-src 'self' data: blob: https: http:",
    "font-src 'self'",
    "connect-src 'self' https: http:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    service.start_scheduler(SYNC_INTERVAL)
    log.info("Scheduler DGA iniciado (sincronización cada %d s)", SYNC_INTERVAL)
    yield
    log.info("Cerrando DGA Water Monitor (ASGI)...")


app = FastAPI(
    title="DGA Water Monitor API",
    version="3.2.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None,
)

app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


# ----------------------------------------------------------------------------- middlewares de seguridad
@app.middleware("http")
async def limit_body_size_and_security_headers(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH"):
        cl = request.headers.get("content-length")
        if cl:
            try:
                if int(cl) > MAX_CONTENT_LENGTH:
                    return JSONResponse(
                        status_code=413,
                        content={"error": "Payload Too Large", "mensaje": "La petición excede el tamaño máximo permitido (8 KB)."},
                    )
            except ValueError:
                return JSONResponse(status_code=400, content={"error": "Bad Request", "mensaje": "Content-Length inválido."})
        body = await request.body()
        if len(body) > MAX_CONTENT_LENGTH:
            return JSONResponse(
                status_code=413,
                content={"error": "Payload Too Large", "mensaje": "La petición excede el tamaño máximo permitido (8 KB)."},
            )

    resp = await call_next(request)

    if not request.url.path.startswith(("/docs", "/openapi.json")):
        resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
    if not request.url.path.startswith("/static"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    if "server" in resp.headers:
        del resp.headers["server"]
    return resp


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return False
    o = urlparse(origin)
    req_host = request.headers.get("host", "")
    return o.scheme in ("http", "https") and o.netloc == req_host


def require_write_access(request: Request) -> None:
    """Dependencia FastAPI de protección para endpoints que modifican estado."""
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="Origen no permitido.")
    sent = request.headers.get("x-csrf-token", "")
    if not hmac.compare_digest(sent, CSRF_TOKEN):
        raise HTTPException(status_code=403, detail="Token CSRF inválido. Recarga la página.")
    if ADMIN_TOKEN:
        admin = request.headers.get("x-admin-token", "")
        if not hmac.compare_digest(admin, ADMIN_TOKEN):
            raise HTTPException(status_code=401, detail="Se requiere token de administrador.")


# ----------------------------------------------------------------------------- manejadores de error
@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": f"HTTP {exc.status_code}", "mensaje": str(exc.detail)},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=400,
        content={"error": "Validación", "mensaje": "Parámetros o cuerpo JSON inválidos.", "detalle": exc.errors()},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, _exc: Exception):
    log.exception("Error no controlado")
    return JSONResponse(
        status_code=500,
        content={"error": "Error interno", "mensaje": "Ocurrió un error inesperado."},
    )


# ----------------------------------------------------------------------------- esquemas Pydantic
class UmbralPayload(BaseModel):
    tipo: str
    codigo: str
    nombre: Optional[str] = None
    volumen_min: Optional[Any] = None
    volumen_max: Optional[Any] = None
    caudal_min: Optional[Any] = None
    caudal_max: Optional[Any] = None


class SyncPayload(BaseModel):
    region: Optional[str] = None


class SuscripcionPayload(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    stations: List[str] = Field(default_factory=list)
    levels: List[str] = Field(default_factory=lambda: ["CRITICO", "ADVERTENCIA"])


class PausarPayload(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    paused: bool = True


class DesactivarPayload(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)


# ----------------------------------------------------------------------------- vistas y API
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "csrf_token": CSRF_TOKEN,
            "admin_required": bool(ADMIN_TOKEN),
            "regiones": sorted(REGIONES.items(), key=lambda kv: int(kv[0])),
        },
    )


@app.get("/api/health")
def health():
    c = service.cache or {}
    rc = getattr(service, "rivers_cache", {}) or {}
    sources = [
        {
            "name": "Alertas Oficiales DGA (ArcGIS)",
            "host": "rest-sit.mop.gob.cl",
            "ok": bool(c.get("alertas_oficiales_updated")),
            "updated": c.get("alertas_oficiales_updated") or "",
            "detail": f"{len(c.get('alertas_oficiales') or [])} alertas activas",
        },
        {
            "name": "Embalses DGA (ArcGIS)",
            "host": "rest-sit.mop.gob.cl",
            "ok": bool(c.get("embalses_updated")),
            "updated": c.get("embalses_updated") or "",
            "detail": f"{len(c.get('embalses') or [])} embalses",
        },
        {
            "name": "Catálogo y Caudales DGA",
            "host": "mapas2.mop.gob.cl",
            "ok": len(c.get("estaciones_by_region") or {}) > 0,
            "updated": c.get("last_sync") or "",
            "detail": f"{len(c.get('estaciones_by_region') or {})} regiones cargadas",
        },
        {
            "name": "Red Hidrográfica MOP",
            "host": "rest-sit.mop.gob.cl",
            "ok": len(rc.get("rivers") or {}) > 0,
            "updated": rc.get("updated") or "",
            "detail": f"{len(rc.get('rivers') or {})} cauces en caché",
        },
        {
            "name": "Alertas por Correo (SMTP/Resend)",
            "host": "smtp.gmail.com / resend.com",
            "ok": email_manager.is_configured(),
            "updated": "",
            "detail": "Configurado y activo" if email_manager.is_configured() else "Sin credenciales",
        },
    ]
    return {
        "status": "ok",
        "backend": "FastAPI + Uvicorn (ASGI)",
        "last_error": getattr(service, "last_error", None),
        "sources": sources,
    }


@app.get("/api/summary")
def get_summary():
    return service.summary()


@app.get("/api/embalses")
def get_embalses():
    return service.get_embalses()


@app.get("/api/estaciones")
def get_estaciones(response: Response, region: str = Query(default="all")):
    if region not in REGION_PARAM:
        raise HTTPException(status_code=400, detail="Región inválida.")
    if region == "all":
        service.ensure_all_regions()
    else:
        service.ensure_region(region)
    response.headers["X-DGA-Loading"] = "true" if service.is_loading() else "false"
    return service.get_estaciones(region)


@app.get("/api/estaciones/{codigo}")
def get_estacion_detalle(codigo: str):
    if not CODE_RE.match(codigo):
        raise HTTPException(status_code=400, detail="Código de estación inválido.")
    return service.get_estacion_detalle(codigo)


@app.get("/api/alertas")
def get_alertas():
    return service.get_alertas()


@app.get("/api/alertas/cauces")
def get_alertas_cauces():
    return service.get_critical_river_geometries()


def _parse_history_params(periodo: str, codigo: Optional[str], nivel: str):
    p = (periodo or "30d").strip()
    if p not in VALID_HISTORY_PERIODS:
        raise HTTPException(status_code=400, detail="Periodo inválido. Usa 24h, 7d, 30d, 60d, 90d o 365d.")
    c = (codigo or "").strip() or None
    if c and not CODE_RE.match(c):
        raise HTTPException(status_code=400, detail="Código de estación inválido.")
    n = (nivel or "ALL").strip().upper()
    if n not in ("ALL", "CRITICO", "ADVERTENCIA", "PREVENTIVA"):
        raise HTTPException(status_code=400, detail="Nivel inválido.")
    return p, c, None if n == "ALL" else n


@app.get("/api/alertas/historial")
def get_alertas_historial(
    periodo: str = Query(default="30d"),
    codigo: Optional[str] = Query(default=None),
    nivel: str = Query(default="ALL"),
):
    p, c, n = _parse_history_params(periodo, codigo, nivel)
    return service.get_alerts_history(periodo=p, codigo=c, nivel=n)


@app.get("/api/alertas/historial/export")
def export_alertas_historial(
    periodo: str = Query(default="24h"),
    codigo: Optional[str] = Query(default=None),
    nivel: str = Query(default="ALL"),
):
    p, c, n = _parse_history_params(periodo, codigo, nivel)
    xlsx_bytes = service.build_alerts_history_xlsx(periodo=p, codigo=c, nivel=n)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    scope = c or "todas"
    filename = f"dga_historial_alertas_{scope}_{p}_{stamp}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/alertas/historial/archivo-zip")
def download_history_archive_zip(year: Optional[str] = Query(default=None)):
    yr = (year or "").strip() or None
    if yr and (not yr.isdigit() or len(yr) != 4):
        raise HTTPException(status_code=400, detail="Año inválido (debe ser formato YYYY).")
    filename, zip_bytes = service.get_history_archive_zip_bytes(year=yr)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/alertas/historial/archivos")
def list_history_archives():
    return service.list_history_archives()


@app.get("/api/umbrales")
def get_umbrales():
    return service.get_config()


@app.post("/api/umbrales", dependencies=[Depends(require_write_access)])
def post_umbrales(payload: UmbralPayload):
    tipo = payload.tipo
    codigo = payload.codigo.strip()
    if tipo not in ("embalse", "estacion"):
        raise HTTPException(status_code=400, detail="Tipo inválido.")
    if not CODE_RE.match(codigo):
        raise HTTPException(status_code=400, detail="Código inválido.")
    if not service.known_code(tipo, codigo):
        raise HTTPException(status_code=404, detail="La estación o embalse no existe en el catálogo cargado.")

    raw_min = payload.volumen_min if tipo == "embalse" else payload.caudal_min
    raw_max = payload.volumen_max if tipo == "embalse" else payload.caudal_max
    try:
        vmin = finite_number(raw_min)
        vmax = finite_number(raw_max)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Los umbrales deben ser números entre 0 y 1.000.000.")
    if vmin is not None and vmax is not None and vmin >= vmax:
        raise HTTPException(status_code=400, detail="El umbral mínimo debe ser menor que el máximo.")

    nombre = re.sub(r"[<>\"'`]", "", str(payload.nombre or codigo))[:120]
    regla = service.update_threshold(tipo, codigo, vmin, vmax, nombre)
    return {"status": "ok", "regla": regla}


@app.post("/api/sync", dependencies=[Depends(require_write_access)])
def force_sync(payload: Optional[SyncPayload] = None):
    region = payload.region if payload else None
    if region not in REGION_PARAM:
        region = None
    ok, msg = service.request_sync(region=region)
    return JSONResponse(
        status_code=202 if ok else 429,
        content={"status": "ok" if ok else "rechazado", "mensaje": msg},
    )


@app.post("/api/suscripciones", dependencies=[Depends(require_write_access)])
def create_email_subscription(request: Request, payload: SuscripcionPayload):
    email = payload.email.strip()
    stations = [str(c).strip() for c in payload.stations if CODE_RE.match(str(c).strip())]
    stations = list(dict.fromkeys(stations))[:50]
    ok, msg, pending = email_manager.subscribe(email, stations, payload.levels, base_url=str(request.base_url))
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "mensaje": msg, "pendiente_confirmacion": pending}


@app.get("/api/suscripciones/estado")
def get_email_subscription_status(email: str = Query(default="")):
    res = email_manager.get_subscription(email.strip())
    if res.get("exists"):
        info = []
        for cod in res.get("stations", []):
            nombre, meta = service._station_name(cod)
            info.append({
                "codigo": cod,
                "nombre": nombre or cod,
                "comuna": (meta or {}).get("comuna") or "",
            })
        res["stations_info"] = info
    return res


@app.post("/api/suscripciones/pausar", dependencies=[Depends(require_write_access)])
def pause_email_subscription(payload: PausarPayload):
    ok, msg = email_manager.set_paused(payload.email.strip(), payload.paused)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "mensaje": msg, "paused": payload.paused}


@app.post("/api/suscripciones/desactivar", dependencies=[Depends(require_write_access)])
def deactivate_email_subscription(payload: DesactivarPayload):
    ok, msg = email_manager.deactivate(payload.email.strip())
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "mensaje": msg}


@app.get("/api/suscripciones/confirmar", response_class=HTMLResponse)
def confirm_email_subscription(token: str = Query(default="")):
    ok, msg = email_manager.confirm_token(token.strip())
    return HTMLResponse(
        content=(
            "<!doctype html><html lang='es'><body style='font-family:sans-serif;background:#070b12;color:#e2e8f0;padding:40px;text-align:center'>"
            f"<h2>{'✓ Suscripción confirmada' if ok else 'Aviso'}</h2><p>{msg}</p>"
            "<p><a href='/' style='color:#38bdf8'>Volver a DGA Water Monitor</a></p></body></html>"
        ),
        status_code=200 if ok else 400,
    )


@app.get("/api/suscripciones/baja", response_class=HTMLResponse)
def unsubscribe_email_subscription(token: str = Query(default="")):
    ok, msg = email_manager.unsubscribe_token(token.strip())
    return HTMLResponse(
        content=(
            "<!doctype html><html lang='es'><body style='font-family:sans-serif;background:#070b12;color:#e2e8f0;padding:40px;text-align:center'>"
            f"<h2>{'Suscripción cancelada' if ok else 'Aviso'}</h2><p>{msg}</p>"
            "<p><a href='/' style='color:#38bdf8'>Volver a DGA Water Monitor</a></p></body></html>"
        ),
        status_code=200 if ok else 400,
    )


# ----------------------------------------------------------------------------- arranque
def main():
    import uvicorn

    host = os.environ.get("DGA_HOST", "127.0.0.1")
    port = int(os.environ.get("DGA_PORT", "5000"))
    if host not in ("127.0.0.1", "localhost") and not ADMIN_TOKEN:
        log.warning("El servidor se expone en %s SIN DGA_ADMIN_TOKEN: cualquiera en la red podrá "
                    "modificar umbrales. Define DGA_ADMIN_TOKEN para protegerlo.", host)
    log.info("DGA Water Monitor (FastAPI + Uvicorn) en http://%s:%d (sincronización cada %d s)", host, port, SYNC_INTERVAL)
    uvicorn.run(app, host=host, port=port, server_header=False, log_level="info")


if __name__ == "__main__":
    main()
