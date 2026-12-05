from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse, FileResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from datetime import date, datetime, timedelta, timezone
from passlib.context import CryptContext
from jose import JWTError, jwt
from typing import List

import os
import io
import csv
import re
import json
import calendar
import secrets
import math

from pydantic import BaseModel
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
from reportlab.lib.styles import getSampleStyleSheet

import models
import schemas
from database import engine, get_db

models.Base.metadata.create_all(bind=engine)

# Migración automática segura en Neon PostgreSQL
with engine.connect() as conn:
    try:
        conn.execute(text("ALTER TABLE asistencias ADD COLUMN IF NOT EXISTS foto_llegada TEXT"))
        conn.execute(text("ALTER TABLE asistencias ADD COLUMN IF NOT EXISTS foto_salida TEXT"))
        conn.execute(text("ALTER TABLE asistencias ADD COLUMN IF NOT EXISTS terminal_entrada TEXT"))
        conn.execute(text("ALTER TABLE asistencias ADD COLUMN IF NOT EXISTS terminal_salida TEXT"))
        conn.execute(text("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS secretaria TEXT DEFAULT 'GOBIERNO'"))
        conn.execute(text("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS funcion TEXT DEFAULT 'ADMINISTRATIVA'"))
        conn.execute(text("ALTER TABLE encargados ADD COLUMN IF NOT EXISTS nombre_completo TEXT"))
        conn.execute(text("ALTER TABLE encargados ADD COLUMN IF NOT EXISTS activo BOOLEAN DEFAULT TRUE"))
        conn.execute(text("ALTER TABLE terminales_autorizadas ADD COLUMN IF NOT EXISTS tipo TEXT DEFAULT 'PC'"))
        conn.execute(text("ALTER TABLE terminales_autorizadas ADD COLUMN IF NOT EXISTS sector_nombre TEXT DEFAULT 'General'"))
        conn.execute(text("ALTER TABLE terminales_autorizadas ADD COLUMN IF NOT EXISTS codigo_activacion TEXT"))
        conn.execute(text("ALTER TABLE terminales_autorizadas ADD COLUMN IF NOT EXISTS activada BOOLEAN DEFAULT TRUE"))
        conn.execute(text("ALTER TABLE terminales_autorizadas ADD COLUMN IF NOT EXISTS ip_registro TEXT"))
        conn.execute(text("ALTER TABLE terminales_autorizadas ADD COLUMN IF NOT EXISTS ultima_ip TEXT"))
        conn.execute(text("ALTER TABLE zonas_gps ADD COLUMN IF NOT EXISTS sectores_habilitados TEXT DEFAULT '[]'"))
        conn.commit()
    except Exception as e:
        print("Aviso migración:", e)

app = FastAPI(title="Tarja Backend API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- CONFIGURACIÓN DE SEGURIDAD (JWT) ---
SECRET_KEY = "tu_super_clave_secreta_aqui"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

ZONA_ARG = timezone(timedelta(hours=-3))

def obtener_ahora_arg() -> datetime:
    return datetime.now(ZONA_ARG)

def limpiar_solo_numeros(valor: str | None) -> str:
    if not valor:
        return ""
    return re.sub(r'[^0-9]', '', str(valor))

def obtener_ip_cliente(request: Request) -> str:
    x_forwarded = request.headers.get("x-forwarded-for")
    if x_forwarded:
        return x_forwarded.split(",")[0].strip()
    x_real = request.headers.get("x-real-ip")
    if x_real:
        return x_real.strip()
    return request.client.host if request.client else "desconocida"

def calcular_distancia_metros(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radio_tierra = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lambda / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return radio_tierra * c

def generar_codigo_unico(db: Session) -> str:
    for _ in range(30):
        cod = str(secrets.randbelow(900000) + 100000)
        existe = db.query(models.TerminalAutorizada).filter(
            models.TerminalAutorizada.codigo_activacion == cod
        ).first()
        if not existe:
            return cod
    return str(secrets.randbelow(900000) + 100000)

def parsear_sectores_zona(valor: str | None) -> List[str]:
    if not valor or valor.strip() in ["", "[]", "TODOS"]:
        return []
    try:
        lista = json.loads(valor)
        if isinstance(lista, list):
            return [str(x).strip() for x in lista if str(x).strip()]
    except Exception:
        return [x.strip() for x in valor.split(",") if x.strip()]
    return []

def limpiar_lista_sectores_gps(sectores: List[str] | None) -> List[str]:
    if not sectores:
        return []
    limpios, vistos = [], set()
    for s in sectores:
        nom = str(s).strip()
        if nom and nom.upper() not in ["TODOS", "GENERAL"] and nom.lower() not in vistos:
            vistos.add(nom.lower())
            limpios.append(nom)
    return limpios

def registrar_auditoria(db: Session, usuario_obj: models.Encargado, accion: str, detalle: str):
    ahora_str = obtener_ahora_arg().strftime("%d/%m/%Y %H:%M:%S")
    nombre_op = getattr(usuario_obj, "nombre_completo", None) or usuario_obj.usuario
    nuevo_log = models.AuditoriaLog(
        fecha_hora=ahora_str,
        usuario=usuario_obj.usuario,
        nombre_operador=nombre_op,
        accion=accion,
        detalle=detalle
    )
    db.add(nuevo_log)
    db.commit()

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta if expires_delta else timedelta(minutes=15))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def obtener_usuario_actual(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="No se pudieron validar las credenciales",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    usuario = db.query(models.Encargado).filter(models.Encargado.usuario == username).first()
    if usuario is None:
        raise credentials_exception
    if getattr(usuario, "activo", True) is False:
        raise HTTPException(status_code=403, detail="Su cuenta de usuario ha sido desactivada por el Administrador.")
    return usuario

def obtener_permiso_reportes(usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    if usuario_actual.rol not in ["admin", "carga", "reportes", "rrhh"]:
        raise HTTPException(status_code=403, detail="Acceso denegado: No tiene permisos para visualizar reportes.")
    return usuario_actual

def obtener_permiso_carga(usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    if usuario_actual.rol not in ["admin", "carga", "rrhh"]:
        raise HTTPException(status_code=403, detail="Acceso denegado: Su cuenta es solo de visualización de reportes.")
    return usuario_actual

def obtener_admin_total(usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    if usuario_actual.rol not in ["admin"]:
        raise HTTPException(status_code=403, detail="Acceso denegado: Función exclusiva del Administrador Total.")
    return usuario_actual

def calcular_tiempos_jornada(hora_llegada_str: str | None, hora_salida_str: str | None = None, fecha_registro: date | None = None, horas_exigidas: int = 6):
    if not hora_llegada_str:
        return {"trabajado_str": "00h 00m", "salida_estimada": "--:--", "minutos_totales": 0, "en_curso": False, "cumplio_jornada": False}
    try:
        ahora = obtener_ahora_arg()
        h_in, m_in = map(int, hora_llegada_str.split(":"))
        dt_ingreso = ahora.replace(hour=h_in, minute=m_in, second=0, microsecond=0)
        dt_salida_estimada = dt_ingreso + timedelta(hours=horas_exigidas)
        salida_estimada_str = dt_salida_estimada.strftime("%H:%M")

        en_curso = False
        if hora_salida_str:
            h_out, m_out = map(int, hora_salida_str.split(":"))
            dt_fin = ahora.replace(hour=h_out, minute=m_out, second=0, microsecond=0)
        else:
            if fecha_registro is None or fecha_registro == ahora.date():
                dt_fin = ahora
                en_curso = True
            else:
                return {"trabajado_str": "Sin salida", "salida_estimada": salida_estimada_str, "minutos_totales": 0, "en_curso": False, "cumplio_jornada": False}

        diferencia = dt_fin - dt_ingreso
        segundos = max(0, int(diferencia.total_seconds()))
        minutos_totales = segundos // 60
        horas = minutos_totales // 60
        minutos = minutos_totales % 60
        return {
            "trabajado_str": f"{horas:02d}h {minutos:02d}m",
            "salida_estimada": salida_estimada_str,
            "minutos_totales": minutos_totales,
            "en_curso": en_curso,
            "cumplio_jornada": minutos_totales >= (horas_exigidas * 60)
        }
    except Exception:
        return {"trabajado_str": "00h 00m", "salida_estimada": "--:--", "minutos_totales": 0, "en_curso": False, "cumplio_jornada": False}

# ==========================================
# ESQUEMAS
# ==========================================
class ItemCatalogoNuevo(BaseModel):
    nombre: str

class FeriadoNuevo(BaseModel):
    fecha: date
    descripcion: str

class TerminalNueva(BaseModel):
    nombre: str
    tipo: str = "PC"  # "PC" o "CELULAR"
    sector_nombre: str = "General"

class ActivarEquipoRequest(BaseModel):
    codigo: str

class ZonaGPSNueva(BaseModel):
    nombre: str
    latitud: float
    longitud: float
    radio_metros: int = 70
    sectores_habilitados: List[str] = []

class AsistenciaManualAdmin(BaseModel):
    dni: str
    fecha: date
    estado: str = "Presente"
    hora_llegada: str | None = None
    hora_salida: str | None = None
    comentario: str | None = None

class CambioPasswordAdmin(BaseModel):
    nueva_password: str

class EmpleadoNuevo(BaseModel):
    dni: str
    nombre_completo: str
    legajo: str
    sector_id: int
    secretaria: str = "GOBIERNO"
    funcion: str = "ADMINISTRATIVA"
    comentario: str | None = None

class EncargadoNuevoAdmin(BaseModel):
    usuario: str
    nombre_completo: str | None = None
    password: str
    sector_id: int | None = None
    rol: str = "encargado"

class FichajeKioscoRequest(BaseModel):
    dni: str
    tipo: str
    foto_base64: str | None = None
    terminal_token: str | None = None
    latitud: float | None = None
    longitud: float | None = None

class ImportacionMasivaTexto(BaseModel):
    csv_texto: str

# ==========================================
# PING ANTI-SUSPENSIÓN (RENDER + NEON)
# ==========================================
@app.get("/ping")
@app.head("/ping")
def mantener_despierto(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"ok": True}

# ==========================================
# LOGIN E INICIO DE SESIÓN
# ==========================================
@app.post("/login")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    usuario = db.query(models.Encargado).filter(models.Encargado.usuario == form_data.username).first()
    if not usuario or not verify_password(form_data.password, usuario.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario o contraseña incorrectos",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if getattr(usuario, "activo", True) is False:
        raise HTTPException(status_code=403, detail="Esta cuenta de usuario se encuentra bloqueada por el Administrador.")

    access_token = create_access_token(
        data={"sub": usuario.usuario},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "sector_id": usuario.sector_id,
        "rol": usuario.rol,
        "usuario": usuario.usuario,
        "nombre_completo": getattr(usuario, "nombre_completo", None) or usuario.usuario
    }

# ==========================================
# EQUIPOS HABILITADOS POR CÓDIGO DE 1 SOLO USO + ZONAS GPS POR SECTOR
# ==========================================
@app.get("/kiosco/verificar-terminal")
def verificar_terminal_publica(token: str | None = None, db: Session = Depends(get_db)):
    if not token or not token.strip():
        return {"autorizada": False}
    terminal = db.query(models.TerminalAutorizada).filter(
        models.TerminalAutorizada.llave_token == token.strip(),
        models.TerminalAutorizada.activa == True,
        models.TerminalAutorizada.activada == True
    ).first()
    if not terminal:
        return {"autorizada": False}
    tipo_eq = (getattr(terminal, "tipo", None) or "PC").upper()
    return {
        "autorizada": True,
        "nombre": terminal.nombre,
        "tipo": tipo_eq,
        "sector_nombre": getattr(terminal, "sector_nombre", None) or "General",
        "requiere_gps": (tipo_eq == "CELULAR")
    }

@app.post("/kiosco/activar-equipo")
def activar_equipo_con_codigo(datos: ActivarEquipoRequest, request: Request, db: Session = Depends(get_db)):
    cod = limpiar_solo_numeros(datos.codigo)
    if not cod:
        raise HTTPException(status_code=400, detail="Ingrese el código de activación.")

    terminal = db.query(models.TerminalAutorizada).filter(
        models.TerminalAutorizada.codigo_activacion == cod,
        models.TerminalAutorizada.activa == True,
        models.TerminalAutorizada.activada == False
    ).first()

    if not terminal:
        raise HTTPException(status_code=400, detail="Código inválido, revocado o ya utilizado.")

    ip_actual = obtener_ip_cliente(request)
    llave = secrets.token_urlsafe(32)
    terminal.llave_token = llave
    terminal.codigo_activacion = None
    terminal.activada = True
    terminal.ip_registro = ip_actual
    terminal.ultima_ip = ip_actual
    db.commit()

    tipo_eq = (terminal.tipo or "PC").upper()
    return {
        "mensaje": f"Equipo habilitado como {tipo_eq}: {terminal.nombre}",
        "llave_token": llave,
        "nombre": terminal.nombre,
        "tipo": tipo_eq,
        "sector_nombre": terminal.sector_nombre or "General",
        "requiere_gps": (tipo_eq == "CELULAR")
    }

@app.get("/admin/mi-ip")
def ver_mi_ip_admin(request: Request, admin: models.Encargado = Depends(obtener_admin_total)):
    return {"ip": obtener_ip_cliente(request)}

@app.get("/admin/terminales")
def ver_terminales_admin(db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    terminales = db.query(models.TerminalAutorizada).order_by(models.TerminalAutorizada.id.desc()).all()
    return [{
        "id": t.id,
        "nombre": t.nombre,
        "tipo": (getattr(t, "tipo", None) or "PC").upper(),
        "sector_nombre": getattr(t, "sector_nombre", None) or "General",
        "codigo_activacion": getattr(t, "codigo_activacion", None),
        "activada": getattr(t, "activada", True),
        "activa": t.activa,
        "ip_registro": getattr(t, "ip_registro", None) or "-",
        "ultima_ip": getattr(t, "ultima_ip", None) or "-",
        "creada_el": t.creada_el,
        "ultimo_uso": t.ultimo_uso or "Sin usos aún"
    } for t in terminales]

@app.post("/admin/terminales")
def crear_terminal_con_codigo(datos: TerminalNueva, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    nom = datos.nombre.strip().upper()
    tipo_eq = "CELULAR" if datos.tipo.strip().upper() == "CELULAR" else "PC"
    sector_nom = (datos.sector_nombre or "General").strip()

    if not nom:
        raise HTTPException(status_code=400, detail="Ingrese un nombre para identificar este equipo.")

    if tipo_eq == "CELULAR":
        if not sector_nom or sector_nom.lower() == "general":
            raise HTTPException(status_code=400, detail="Para habilitar un CELULAR debe seleccionar un sector específico (máximo 1 celular por sector).")
        cel_existente = db.query(models.TerminalAutorizada).filter(
            models.TerminalAutorizada.tipo == "CELULAR",
            func.lower(models.TerminalAutorizada.sector_nombre) == sector_nom.lower(),
            models.TerminalAutorizada.activa == True
        ).first()
        if cel_existente:
            raise HTTPException(
                status_code=400,
                detail=f"El sector '{sector_nom}' ya tiene un celular habilitado ('{cel_existente.nombre}'). Revóquelo o elimínelo antes de cargar otro."
            )

    existe = db.query(models.TerminalAutorizada).filter(func.upper(models.TerminalAutorizada.nombre) == nom).first()
    if existe:
        raise HTTPException(status_code=400, detail="Ya existe un equipo registrado con ese nombre.")

    codigo = generar_codigo_unico(db)
    ahora_str = obtener_ahora_arg().strftime("%d/%m/%Y %H:%M:%S")

    nueva = models.TerminalAutorizada(
        nombre=nom,
        tipo=tipo_eq,
        sector_nombre=sector_nom,
        codigo_activacion=codigo,
        llave_token=None,
        activada=False,
        activa=True,
        creada_el=ahora_str,
        ultimo_uso=None
    )
    db.add(nueva)
    db.commit()
    db.refresh(nueva)

    registrar_auditoria(db, admin, f"ALTA {tipo_eq}", f"Generó código de activación para {tipo_eq} '{nom}' (Sector: {sector_nom})")
    return {
        "mensaje": f"{tipo_eq} '{nom}' creado. Código de activación (1 solo uso): {codigo}",
        "id": nueva.id,
        "nombre": nueva.nombre,
        "tipo": tipo_eq,
        "sector_nombre": sector_nom,
        "codigo_activacion": codigo
    }

@app.post("/admin/terminales/{terminal_id}/regenerar-codigo")
def regenerar_codigo_terminal(terminal_id: int, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    term = db.query(models.TerminalAutorizada).filter(models.TerminalAutorizada.id == terminal_id).first()
    if not term:
        raise HTTPException(status_code=404, detail="Equipo no encontrado.")

    nuevo_cod = generar_codigo_unico(db)
    term.codigo_activacion = nuevo_cod
    term.llave_token = None
    term.activada = False
    term.activa = True
    db.commit()

    registrar_auditoria(db, admin, "REGENERÓ CÓDIGO EQUIPO", f"Generó nuevo código de 1 uso para '{term.nombre}' (desvinculó sesión anterior)")
    return {"mensaje": f"Nuevo código para '{term.nombre}': {nuevo_cod}", "codigo_activacion": nuevo_cod}

@app.put("/admin/terminales/{terminal_id}/estado")
def cambiar_estado_terminal(terminal_id: int, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    term = db.query(models.TerminalAutorizada).filter(models.TerminalAutorizada.id == terminal_id).first()
    if not term:
        raise HTTPException(status_code=404, detail="Equipo no encontrado.")

    if not term.activa and (term.tipo or "").upper() == "CELULAR":
        otro_cel = db.query(models.TerminalAutorizada).filter(
            models.TerminalAutorizada.id != terminal_id,
            models.TerminalAutorizada.tipo == "CELULAR",
            func.lower(models.TerminalAutorizada.sector_nombre) == (term.sector_nombre or "").lower(),
            models.TerminalAutorizada.activa == True
        ).first()
        if otro_cel:
            raise HTTPException(status_code=400, detail=f"No se puede reactivar: el sector ya tiene activo el celular '{otro_cel.nombre}'.")

    term.activa = not term.activa
    db.commit()
    accion = "REACTIVÓ EQUIPO" if term.activa else "REVOCÓ EQUIPO"
    registrar_auditoria(db, admin, accion, f"Cambió el estado de '{term.nombre}' a {'HABILITADO' if term.activa else 'REVOCADO'}")
    return {"mensaje": f"Equipo '{term.nombre}' {'reactivado' if term.activa else 'revocado'} correctamente."}

@app.delete("/admin/terminales/{terminal_id}")
def eliminar_terminal(terminal_id: int, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    term = db.query(models.TerminalAutorizada).filter(models.TerminalAutorizada.id == terminal_id).first()
    if not term:
        raise HTTPException(status_code=404, detail="Equipo no encontrado.")
    nom = term.nombre
    db.delete(term)
    db.commit()
    registrar_auditoria(db, admin, "ELIMINÓ EQUIPO", f"Eliminó definitivamente el equipo '{nom}'")
    return {"mensaje": f"Equipo '{nom}' eliminado definitivamente."}

# --- ZONAS GPS (APLICAN ÚNICAMENTE A CELULARES HABILITADOS, ENLAZABLES POR SECTOR) ---
@app.get("/admin/zonas-gps")
def ver_zonas_gps_admin(db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    zonas = db.query(models.ZonaGPS).order_by(models.ZonaGPS.id.desc()).all()
    return [{
        "id": z.id,
        "nombre": z.nombre,
        "latitud": z.latitud,
        "longitud": z.longitud,
        "radio_metros": z.radio_metros,
        "sectores_habilitados": parsear_sectores_zona(getattr(z, "sectores_habilitados", None)),
        "activa": z.activa,
        "creada_el": z.creada_el
    } for z in zonas]

@app.post("/admin/zonas-gps")
def crear_zona_gps_admin(datos: ZonaGPSNueva, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    nom = datos.nombre.strip().upper()
    if not nom:
        raise HTTPException(status_code=400, detail="Ingrese un nombre para la ubicación GPS.")
    if datos.radio_metros < 15 or datos.radio_metros > 2000:
        raise HTTPException(status_code=400, detail="El radio debe estar entre 15 y 2000 metros.")
    existe = db.query(models.ZonaGPS).filter(func.upper(models.ZonaGPS.nombre) == nom).first()
    if existe:
        raise HTTPException(status_code=400, detail="Ya existe una zona GPS con ese nombre.")

    sectores_limpios = limpiar_lista_sectores_gps(datos.sectores_habilitados)
    ahora_str = obtener_ahora_arg().strftime("%d/%m/%Y %H:%M:%S")
    nueva = models.ZonaGPS(
        nombre=nom,
        latitud=datos.latitud,
        longitud=datos.longitud,
        radio_metros=datos.radio_metros,
        sectores_habilitados=json.dumps(sectores_limpios, ensure_ascii=False),
        activa=True,
        creada_el=ahora_str
    )
    db.add(nueva)
    db.commit()
    etq_sec = ", ".join(sectores_limpios) if sectores_limpios else "TODOS LOS SECTORES"
    registrar_auditoria(db, admin, "ALTA ZONA GPS", f"Creó zona GPS '{nom}' ({datos.latitud}, {datos.longitud}) radio {datos.radio_metros}m | Sectores: {etq_sec}")
    return {"mensaje": f"Zona GPS '{nom}' guardada con éxito ({etq_sec})."}

@app.put("/admin/zonas-gps/{zona_id}")
def editar_zona_gps_admin(zona_id: int, datos: ZonaGPSNueva, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    z = db.query(models.ZonaGPS).filter(models.ZonaGPS.id == zona_id).first()
    if not z:
        raise HTTPException(status_code=404, detail="Zona GPS no encontrada.")
    nom = datos.nombre.strip().upper()
    if not nom:
        raise HTTPException(status_code=400, detail="Ingrese un nombre para la ubicación GPS.")
    if datos.radio_metros < 15 or datos.radio_metros > 2000:
        raise HTTPException(status_code=400, detail="El radio debe estar entre 15 y 2000 metros.")
    duplicada = db.query(models.ZonaGPS).filter(
        func.upper(models.ZonaGPS.nombre) == nom,
        models.ZonaGPS.id != zona_id
    ).first()
    if duplicada:
        raise HTTPException(status_code=400, detail="Ya existe otra zona GPS con ese nombre.")

    sectores_limpios = limpiar_lista_sectores_gps(datos.sectores_habilitados)
    nom_anterior = z.nombre
    z.nombre = nom
    z.latitud = datos.latitud
    z.longitud = datos.longitud
    z.radio_metros = datos.radio_metros
    z.sectores_habilitados = json.dumps(sectores_limpios, ensure_ascii=False)
    db.commit()

    etq_sec = ", ".join(sectores_limpios) if sectores_limpios else "TODOS LOS SECTORES"
    registrar_auditoria(db, admin, "EDICIÓN ZONA GPS", f"Actualizó zona GPS '{nom_anterior}' -> '{nom}' ({datos.latitud}, {datos.longitud}) radio {datos.radio_metros}m | Sectores: {etq_sec}")
    return {"mensaje": f"Zona GPS '{nom}' actualizada correctamente."}

@app.put("/admin/zonas-gps/{zona_id}/estado")
def cambiar_estado_zona_gps(zona_id: int, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    z = db.query(models.ZonaGPS).filter(models.ZonaGPS.id == zona_id).first()
    if not z:
        raise HTTPException(status_code=404, detail="Zona GPS no encontrada.")
    z.activa = not z.activa
    db.commit()
    registrar_auditoria(db, admin, "ESTADO ZONA GPS", f"Cambió zona GPS '{z.nombre}' a {'ACTIVA' if z.activa else 'INACTIVA'}")
    return {"mensaje": f"Zona GPS '{z.nombre}' {'activada' if z.activa else 'desactivada'} correctamente."}

@app.delete("/admin/zonas-gps/{zona_id}")
def eliminar_zona_gps(zona_id: int, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    z = db.query(models.ZonaGPS).filter(models.ZonaGPS.id == zona_id).first()
    if not z:
        raise HTTPException(status_code=404, detail="Zona GPS no encontrada.")
    nom = z.nombre
    db.delete(z)
    db.commit()
    registrar_auditoria(db, admin, "BAJA ZONA GPS", f"Eliminó la zona GPS '{nom}'")
    return {"mensaje": f"Zona GPS '{nom}' eliminada."}

# ==========================================
# CATÁLOGOS: SECTORES, SECRETARÍAS, FUNCIONES Y FERIADOS
# ==========================================
@app.get("/admin/sectores")
def ver_sectores_admin(db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)):
    return db.query(models.Sector).order_by(models.Sector.nombre).all()

@app.post("/admin/sectores")
def crear_sector_admin(sector: ItemCatalogoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    nom = sector.nombre.strip()
    existe = db.query(models.Sector).filter(func.lower(models.Sector.nombre) == nom.lower()).first()
    if existe:
        raise HTTPException(status_code=400, detail="Ese sector ya existe.")
    nuevo_sector = models.Sector(nombre=nom)
    db.add(nuevo_sector)
    db.commit()
    db.refresh(nuevo_sector)
    registrar_auditoria(db, user, "ALTA SECTOR", f"Creó el sector '{nom}'")
    return {"mensaje": f"Sector '{nom}' creado con éxito", "sector": nuevo_sector}

@app.put("/admin/sectores/{sector_id}")
def editar_sector_admin(sector_id: int, datos: ItemCatalogoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    sector = db.query(models.Sector).filter(models.Sector.id == sector_id).first()
    if not sector:
        raise HTTPException(status_code=404, detail="Sector no encontrado.")
    nuevo_nom = datos.nombre.strip()
    if not nuevo_nom:
        raise HTTPException(status_code=400, detail="El nombre no puede estar vacío.")
    existe = db.query(models.Sector).filter(func.lower(models.Sector.nombre) == nuevo_nom.lower(), models.Sector.id != sector_id).first()
    if existe:
        raise HTTPException(status_code=400, detail="Ya existe otro sector con ese nombre.")
    nom_anterior = sector.nombre
    sector.nombre = nuevo_nom

    # Actualizar en cascada el nombre del sector en equipos y zonas GPS
    db.query(models.TerminalAutorizada).filter(
        func.lower(models.TerminalAutorizada.sector_nombre) == nom_anterior.lower()
    ).update({"sector_nombre": nuevo_nom}, synchronize_session=False)

    for z in db.query(models.ZonaGPS).all():
        sec_z = parsear_sectores_zona(getattr(z, "sectores_habilitados", None))
        if any(s.lower() == nom_anterior.lower() for s in sec_z):
            actualizados_z = [nuevo_nom if s.lower() == nom_anterior.lower() else s for s in sec_z]
            z.sectores_habilitados = json.dumps(actualizados_z, ensure_ascii=False)

    db.commit()
    registrar_auditoria(db, user, "EDICIÓN SECTOR", f"Renombró sector '{nom_anterior}' a '{nuevo_nom}'")
    return {"mensaje": f"Sector actualizado a '{nuevo_nom}'."}

@app.delete("/admin/sectores/{sector_id}")
def eliminar_sector_admin(sector_id: int, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    sector = db.query(models.Sector).filter(models.Sector.id == sector_id).first()
    if not sector:
        raise HTTPException(status_code=404, detail="Sector no encontrado.")
    emp_en_uso = db.query(models.Empleado).filter(models.Empleado.sector_id == sector_id, models.Empleado.activo == True).count()
    enc_en_uso = db.query(models.Encargado).filter(models.Encargado.sector_id == sector_id).count()
    if emp_en_uso > 0 or enc_en_uso > 0:
        raise HTTPException(status_code=400, detail=f"No se puede eliminar: tiene {emp_en_uso} agente(s) y {enc_en_uso} encargado(s) asignados.")
    nom = sector.nombre
    db.delete(sector)
    db.commit()
    registrar_auditoria(db, user, "BAJA SECTOR", f"Eliminó el sector '{nom}'")
    return {"mensaje": f"Sector '{nom}' eliminado correctamente."}

@app.get("/admin/secretarias")
def ver_secretarias_admin(db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)):
    lista = db.query(models.Secretaria).order_by(models.Secretaria.nombre).all()
    if not lista:
        por_defecto = models.Secretaria(nombre="GOBIERNO")
        db.add(por_defecto)
        db.commit()
        db.refresh(por_defecto)
        return [por_defecto]
    return lista

@app.post("/admin/secretarias")
def crear_secretaria_admin(sec: ItemCatalogoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    nom = sec.nombre.strip().upper()
    existe = db.query(models.Secretaria).filter(func.upper(models.Secretaria.nombre) == nom).first()
    if existe:
        raise HTTPException(status_code=400, detail="Esa Secretaría ya existe.")
    nueva = models.Secretaria(nombre=nom)
    db.add(nueva)
    db.commit()
    db.refresh(nueva)
    registrar_auditoria(db, user, "ALTA SECRETARÍA", f"Creó la Secretaría '{nom}'")
    return {"mensaje": f"Secretaría '{nom}' creada con éxito", "secretaria": nueva}

@app.put("/admin/secretarias/{sec_id}")
def editar_secretaria_admin(sec_id: int, datos: ItemCatalogoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    sec = db.query(models.Secretaria).filter(models.Secretaria.id == sec_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Secretaría no encontrada.")
    nuevo_nom = datos.nombre.strip().upper()
    if not nuevo_nom:
        raise HTTPException(status_code=400, detail="El nombre no puede estar vacío.")
    existe = db.query(models.Secretaria).filter(func.upper(models.Secretaria.nombre) == nuevo_nom, models.Secretaria.id != sec_id).first()
    if existe:
        raise HTTPException(status_code=400, detail="Ya existe otra Secretaría con ese nombre.")
    nom_anterior = sec.nombre
    sec.nombre = nuevo_nom
    db.query(models.Empleado).filter(func.upper(models.Empleado.secretaria) == nom_anterior.upper()).update({"secretaria": nuevo_nom}, synchronize_session=False)
    db.commit()
    registrar_auditoria(db, user, "EDICIÓN SECRETARÍA", f"Renombró Secretaría '{nom_anterior}' a '{nuevo_nom}'")
    return {"mensaje": f"Secretaría actualizada a '{nuevo_nom}'."}

@app.delete("/admin/secretarias/{sec_id}")
def eliminar_secretaria_admin(sec_id: int, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    sec = db.query(models.Secretaria).filter(models.Secretaria.id == sec_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Secretaría no encontrada.")
    en_uso = db.query(models.Empleado).filter(func.upper(models.Empleado.secretaria) == sec.nombre.upper(), models.Empleado.activo == True).count()
    if en_uso > 0:
        raise HTTPException(status_code=400, detail=f"No se puede eliminar: hay {en_uso} agente(s) asignados a esta Secretaría.")
    nom = sec.nombre
    db.delete(sec)
    db.commit()
    registrar_auditoria(db, user, "BAJA SECRETARÍA", f"Eliminó la Secretaría '{nom}'")
    return {"mensaje": f"Secretaría '{nom}' eliminada correctamente."}

@app.get("/admin/funciones")
def ver_funciones_admin(db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)):
    lista = db.query(models.Funcion).order_by(models.Funcion.nombre).all()
    if not lista:
        por_defecto = models.Funcion(nombre="ADMINISTRATIVA")
        db.add(por_defecto)
        db.commit()
        db.refresh(por_defecto)
        return [por_defecto]
    return lista

@app.post("/admin/funciones")
def crear_funcion_admin(fn: ItemCatalogoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    nom = fn.nombre.strip().upper()
    existe = db.query(models.Funcion).filter(func.upper(models.Funcion.nombre) == nom).first()
    if existe:
        raise HTTPException(status_code=400, detail="Esa Función ya existe.")
    nueva = models.Funcion(nombre=nom)
    db.add(nueva)
    db.commit()
    db.refresh(nueva)
    registrar_auditoria(db, user, "ALTA FUNCIÓN", f"Creó la Función '{nom}'")
    return {"mensaje": f"Función '{nom}' creada con éxito", "funcion": nueva}

@app.put("/admin/funciones/{fn_id}")
def editar_funcion_admin(fn_id: int, datos: ItemCatalogoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    fn = db.query(models.Funcion).filter(models.Funcion.id == fn_id).first()
    if not fn:
        raise HTTPException(status_code=404, detail="Función no encontrada.")
    nuevo_nom = datos.nombre.strip().upper()
    if not nuevo_nom:
        raise HTTPException(status_code=400, detail="El nombre no puede estar vacío.")
    existe = db.query(models.Funcion).filter(func.upper(models.Funcion.nombre) == nuevo_nom, models.Funcion.id != fn_id).first()
    if existe:
        raise HTTPException(status_code=400, detail="Ya existe otra Función con ese nombre.")
    nom_anterior = fn.nombre
    fn.nombre = nuevo_nom
    db.query(models.Empleado).filter(func.upper(models.Empleado.funcion) == nom_anterior.upper()).update({"funcion": nuevo_nom}, synchronize_session=False)
    db.commit()
    registrar_auditoria(db, user, "EDICIÓN FUNCIÓN", f"Renombró Función '{nom_anterior}' a '{nuevo_nom}'")
    return {"mensaje": f"Función actualizada a '{nuevo_nom}'."}

@app.delete("/admin/funciones/{fn_id}")
def eliminar_funcion_admin(fn_id: int, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    fn = db.query(models.Funcion).filter(models.Funcion.id == fn_id).first()
    if not fn:
        raise HTTPException(status_code=404, detail="Función no encontrada.")
    en_uso = db.query(models.Empleado).filter(func.upper(models.Empleado.funcion) == fn.nombre.upper(), models.Empleado.activo == True).count()
    if en_uso > 0:
        raise HTTPException(status_code=400, detail=f"No se puede eliminar: hay {en_uso} agente(s) asignados a esta Función.")
    nom = fn.nombre
    db.delete(fn)
    db.commit()
    registrar_auditoria(db, user, "BAJA FUNCIÓN", f"Eliminó la Función '{nom}'")
    return {"mensaje": f"Función '{nom}' eliminada correctamente."}

@app.get("/admin/feriados")
def ver_feriados_admin(db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)):
    feriados = db.query(models.Feriado).order_by(models.Feriado.fecha.desc()).all()
    return [{
        "id": f.id,
        "fecha": f.fecha.strftime("%Y-%m-%d"),
        "fecha_str": f.fecha.strftime("%d/%m/%Y"),
        "descripcion": f.descripcion
    } for f in feriados]

@app.post("/admin/feriados")
def crear_feriado_admin(datos: FeriadoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    existe = db.query(models.Feriado).filter(models.Feriado.fecha == datos.fecha).first()
    if existe:
        raise HTTPException(status_code=400, detail="Esa fecha ya está registrada como Feriado / Asueto.")
    nuevo = models.Feriado(fecha=datos.fecha, descripcion=datos.descripcion.strip().upper())
    db.add(nuevo)
    db.commit()
    registrar_auditoria(db, user, "ALTA FERIADO", f"Declaró Feriado/Asueto el día {datos.fecha.strftime('%d/%m/%Y')}: {nuevo.descripcion}")
    return {"mensaje": f"Feriado {datos.fecha.strftime('%d/%m/%Y')} registrado con éxito."}

@app.delete("/admin/feriados/{feriado_id}")
def eliminar_feriado_admin(feriado_id: int, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    fer = db.query(models.Feriado).filter(models.Feriado.id == feriado_id).first()
    if not fer:
        raise HTTPException(status_code=404, detail="Feriado no encontrado.")
    detalle = f"{fer.fecha.strftime('%d/%m/%Y')} ({fer.descripcion})"
    db.delete(fer)
    db.commit()
    registrar_auditoria(db, user, "BAJA FERIADO", f"Eliminó el Feriado {detalle}")
    return {"mensaje": "Feriado eliminado correctamente."}

# ==========================================
# ASISTENCIA MANUAL / LICENCIAS
# ==========================================
@app.post("/admin/asistencias/manual")
def corregir_o_cargar_asistencia_web(datos: AsistenciaManualAdmin, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    dni_limpio = limpiar_solo_numeros(datos.dni)
    empleado = db.query(models.Empleado).filter(models.Empleado.dni == dni_limpio).first()
    if not empleado:
        raise HTTPException(status_code=404, detail="No existe ningún agente con ese DNI.")

    motivo_txt = (datos.comentario or "").strip()
    if not motivo_txt:
        raise HTTPException(status_code=400, detail="Debe ingresar un comentario o motivo explicando por qué realiza esta modificación.")

    asis = db.query(models.Asistencia).filter(
        models.Asistencia.empleado_id == empleado.id,
        models.Asistencia.fecha == datos.fecha
    ).first()

    llegada_limpia = datos.hora_llegada.strip() if datos.hora_llegada and datos.hora_llegada.strip() else None
    salida_limpia = datos.hora_salida.strip() if datos.hora_salida and datos.hora_salida.strip() else None
    if datos.estado in ["Falta", "Licencia"]:
        llegada_limpia, salida_limpia = None, None

    if not asis:
        asis = models.Asistencia(
            empleado_id=empleado.id, fecha=datos.fecha, estado=datos.estado,
            hora_llegada=llegada_limpia, hora_salida=salida_limpia, sincronizado=True
        )
        db.add(asis)
        accion_log = "CARGA MANUAL ASISTENCIA/LICENCIA"
    else:
        asis.estado = datos.estado
        asis.hora_llegada = llegada_limpia
        asis.hora_salida = salida_limpia
        accion_log = "CORRECCIÓN HORARIO / ESTADO"

    db.commit()
    registrar_auditoria(
        db, user, accion_log,
        f"Agente: {empleado.nombre_completo} (DNI {dni_limpio}) | Fecha: {datos.fecha.strftime('%d/%m/%Y')} -> Estado: {datos.estado} (Entrada: {llegada_limpia or '-'}, Salida: {salida_limpia or '-'}) | MOTIVO: {motivo_txt}"
    )
    return {"mensaje": f"Registro de {empleado.nombre_completo} del día {datos.fecha.strftime('%d/%m/%Y')} guardado correctamente."}

# ==========================================
# PADRÓN DE EMPLEADOS E IMPORTACIÓN MASIVA
# ==========================================
@app.get("/admin/empleados")
def ver_todos_los_empleados_admin(sector_id: int | None = None, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    query = db.query(models.Empleado).filter(models.Empleado.activo == True)
    if sector_id:
        query = query.filter(models.Empleado.sector_id == sector_id)
    empleados = query.order_by(models.Empleado.nombre_completo).all()
    return [{
        "id": emp.id,
        "dni": emp.dni,
        "nombre_completo": emp.nombre_completo,
        "legajo": emp.legajo,
        "secretaria": getattr(emp, "secretaria", None) or "GOBIERNO",
        "funcion": getattr(emp, "funcion", None) or "ADMINISTRATIVA",
        "sector_id": emp.sector_id,
        "sector_nombre": emp.sector.nombre if emp.sector else "Sin sector"
    } for emp in empleados]

@app.post("/admin/empleados")
def crear_empleado_admin(empleado: EmpleadoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    dni_limpio = limpiar_solo_numeros(empleado.dni)
    cuil_limpio = limpiar_solo_numeros(empleado.legajo)
    existe = db.query(models.Empleado).filter((models.Empleado.dni == dni_limpio) | (models.Empleado.legajo == cuil_limpio)).first()
    if existe:
        raise HTTPException(status_code=400, detail="El DNI o CUIL/Legajo ya está registrado en la base de datos.")

    nuevo_empleado = models.Empleado(
        dni=dni_limpio, nombre_completo=empleado.nombre_completo.strip().upper(),
        legajo=cuil_limpio, secretaria=empleado.secretaria.strip().upper(),
        funcion=empleado.funcion.strip().upper(), sector_id=empleado.sector_id, activo=True
    )
    db.add(nuevo_empleado)
    db.commit()
    motivo_extra = f" | NOTA: {empleado.comentario.strip()}" if empleado.comentario and empleado.comentario.strip() else ""
    registrar_auditoria(db, user, "ALTA EMPLEADO", f"Registró a {nuevo_empleado.nombre_completo} (DNI: {dni_limpio}, CUIL: {cuil_limpio}){motivo_extra}")
    return {"mensaje": f"Empleado {nuevo_empleado.nombre_completo} (DNI: {dni_limpio}) registrado con éxito"}

@app.put("/admin/empleados/{empleado_id}")
def editar_empleado_admin(empleado_id: int, datos: EmpleadoNuevo, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    empleado = db.query(models.Empleado).filter(models.Empleado.id == empleado_id).first()
    if not empleado:
        raise HTTPException(status_code=404, detail="Empleado no encontrado.")
    motivo_txt = (datos.comentario or "").strip()
    if not motivo_txt:
        raise HTTPException(status_code=400, detail="Por favor, escriba brevemente el motivo por el cual modifica los datos del agente.")

    dni_limpio = limpiar_solo_numeros(datos.dni)
    cuil_limpio = limpiar_solo_numeros(datos.legajo)
    duplicado = db.query(models.Empleado).filter(
        models.Empleado.id != empleado_id,
        (models.Empleado.dni == dni_limpio) | (models.Empleado.legajo == cuil_limpio)
    ).first()
    if duplicado:
        raise HTTPException(status_code=400, detail="El DNI o CUIL/Legajo ya pertenece a otro empleado.")

    datos_antes = f"{empleado.nombre_completo} (DNI:{empleado.dni}, CUIL:{empleado.legajo}, Sec:{empleado.secretaria}, Func:{empleado.funcion})"
    empleado.nombre_completo = datos.nombre_completo.strip().upper()
    empleado.dni = dni_limpio
    empleado.legajo = cuil_limpio
    empleado.secretaria = datos.secretaria.strip().upper()
    empleado.funcion = datos.funcion.strip().upper()
    empleado.sector_id = datos.sector_id
    db.commit()
    registrar_auditoria(db, user, "EDICIÓN EMPLEADO", f"Modificó ID #{empleado.id}. Antes: [{datos_antes}] -> Ahora: [{empleado.nombre_completo}] | MOTIVO: {motivo_txt}")
    return {"mensaje": "Datos actualizados correctamente."}

@app.post("/admin/importar-masivo")
def importar_empleados_masivo(payload: ImportacionMasivaTexto, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_carga)):
    lineas = [l.strip() for l in payload.csv_texto.splitlines() if l.strip()]
    if not lineas:
        raise HTTPException(status_code=400, detail="El archivo o texto está vacío.")

    creados, actualizados = 0, 0
    for idx, linea in enumerate(lineas):
        sep = ';' if ';' in linea else ('\t' if '\t' in linea else ',')
        partes = [p.strip() for p in linea.split(sep)]
        if len(partes) < 2:
            continue
        if idx == 0 and not limpiar_solo_numeros(partes[0]):
            continue

        if len(partes) >= 6 and limpiar_solo_numeros(partes[1]):
            cuil, dni = limpiar_solo_numeros(partes[0]), limpiar_solo_numeros(partes[1])
            nombre = partes[2].strip().upper()
            secretaria = (partes[3].strip() or "GOBIERNO").upper()
            sector_nom = partes[4].strip() or "General"
            funcion = (partes[5].strip() or "ADMINISTRATIVA").upper()
        else:
            cuil = limpiar_solo_numeros(partes[0])
            dni = cuil[2:10] if len(cuil) == 11 else cuil
            nombre = partes[1].strip().upper()
            secretaria = (partes[2].strip() if len(partes) > 2 and partes[2].strip() else "GOBIERNO").upper()
            sector_nom = partes[3].strip() if len(partes) > 3 and partes[3].strip() else "General"
            funcion = (partes[4].strip() if len(partes) > 4 and partes[4].strip() else "ADMINISTRATIVA").upper()

        if not nombre or (not cuil and not dni):
            continue
        cuil = cuil or dni
        dni = dni or (cuil[2:10] if len(cuil) == 11 else cuil)

        if not db.query(models.Secretaria).filter(func.upper(models.Secretaria.nombre) == secretaria).first():
            db.add(models.Secretaria(nombre=secretaria))
            db.flush()
        if not db.query(models.Funcion).filter(func.upper(models.Funcion.nombre) == funcion).first():
            db.add(models.Funcion(nombre=funcion))
            db.flush()
        sector_obj = db.query(models.Sector).filter(func.lower(models.Sector.nombre) == sector_nom.lower()).first()
        if not sector_obj:
            sector_obj = models.Sector(nombre=sector_nom)
            db.add(sector_obj)
            db.flush()

        emp_existente = db.query(models.Empleado).filter((models.Empleado.dni == dni) | (models.Empleado.legajo == cuil)).first()
        if emp_existente:
            emp_existente.nombre_completo, emp_existente.dni, emp_existente.legajo = nombre, dni, cuil
            emp_existente.secretaria, emp_existente.funcion, emp_existente.sector_id, emp_existente.activo = secretaria, funcion, sector_obj.id, True
            actualizados += 1
        else:
            db.add(models.Empleado(dni=dni, legajo=cuil, nombre_completo=nombre, secretaria=secretaria, funcion=funcion, sector_id=sector_obj.id, activo=True))
            creados += 1

    db.commit()
    registrar_auditoria(db, user, "IMPORTACIÓN MASIVA", f"Sincronizó padrón masivo: {creados} nuevos y {actualizados} actualizados.")
    return {"mensaje": f"Importación completada: {creados} agentes nuevos creados y {actualizados} actualizados."}

# ==========================================
# USUARIOS, CLAVES, BLOQUEO Y AUDITORÍA
# ==========================================
@app.get("/admin/encargados")
def ver_encargados_admin(db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    encargados = db.query(models.Encargado).order_by(models.Encargado.id).all()
    return [{
        "id": enc.id, "usuario": enc.usuario,
        "nombre_completo": getattr(enc, "nombre_completo", None) or enc.usuario,
        "rol": enc.rol,
        "activo": getattr(enc, "activo", True) if getattr(enc, "activo", True) is not None else True,
        "sector_nombre": enc.sector.nombre if enc.sector else "Global (Todos los sectores)"
    } for enc in encargados]

@app.post("/admin/encargados")
def crear_encargado_admin(datos: EncargadoNuevoAdmin, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    if db.query(models.Encargado).filter(models.Encargado.usuario == datos.usuario.strip()).first():
        raise HTTPException(status_code=400, detail="Ese nombre de usuario ya existe.")
    rol_elegido = datos.rol if datos.rol in ["admin", "carga", "reportes", "encargado"] else "encargado"
    nombre_op = (datos.nombre_completo or datos.usuario).strip().upper()
    nuevo = models.Encargado(
        usuario=datos.usuario.strip(), nombre_completo=nombre_op,
        password_hash=get_password_hash(datos.password),
        sector_id=datos.sector_id if rol_elegido == "encargado" else None,
        rol=rol_elegido, activo=True
    )
    db.add(nuevo)
    db.commit()
    registrar_auditoria(db, admin, "ALTA USUARIO SISTEMA", f"Dio de alta al usuario '{nuevo.usuario}' ({nombre_op}) con rol '{rol_elegido.upper()}'")
    return {"mensaje": f"Usuario {nuevo.usuario} ({nombre_op}) creado con éxito."}

@app.put("/admin/encargados/{enc_id}/password")
def cambiar_password_usuario(enc_id: int, datos: CambioPasswordAdmin, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    enc = db.query(models.Encargado).filter(models.Encargado.id == enc_id).first()
    if not enc:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")
    if len(datos.nueva_password.strip()) < 4:
        raise HTTPException(status_code=400, detail="La contraseña debe tener al menos 4 caracteres.")
    enc.password_hash = get_password_hash(datos.nueva_password.strip())
    db.commit()
    registrar_auditoria(db, admin, "CAMBIO CLAVE USUARIO", f"Actualizó contraseña del usuario '{enc.usuario}'")
    return {"mensaje": f"Contraseña de '{enc.usuario}' actualizada con éxito."}

@app.put("/admin/encargados/{enc_id}/estado")
def cambiar_estado_usuario(enc_id: int, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    enc = db.query(models.Encargado).filter(models.Encargado.id == enc_id).first()
    if not enc:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")
    if enc.id == admin.id:
        raise HTTPException(status_code=400, detail="No puede bloquear su propia cuenta de Administrador Total.")
    nuevo_estado = not (True if getattr(enc, "activo", True) is None else getattr(enc, "activo", True))
    enc.activo = nuevo_estado
    db.commit()
    registrar_auditoria(db, admin, "ACTIVÓ USUARIO" if nuevo_estado else "BLOQUEÓ USUARIO", f"Usuario '{enc.usuario}' -> {'ACTIVO' if nuevo_estado else 'BLOQUEADO'}")
    return {"mensaje": f"Usuario '{enc.usuario}' {'activado' if nuevo_estado else 'bloqueado'} correctamente."}

@app.get("/admin/auditoria")
def obtener_historial_auditoria(limite: int = 200, db: Session = Depends(get_db), admin: models.Encargado = Depends(obtener_admin_total)):
    logs = db.query(models.AuditoriaLog).order_by(models.AuditoriaLog.id.desc()).limit(limite).all()
    return [{"id": l.id, "fecha_hora": l.fecha_hora, "usuario": l.usuario, "nombre_operador": l.nombre_operador, "accion": l.accion, "detalle": l.detalle} for l in logs]

# ==========================================
# CONSULTA DE ASISTENCIAS, DASHBOARD Y PDF
# ==========================================
@app.get("/admin/asistencias/{fecha_solicitada}")
def obtener_todas_asistencias(
    fecha_solicitada: date, hasta: date | None = None, sector_id: int | None = None, dni: str | None = None,
    db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)
):
    fecha_fin = hasta if hasta else fecha_solicitada
    query = db.query(models.Asistencia).join(models.Empleado).filter(
        models.Asistencia.fecha >= fecha_solicitada, models.Asistencia.fecha <= fecha_fin
    )
    if sector_id:
        query = query.filter(models.Empleado.sector_id == sector_id)
    if dni and dni.strip():
        query = query.filter(models.Empleado.dni.contains(dni.strip()))

    asistencias = query.order_by(models.Asistencia.fecha.desc(), models.Empleado.nombre_completo).all()
    resultado = []
    for asis in asistencias:
        estado_real = asis.estado if asis.estado else "Presente"
        calc = calcular_tiempos_jornada(asis.hora_llegada, asis.hora_salida, asis.fecha)
        resultado.append({
            "empleado_id": asis.empleado_id,
            "fecha": asis.fecha.strftime("%d/%m/%Y"),
            "fecha_iso": asis.fecha.strftime("%Y-%m-%d"),
            "dni": asis.empleado.dni,
            "nombre": asis.empleado.nombre_completo,
            "legajo": limpiar_solo_numeros(asis.empleado.legajo),
            "sector_id": asis.empleado.sector_id,
            "sector": asis.empleado.sector.nombre if asis.empleado.sector else "Sin sector",
            "hora_llegada": asis.hora_llegada,
            "hora_salida": asis.hora_salida,
            "salida_estimada": calc["salida_estimada"],
            "tiempo_trabajado": calc["trabajado_str"],
            "en_curso": calc["en_curso"] and (estado_real == "Presente"),
            "cumplio_jornada": calc["cumplio_jornada"],
            "estado": estado_real,
            "foto_llegada": asis.foto_llegada,
            "foto_salida": asis.foto_salida,
            "terminal_entrada": getattr(asis, "terminal_entrada", None),
            "terminal_salida": getattr(asis, "terminal_salida", None)
        })
    return resultado

@app.get("/admin/dashboard")
def obtener_dashboard_admin(db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)):
    hoy = obtener_ahora_arg().date()
    total_empleados = db.query(models.Empleado).filter(models.Empleado.activo == True).count()
    asistencias_hoy = db.query(models.Asistencia).filter(models.Asistencia.fecha == hoy).all()
    presentes, faltas, licencias = 0, 0, 0
    for asis in asistencias_hoy:
        est = asis.estado or "Presente"
        if est == "Falta": faltas += 1
        elif est == "Licencia": licencias += 1
        else: presentes += 1
    sin_marcar = max(0, total_empleados - (presentes + faltas + licencias))
    ranking = db.query(models.Sector.nombre, func.count(models.Asistencia.id).label('total_faltas')).select_from(models.Asistencia).join(models.Empleado).join(models.Sector).filter(
        models.Asistencia.estado == 'Falta', models.Asistencia.fecha >= hoy.replace(day=1), models.Asistencia.fecha <= hoy
    ).group_by(models.Sector.nombre).order_by(func.count(models.Asistencia.id).desc()).limit(3).all()
    return {
        "hoy": {"total": total_empleados, "presentes": presentes, "faltas": faltas, "licencias": licencias, "sin_marcar": sin_marcar},
        "ranking_mes": [{"sector": r[0], "faltas": r[1]} for r in ranking]
    }

@app.get("/logo.png")
def obtener_logo_muni():
    if os.path.exists("logo_muni_web.png"):
        return FileResponse("logo_muni_web.png")
    if os.path.exists("logo_muni.png"):
        return FileResponse("logo_muni.png")
    raise HTTPException(status_code=404, detail="Logo no encontrado")

@app.get("/admin/reporte_pdf")
def descargar_pdf_admin(
    fecha: date | None = None, hasta: date | None = None, sector_id: int | None = None, dni: str | None = None,
    db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)
):
    fecha_desde = fecha if fecha else obtener_ahora_arg().date()
    fecha_hasta = hasta if hasta else fecha_desde
    query = db.query(models.Asistencia).join(models.Empleado).outerjoin(models.Sector).filter(
        models.Asistencia.fecha >= fecha_desde, models.Asistencia.fecha <= fecha_hasta
    )
    nombre_sector_filtro = "Todos los Sectores"
    if sector_id:
        query = query.filter(models.Empleado.sector_id == sector_id)
        sec_obj = db.query(models.Sector).filter(models.Sector.id == sector_id).first()
        if sec_obj:
            nombre_sector_filtro = sec_obj.nombre
    if dni and dni.strip():
        query = query.filter(models.Empleado.dni.contains(dni.strip()))

    asistencias = query.order_by(models.Sector.nombre.asc(), models.Asistencia.fecha.desc(), models.Empleado.nombre_completo.asc()).all()
    if not asistencias:
        raise HTTPException(status_code=404, detail="No hay asistencias registradas para ese filtro.")

    buffer = io.BytesIO()
    pdf = SimpleDocTemplate(buffer, pagesize=A4, topMargin=30, bottomMargin=30)
    elementos, estilos = [], getSampleStyleSheet()
    if os.path.exists("logo_muni.png"):
        elementos.append(Image("logo_muni.png", width=480, height=110))
        elementos.append(Spacer(1, 10))

    rango_txt = fecha_desde.strftime('%d/%m/%Y') if fecha_desde == fecha_hasta else f"del {fecha_desde.strftime('%d/%m/%Y')} al {fecha_hasta.strftime('%d/%m/%Y')}"
    elementos.append(Paragraph(f"<b>Reporte General de Tarja Municipal</b><br/><font size=12 color='#15803d'>{nombre_sector_filtro} ({rango_txt})</font>", estilos['Title']))
    elementos.append(Spacer(1, 15))

    asistencias_por_sector = {}
    for asis in asistencias:
        sec_nom = asis.empleado.sector.nombre if asis.empleado.sector else "Sin Sector Asignado"
        asistencias_por_sector.setdefault(sec_nom, []).append(asis)

    for sec_nombre, lista_asis in asistencias_por_sector.items():
        elementos.append(Paragraph(f"<b>SECTOR: {sec_nombre.upper()}</b> <font size=9 color='#475569'>({len(lista_asis)} registros)</font>", estilos['Heading3']))
        elementos.append(Spacer(1, 4))
        datos_tabla = [["Fecha", "CUIL", "DNI", "Empleado", "Entrada", "Salida", "Horas"]]
        for asis in lista_asis:
            emp = asis.empleado
            if asis.estado and asis.estado != "Presente":
                llegada, salida, trabajado = asis.estado, asis.estado, "00h 00m"
            else:
                llegada = asis.hora_llegada or "-"
                salida = asis.hora_salida or "En curso"
                trabajado = calcular_tiempos_jornada(asis.hora_llegada, asis.hora_salida, asis.fecha)["trabajado_str"]
            datos_tabla.append([asis.fecha.strftime("%d/%m/%Y"), limpiar_solo_numeros(emp.legajo), limpiar_solo_numeros(emp.dni) or "-", emp.nombre_completo, llegada, salida, trabajado])

        tabla = Table(datos_tabla, colWidths=[58, 65, 55, 160, 50, 50, 58])
        tabla.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#15803d')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 8.5),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('TOPPADDING', (0, 0), (-1, 0), 8),
            ('BACKGROUND', (0, 1), (-1, -1), colors.HexColor('#f8fafc')),
            ('GRID', (0, 0), (-1, -1), 0.7, colors.HexColor('#cbd5e1'))
        ]))
        elementos.append(tabla)
        elementos.append(Spacer(1, 18))

    pdf.build(elementos)
    pdf_bytes = buffer.getvalue()
    buffer.close()
    nombre_archivo = f"Tarja_{nombre_sector_filtro.replace(' ', '_')}_{fecha_desde}_al_{fecha_hasta}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename={nombre_archivo}"})

# ==========================================
# RUTAS DE ENCARGADOS (APP MÓVIL)
# ==========================================
@app.get("/empleados")
def obtener_empleados_sector(db: Session = Depends(get_db), usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    if usuario_actual.rol in ["admin", "carga", "reportes", "rrhh"] and not usuario_actual.sector_id:
        return db.query(models.Empleado).filter(models.Empleado.activo == True).all()
    return db.query(models.Empleado).filter(models.Empleado.sector_id == usuario_actual.sector_id, models.Empleado.activo == True).all()

@app.post("/asistencias/sincronizar")
def sincronizar_asistencias(asistencias: List[schemas.AsistenciaCreate], db: Session = Depends(get_db), usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    for asis in asistencias:
        reg = db.query(models.Asistencia).filter(models.Asistencia.empleado_id == asis.empleado_id, models.Asistencia.fecha == asis.fecha).first()
        if reg:
            if asis.hora_llegada: reg.hora_llegada = asis.hora_llegada
            if asis.hora_salida: reg.hora_salida = asis.hora_salida
        else:
            db.add(models.Asistencia(empleado_id=asis.empleado_id, fecha=asis.fecha, hora_llegada=asis.hora_llegada, hora_salida=asis.hora_salida, estado="Presente"))
    db.commit()
    registrar_auditoria(db, usuario_actual, "SINCRONIZACIÓN APP", f"Sincronizó {len(asistencias)} asistencias desde el celular.")
    return {"mensaje": f"Se sincronizaron {len(asistencias)} registros con éxito."}

@app.get("/asistencias/hoy")
def obtener_asistencias_hoy(db: Session = Depends(get_db), usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    hoy = obtener_ahora_arg().date()
    ids = [e.id for e in db.query(models.Empleado).filter(models.Empleado.sector_id == usuario_actual.sector_id).all()]
    return db.query(models.Asistencia).filter(models.Asistencia.empleado_id.in_(ids), models.Asistencia.fecha == hoy).all()

@app.put("/asistencias/{empleado_id}/estado")
def registrar_estado_especial(empleado_id: int, estado: str, comentario: str | None = None, db: Session = Depends(get_db), usuario_actual: models.Encargado = Depends(obtener_usuario_actual)):
    hoy = obtener_ahora_arg().date()
    emp = db.query(models.Empleado).filter(models.Empleado.id == empleado_id).first()
    asis = db.query(models.Asistencia).filter(models.Asistencia.empleado_id == empleado_id, models.Asistencia.fecha == hoy).first()
    if not asis:
        db.add(models.Asistencia(empleado_id=empleado_id, fecha=hoy, estado=estado))
    else:
        asis.estado = estado
        if estado != "Presente":
            asis.hora_llegada, asis.hora_salida = None, None
    db.commit()
    nom = emp.nombre_completo if emp else f"ID {empleado_id}"
    registrar_auditoria(db, usuario_actual, "CAMBIO ESTADO ASISTENCIA", f"Marcó '{estado}' a {nom} en fecha {hoy}" + (f" | Motivo: {comentario}" if comentario else ""))
    return {"mensaje": f"Estado actualizado a {estado}."}

@app.get("/empleados/{empleado_id}/historial")
def obtener_historial_empleado(empleado_id: int, fecha_inicio: date, fecha_fin: date, db: Session = Depends(get_db)):
    emp = db.query(models.Empleado).filter(models.Empleado.id == empleado_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Empleado no existe")
    asistencias = db.query(models.Asistencia).filter(
        models.Asistencia.empleado_id == empleado_id, models.Asistencia.fecha >= fecha_inicio, models.Asistencia.fecha <= fecha_fin
    ).order_by(models.Asistencia.fecha).all()
    min_tot, detalle = 0, []
    for a in asistencias:
        est = a.estado or "Presente"
        if est == "Presente" and a.hora_llegada:
            c = calcular_tiempos_jornada(a.hora_llegada, a.hora_salida, a.fecha)
            min_tot += c["minutos_totales"]
            detalle.append({"fecha": a.fecha, "llegada": a.hora_llegada, "salida": a.hora_salida or "En curso", "horas_trabajadas": c["trabajado_str"], "estado": est})
        else:
            detalle.append({"fecha": a.fecha, "llegada": "-", "salida": "-", "horas_trabajadas": "00h 00m", "estado": est})
    return {"empleado": emp.nombre_completo, "legajo": limpiar_solo_numeros(emp.legajo), "total_horas": f"{min_tot // 60}h {min_tot % 60}m", "detalle": detalle}

# =====================================================================
# KIOSCO POR DNI: VALIDACIÓN CONTRA BD (PC SIN GPS / CELULAR CON GPS POR SECTOR)
# =====================================================================
@app.post("/kiosco/fichar")
def fichar_por_dni(datos: FichajeKioscoRequest, request: Request, db: Session = Depends(get_db)):
    token_equipo = (datos.terminal_token or "").strip()
    terminal = db.query(models.TerminalAutorizada).filter(
        models.TerminalAutorizada.llave_token == token_equipo,
        models.TerminalAutorizada.activa == True,
        models.TerminalAutorizada.activada == True
    ).first()

    if not terminal:
        raise HTTPException(status_code=403, detail="NO HABILITADO PARA REGISTRAR")

    ahora = obtener_ahora_arg()
    ip_actual = obtener_ip_cliente(request)
    terminal.ultimo_uso = ahora.strftime("%d/%m/%Y %H:%M:%S")
    terminal.ultima_ip = ip_actual

    tipo_eq = (getattr(terminal, "tipo", None) or "PC").upper()
    tipo_accion = datos.tipo.lower().strip()
    etiqueta_origen = f"PC {terminal.nombre} (IP: {ip_actual})"

    # VALIDACIÓN DE GPS EXCLUSIVA PARA CELULARES SEGÚN SU SECTOR
    if tipo_eq == "CELULAR" and tipo_accion in ["entrada", "salida"]:
        if datos.latitud is None or datos.longitud is None:
            raise HTTPException(status_code=400, detail="Este celular requiere GPS activo y permiso de ubicación para fichar.")

        sector_cel = (getattr(terminal, "sector_nombre", None) or "").strip()
        zonas_activas = db.query(models.ZonaGPS).filter(models.ZonaGPS.activa == True).all()

        zonas_permitidas = []
        for z in zonas_activas:
            sec_zona = parsear_sectores_zona(getattr(z, "sectores_habilitados", None))
            if not sec_zona or sector_cel.lower() in [s.lower() for s in sec_zona]:
                zonas_permitidas.append(z)

        if not zonas_permitidas:
            raise HTTPException(
                status_code=400,
                detail=f"El sector '{sector_cel}' no tiene coordenadas GPS habilitadas. Consulte con el Administrador."
            )

        zona_cercana, menor_dist = None, None
        for z in zonas_permitidas:
            d = calcular_distancia_metros(datos.latitud, datos.longitud, z.latitud, z.longitud)
            if menor_dist is None or d < menor_dist:
                menor_dist, zona_cercana = d, z

        if zona_cercana and menor_dist is not None and menor_dist <= zona_cercana.radio_metros:
            etiqueta_origen = f"CELULAR {terminal.nombre} | GPS {zona_cercana.nombre} ({int(round(menor_dist))}m) | IP: {ip_actual}"
        else:
            dist_txt = int(round(menor_dist)) if menor_dist is not None else 0
            raise HTTPException(
                status_code=400,
                detail=f"Fuera de zona permitida para {sector_cel}: estás a {dist_txt} m de {zona_cercana.nombre} (máximo permitido: {zona_cercana.radio_metros} m)."
            )

    dni_limpio = limpiar_solo_numeros(datos.dni)
    empleado = db.query(models.Empleado).filter(models.Empleado.dni == dni_limpio, models.Empleado.activo == True).first()
    if not empleado:
        raise HTTPException(status_code=404, detail="No se encontró ningún empleado registrado con ese DNI.")

    hoy = ahora.date()
    hora_actual = ahora.strftime("%H:%M")
    asistencia = db.query(models.Asistencia).filter(models.Asistencia.empleado_id == empleado.id, models.Asistencia.fecha == hoy).first()

    if tipo_accion == "consulta":
        db.commit()
        asis_mes = db.query(models.Asistencia).filter(
            models.Asistencia.empleado_id == empleado.id, models.Asistencia.fecha >= hoy.replace(day=1), models.Asistencia.fecha <= hoy
        ).all()
        min_mes = sum(
            calcular_tiempos_jornada(a.hora_llegada, a.hora_salida, a.fecha)["minutos_totales"]
            for a in asis_mes if (a.estado or "Presente") == "Presente" and a.hora_llegada
        )
        acumulado_mes_str = f"{min_mes // 60} hs {min_mes % 60} min"

        if not asistencia or not asistencia.hora_llegada:
            return {
                "empleado": empleado.nombre_completo, "dni": empleado.dni, "legajo": limpiar_solo_numeros(empleado.legajo),
                "sector": empleado.sector.nombre if empleado.sector else "Sin sector",
                "mensaje": "Hoy todavía no registraste horario de entrada.",
                "submensaje": f"Acumulado trabajado en este mes: {acumulado_mes_str}"
            }
        calc_hoy = calcular_tiempos_jornada(asistencia.hora_llegada, asistencia.hora_salida, hoy)
        estado_txt = "En curso (Trabajando)" if calc_hoy["en_curso"] else f"Finalizado (Salió {asistencia.hora_salida})"
        return {
            "empleado": empleado.nombre_completo, "dni": empleado.dni, "legajo": limpiar_solo_numeros(empleado.legajo),
            "sector": empleado.sector.nombre if empleado.sector else "Sin sector",
            "mensaje": f"Hoy llevás trabajado: {calc_hoy['trabajado_str']} ({estado_txt})",
            "submensaje": f"Entrada hoy: {asistencia.hora_llegada} hs | Salida p/ cumplir 6hs: {calc_hoy['salida_estimada']} hs | Total del Mes: {acumulado_mes_str}"
        }

    if tipo_accion == "entrada":
        if asistencia and asistencia.estado in ["Falta", "Licencia"]:
            raise HTTPException(status_code=400, detail=f"Usted figura hoy con estado: {asistencia.estado}. Consulte con Personal.")
        if asistencia and asistencia.hora_llegada:
            calc = calcular_tiempos_jornada(asistencia.hora_llegada, None, hoy)
            raise HTTPException(status_code=400, detail=f"Ya registraste tu entrada a las {asistencia.hora_llegada} hs (Llevás {calc['trabajado_str']}). Debés salir a las {calc['salida_estimada']} hs.")

        if not asistencia:
            db.add(models.Asistencia(
                empleado_id=empleado.id, fecha=hoy, hora_llegada=hora_actual, estado="Presente",
                sincronizado=True, foto_llegada=datos.foto_base64, terminal_entrada=etiqueta_origen
            ))
        else:
            asistencia.hora_llegada, asistencia.estado, asistencia.terminal_entrada = hora_actual, "Presente", etiqueta_origen
            if datos.foto_base64:
                asistencia.foto_llegada = datos.foto_base64
        db.commit()

        calc = calcular_tiempos_jornada(hora_actual, None, hoy)
        aviso_foto = "Fotografía de ingreso registrada correctamente." if datos.foto_base64 else "Registro sin cámara."
        return {
            "empleado": empleado.nombre_completo,
            "sector": empleado.sector.nombre if empleado.sector else "Sin sector",
            "mensaje": f"¡Entrada registrada a las {hora_actual} hs!",
            "submensaje": f"Para completar tus 6 horas de trabajo, tu horario de salida hoy es a las {calc['salida_estimada']} hs. ({aviso_foto} | {terminal.nombre})"
        }

    elif tipo_accion == "salida":
        if not asistencia or not asistencia.hora_llegada:
            raise HTTPException(status_code=400, detail="No tenés una entrada registrada hoy. Primero debés marcar entrada.")
        if asistencia.hora_salida:
            calc = calcular_tiempos_jornada(asistencia.hora_llegada, asistencia.hora_salida, hoy)
            raise HTTPException(status_code=400, detail=f"Ya registraste tu salida hoy a las {asistencia.hora_salida} hs (Total: {calc['trabajado_str']}).")

        asistencia.hora_salida = hora_actual
        asistencia.terminal_salida = etiqueta_origen
        if datos.foto_base64:
            asistencia.foto_salida = datos.foto_base64
        db.commit()

        calc = calcular_tiempos_jornada(asistencia.hora_llegada, hora_actual, hoy)
        estado_jornada = "¡Jornada de 6 horas completada!" if calc["cumplio_jornada"] else f"Atención: Salida antes de las {calc['salida_estimada']} hs (menos de 6 hs)."
        return {
            "empleado": empleado.nombre_completo,
            "sector": empleado.sector.nombre if empleado.sector else "Sin sector",
            "mensaje": f"¡Salida registrada a las {hora_actual} hs!",
            "submensaje": f"Tiempo total trabajado hoy: {calc['trabajado_str']}. {estado_jornada} ({terminal.nombre})"
        }
    else:
        raise HTTPException(status_code=400, detail="Acción inválida.")

# =====================================================================
# EXCEL 1 Y EXCEL 2
# =====================================================================
@app.get("/rrhh/exportar-diario")
def exportar_excel_diario(
    desde: date, hasta: date, sector_id: int | None = None, dni: str | None = None,
    db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)
):
    query = db.query(models.Asistencia).join(models.Empleado).filter(models.Asistencia.fecha >= desde, models.Asistencia.fecha <= hasta)
    if sector_id:
        query = query.filter(models.Empleado.sector_id == sector_id)
    if dni and dni.strip():
        query = query.filter(models.Empleado.dni.contains(dni.strip()))
    asistencias = query.order_by(models.Asistencia.fecha.desc(), models.Empleado.nombre_completo.asc()).all()

    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output, delimiter=';')
    writer.writerow(["Fecha", "CUIL", "DNI", "Apellido y Nombre", "Estado", "Hora Entrada", "Hora Salida Real", "Horas Trabajadas", "Horas Restadas del Dia"])

    for a in asistencias:
        emp = a.empleado
        est = a.estado or "Presente"
        if est == "Presente" and a.hora_llegada:
            c = calcular_tiempos_jornada(a.hora_llegada, a.hora_salida, a.fecha)
            min_t, trab_str = c["minutos_totales"], c["trabajado_str"]
        else:
            min_t, trab_str = 0, "00h 00m"
        min_r = 0 if est == "Licencia" else max(0, 360 - min_t)
        writer.writerow([
            a.fecha.strftime("%d/%m/%Y"), limpiar_solo_numeros(emp.legajo), limpiar_solo_numeros(emp.dni),
            (emp.nombre_completo or "").upper(), est, a.hora_llegada or "", a.hora_salida or "",
            trab_str, f"{min_r // 60:02d}h {min_r % 60:02d}m"
        ])

    output.seek(0)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=Reporte_Asistencia_{desde}_al_{hasta}.csv"})

@app.get("/rrhh/exportar-mensual-hacienda")
def exportar_mensual_hacienda(
    mes: int | None = None, anio: int | None = None, desde: date | None = None, hasta: date | None = None,
    sector_id: int | None = None, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)
):
    ahora = obtener_ahora_arg().date()
    anio_calc = desde.year if desde else (anio or ahora.year)
    mes_calc = desde.month if desde else (mes or ahora.month)
    _, ultimo_dia = calendar.monthrange(anio_calc, mes_calc)
    inicio, fin = date(anio_calc, mes_calc, 1), date(anio_calc, mes_calc, ultimo_dia)

    fechas_feriados = {f.fecha for f in db.query(models.Feriado).filter(models.Feriado.fecha >= inicio, models.Feriado.fecha <= fin).all()}
    dias_habiles = []
    cur = inicio
    while cur <= fin:
        if cur.weekday() < 5 and cur not in fechas_feriados:
            dias_habiles.append(cur)
        cur += timedelta(days=1)
    horas_del_mes = len(dias_habiles) * 6

    q_emp = db.query(models.Empleado).outerjoin(models.Sector).filter(models.Empleado.activo == True)
    if sector_id:
        q_emp = q_emp.filter(models.Empleado.sector_id == sector_id)
    empleados = q_emp.order_by(models.Sector.nombre.asc(), models.Empleado.nombre_completo.asc()).all()

    asis_map = {(a.empleado_id, a.fecha): a for a in db.query(models.Asistencia).filter(models.Asistencia.fecha >= inicio, models.Asistencia.fecha <= fin).all()}

    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output, delimiter=';')
    writer.writerow(["CUIL", "NOMBRE COMPLETO", "SECRETARIA", "SECTOR", "FUNCION", "HORAS DEL MES", "HORAS TRABAJADAS", "HORAS DESCONTADAS/RESTANTES", "HORAS ADICIONALES", "HORAS A PAGAR"])

    for idx, emp in enumerate(empleados, start=2):
        min_mes = 0
        for d in dias_habiles:
            reg = asis_map.get((emp.id, d))
            if reg:
                est = reg.estado or "Presente"
                if est == "Licencia":
                    min_mes += 360
                elif est == "Presente" and reg.hora_llegada:
                    min_mes += min(360, calcular_tiempos_jornada(reg.hora_llegada, reg.hora_salida, reg.fecha)["minutos_totales"])
        ht_val = str(min_mes // 60) if min_mes % 60 == 0 else str(round(min_mes / 60.0, 2)).replace('.', ',')
        writer.writerow([
            limpiar_solo_numeros(emp.legajo), (emp.nombre_completo or "").upper(),
            (getattr(emp, "secretaria", None) or "GOBIERNO").upper(),
            (emp.sector.nombre if emp.sector else "SIN SECTOR").upper(),
            (getattr(emp, "funcion", None) or "ADMINISTRATIVA").upper(),
            horas_del_mes, ht_val, f"=F{idx}-G{idx}", 0, f"=F{idx}-H{idx}+I{idx}"
        ])

    output.seek(0)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=Reporte_Mensual_{mes_calc:02d}_{anio_calc}.csv"})

@app.get("/rrhh/exportar-liquidacion")
def exportar_liquidacion_rrhh(desde: date, hasta: date, sector_id: int | None = None, dni: str | None = None, db: Session = Depends(get_db), user: models.Encargado = Depends(obtener_permiso_reportes)):
    return exportar_excel_diario(desde=desde, hasta=hasta, sector_id=sector_id, dni=dni, db=db, user=user)