"""Llena una MariaDB de prueba con datos sintéticos para la prueba de volumen.

El script no crea las tablas: lee su esquema de la propia base (information_schema)
y genera cada columna según su tipo, así los datos siempre respetan el esquema real.
Las columnas que usan la transformación y los controles de calidad (claves,
relaciones, estados, fechas y montos) siguen reglas propias; el resto se rellena
con valores genéricos. No copia ningún dato del origen.

Uso, con una MariaDB local:

  1. Levantar la instancia de prueba:
       docker run -d --name glamour-volumen -p 3307:3306 \
         -e MARIADB_ROOT_PASSWORD=prueba -e MARIADB_DATABASE=glamour mariadb:11

  2. Copiar el esquema del origen real, sin datos (las tablas de TABLAS):
       mysqldump --no-data -h <host real> -u <usuario> -p <base> <tablas...> > esquema.sql
       mysql -h 127.0.0.1 -P 3307 -u root -pprueba glamour < esquema.sql

  3. Generar los datos (usa las mismas variables MYSQL_* que el extractor):
       MYSQL_HOST=127.0.0.1 MYSQL_PORT=3307 MYSQL_USER=root MYSQL_PASSWORD=prueba \
       MYSQL_DATABASE=glamour python tests/volume/generar_datos_sinteticos.py --factor 10

--factor multiplica el volumen del origen (1 = el tamaño real al 2026-10-30; admite
decimales, por ejemplo 0.01 para una prueba rápida). Los catálogos pequeños
(webparametros, webmodulos, pagepagos, seccion) no crecen.

Reproduce a propósito los defectos conocidos del origen que hoy son advertencias:
fechas '0000-00-00', líneas de detalle y variantes de productos que no están en el
catálogo, y algunos pedidos de personas que no son vendedoras.

Requiere PyMySQL (src/extraction/requirements.txt).
"""

import argparse
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
import os
from pathlib import Path
import random
import re
import sys
import time


TRANSFORMACION = Path(__file__).resolve().parents[2] / "src" / "transformation"

# Filas de cada tabla en el origen al 2026-10-30 (docs/analisis_origen_2026-10-30.md).
FILAS_BASE = {
    "persona": 21908,
    "contenido": 5148,
    "campana": 174,
    "documento": 81085,
    "documentodetalle": 424953,
    "stockcontrol": 18938,
    "stockmovi": 359853,
    "stocknotas": 93504,
    "contenidoprenda": 94804,
    "campanarangos": 560,
    "sventas": 7094,
    "personasaldos": 5614,
    "seccioncontenido": 2286,
    "documentofile": 23199,
}

HOSTS_LOCALES = {"localhost", "127.0.0.1", "::1"}
VARIABLES = ("MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE")

ENTEROS = {"tinyint", "smallint", "mediumint", "int", "bigint", "year", "bit"}
DECIMALES = {"decimal", "numeric", "float", "double", "real"}
TEXTOS = {"char", "varchar", "tinytext", "text", "mediumtext", "longtext"}

FECHA_CERO = "0000-00-00"
PRIMER_DIA = date(2016, 11, 1)  # primer pedido del origen

N_COLORES = 40
N_TALLAS = 12
TALLAS = ("XS", "S", "M", "L", "XL", "XXL", "28", "30", "32", "34", "36", "38")
COLORES = ("Negro", "Blanco", "Rojo", "Azul", "Verde", "Beige", "Rosado", "Gris", "Mostaza", "Vino")
TONOS = ("", " claro", " oscuro", " pastel")
CONCEPTOS_ENTRADA = ("Compra", "Devolución", "Ajuste de inventario", "Transferencia", "Saldo inicial")
CONCEPTOS_SALIDA = ("Venta", "Merma", "Ajuste de inventario", "Transferencia", "Muestra")
ESTADOS_PEDIDO = (
    ("0", "Borrador"), ("1", "Emitido"), ("2", "Pago reportado"), ("3", "Por Facturar"),
    ("4", "Facturado"), ("5", "Despachado"), ("6", "Entregado"), ("9", "Anulado"),
)
# Reparto de estados parecido al del origen: 26% de anulados y casi todo lo demás
# facturado, despachado o entregado.
ESTADOS = ("9", "6", "5", "4", "2", "1", "0", "3")
ESTADOS_ACUMULADO = (26, 56, 76, 90, 94, 97, 99, 100)

NOMBRES = (
    "María", "Rosa", "Ana", "Carmen", "Luz", "Julia", "Elena", "Patricia", "Gloria",
    "Silvia", "Teresa", "Norma", "Juana", "Flor", "Milagros", "Sonia", "Carlos", "José",
)
APELLIDOS = (
    "Quispe", "Flores", "Sánchez", "Rodríguez", "García", "Rojas", "Mamani", "Huamán",
    "Vásquez", "Ramos", "Torres", "Castillo", "Mendoza", "Chávez", "Díaz", "Espinoza",
)
# Nombres que ejercitan las reglas de categoría de dim_producto; 'Artículo' queda
# sin clasificar.
PRODUCTOS = (
    "Blusa", "Vestido", "Pantalón", "Polo", "Casaca", "Falda", "Sandalias", "Enterizo",
    "Labial", "Rubor", "Perfume", "Collar", "Cartera", "Reloj", "Olla", "Jarra",
    "Audífono", "Manta", "Premio", "Artículo",
)
MODELOS = ("Lima", "Cusco", "Paracas", "Máncora", "Tarma", "Ica", "Puno", "Oxapampa")
TEMAS = ("PRIMAVERA", "VERANO", "OTOÑO", "INVIERNO", "LIQUIDACION", "NAVIDAD", "MADRES")


@dataclass(frozen=True)
class Columna:
    nombre: str
    tipo: str  # DATA_TYPE en minúsculas
    tipo_completo: str  # COLUMN_TYPE, por ejemplo "enum('A','B')"
    longitud: int | None
    precision: int | None
    escala: int | None
    admite_nulos: bool
    clave: str  # PRI, UNI, MUL o vacío
    extra: str  # auto_increment, GENERATED, ...


class Contexto:
    """Volúmenes y catálogos que comparten los generadores de todas las tablas."""

    def __init__(self, factor: float, semilla: int, hoy: date | None = None):
        self.semilla = semilla
        # Ayer, para que ningún pedido quede con fecha futura por la zona horaria.
        self.hoy = (hoy or date.today() - timedelta(days=1)).toordinal()
        self.primer_dia = PRIMER_DIA.toordinal()
        self.n = {tabla: max(1, round(filas * factor)) for tabla, filas in FILAS_BASE.items()}
        n = self.n
        n["persona"] = max(n["persona"], 3)

        # persona: primero las coordinadoras (nivel 5), luego las líderes (3) y
        # después las asesoras (2) mezcladas con otros niveles.
        self.n_coordinadoras = max(1, n["persona"] * 13 // FILAS_BASE["persona"])
        self.n_lideres = max(1, n["persona"] // 100)

        # Algunas variantes son de productos que ya no están en el catálogo.
        self.productos_stock = n["contenido"] + n["contenido"] // 10
        self.variantes = n["stockcontrol"] + n["stockcontrol"] // 20

        # Claves compuestas: no puede haber más filas que combinaciones.
        n["seccioncontenido"] = min(n["seccioncontenido"], max(1, n["contenido"] // 2))
        n["contenidoprenda"] = min(n["contenidoprenda"], n["stockcontrol"] * n["campana"])

        with open(TRANSFORMACION / "ref_ubigeo.csv", encoding="utf-8") as archivo:
            self.ubigeos = [linea.split(",", 1)[0] for linea in archivo][1:]
        # Las secciones del catálogo que dim_producto.sql traduce a una categoría.
        sql = (TRANSFORMACION / "dim_producto.sql").read_text(encoding="utf-8")
        self.secciones = re.findall(r"'(\d{20})'", sql)

    def inicio_campana(self, campana: int) -> int:
        """Día (ordinal) en que empieza una campaña; se reparten hasta hoy."""
        dias = self.hoy - self.primer_dia - 30
        return self.primer_dia + (campana - 1) * dias // self.n["campana"]

    def variante(self, indice: int) -> tuple[int, str, str]:
        """Producto, color y talla de una variante. Cada índice da una terna distinta."""
        producto = indice % self.productos_stock + 1
        vuelta = indice // self.productos_stock
        combinacion = (vuelta * 7 + producto * 13) % (N_COLORES * N_TALLAS)
        return producto, str(combinacion % N_COLORES + 1), str(combinacion // N_COLORES + 1)


@lru_cache(maxsize=None)
def iso(ordinal: int) -> str:
    return date.fromordinal(ordinal).isoformat()


def fecha(rng, desde: int, hasta: int) -> str:
    return iso(rng.randint(desde, hasta))


def fecha_hora(rng, ordinal: int) -> str:
    segundo = rng.randrange(86400)
    return f"{iso(ordinal)} {segundo // 3600:02d}:{segundo // 60 % 60:02d}:{segundo % 60:02d}"


def soles(centimos: int) -> Decimal:
    return Decimal(centimos).scaleb(-2)


# --- Generadores: una función por tabla. Cada una entrega diccionarios con las
# --- columnas que tienen regla; las demás las rellena filas_para_insertar.


def gen_persona(ctx, rng):
    for i in range(1, ctx.n["persona"] + 1):
        if i <= ctx.n_coordinadoras:
            nivel = "5"
        elif i <= ctx.n_coordinadoras + ctx.n_lideres:
            nivel = "3"
        else:
            nivel = "2" if rng.random() < 0.97 else "1"
        tiene_lider = nivel == "2" and rng.random() < 0.9
        yield {
            "ccodpersona": i,
            "cnompersona": f"{rng.choice(NOMBRES)} {rng.choice(APELLIDOS)} {rng.choice(APELLIDOS)}",
            "cemapersona": f"persona{i}@ejemplo.test",
            "cpaspersona": f"{rng.getrandbits(128):032x}",
            "cnivpersona": nivel,
            "cestpersona": "1" if rng.random() < 0.8 else "0",
            "csexpersona": rng.choices("FM12", cum_weights=(95, 99, 99.5, 100))[0],
            "cdnipersona": f"{rng.randrange(10**8):08d}",
            "dnacpersona": FECHA_CERO if rng.random() < 0.03
            else fecha(rng, date(1960, 1, 1).toordinal(), date(2005, 12, 31).toordinal()),
            "ccodubigeo": rng.choice(ctx.ubigeos) if rng.random() < 0.999 else "",
            "nmovil": 900000000 + rng.randrange(10**8),
            "nsalfavor": 0,
            "ccodrelacion": ctx.n_coordinadoras + rng.randint(1, ctx.n_lideres) if tiene_lider else 0,
            "ccodrelacion2": 0,
            # Un 2% no tiene una coordinadora válida, como en el origen.
            "ccodasesor": rng.randint(1, ctx.n_coordinadoras) if rng.random() < 0.98 else 0,
            "dfecpersona": fecha(rng, ctx.primer_dia, ctx.hoy),
            "dfecmodifica": fecha_hora(rng, rng.randint(ctx.primer_dia, ctx.hoy)),
        }


def gen_contenido(ctx, rng):
    for i in range(1, ctx.n["contenido"] + 1):
        nombre = f"{rng.choice(PRODUCTOS)} {rng.choice(MODELOS)} {i}"
        precio = rng.randrange(1990, 29990, 100)
        yield {
            "ccodcontenido": i,
            "ccodmodulo": rng.randint(1, 3),
            "cnomcontenido": nombre,
            "camicontenido": nombre.lower().replace(" ", "-"),
            "cestcontenido": "1" if rng.random() < 0.9 else "0",
            "ccodinterno": 10000 + i,
            "nprecompra": soles(precio // 2),
            "npreproducto": soles(precio),
            "npremayor": soles(precio * 8 // 10),
            "dfeccontenido": fecha(rng, ctx.primer_dia, ctx.hoy),
            "dfecmodifica": fecha_hora(rng, rng.randint(ctx.primer_dia, ctx.hoy)),
        }


def gen_campana(ctx, rng):
    total = ctx.n["campana"]
    for i in range(1, total + 1):
        inicio = ctx.inicio_campana(i)
        yield {
            "ccodcampana": i,
            "cnomcampana": f"{iso(inicio)[:4]} C{i % 18 + 1:02d} {rng.choice(TEMAS)} {i}",
            "ctipcampana": rng.choice("123"),
            "cestcampana": "1" if i > total - 2 else "0",
            "dfecinicio": iso(inicio),
            "dfecfinal": iso(inicio + rng.randint(20, 34)),
            "cordcampana": i % 44,
            "dfecmodifica": fecha_hora(rng, inicio),
        }


def gen_documento(ctx, rng):
    campanas = ctx.n["campana"]
    personas = ctx.n["persona"]
    for i in range(1, ctx.n["documento"] + 1):
        campana = rng.randint(1, campanas)
        pedido = min(ctx.inicio_campana(campana) + rng.randrange(25), ctx.hoy)
        estado = rng.choices(ESTADOS, cum_weights=ESTADOS_ACUMULADO)[0]
        monto = rng.randrange(3000, 90000)
        # Sin comisión es una venta directa; con comisión, por catálogo.
        comision = 0 if rng.random() < 0.12 else monto * rng.choice((20, 25, 30)) // 100
        envio = rng.choice((0, 0, 800, 1000, 1200, 1500))
        pago = iso(min(pedido + rng.randrange(10), ctx.hoy)) if estado in "23456" else FECHA_CERO
        facturado = pago if estado in "456" else FECHA_CERO
        yield {
            "ccodpedido": i,
            "ccodcampana": campana,
            # Cualquier persona que no sea coordinadora: casi todas son vendedoras.
            "ccodcliente": rng.randint(ctx.n_coordinadoras + 1, personas),
            "ccodlider": ctx.n_coordinadoras + rng.randint(1, ctx.n_lideres),
            "cestpedido": estado,
            "dfecpedido": iso(pedido),
            "nmonpedido": soles(monto),
            "nmoncomision": soles(comision),
            "nmonenvio": soles(envio),
            "nmonpago": soles(monto - comision + envio),
            "nporpago": 0,
            "nmondevuelto": 0,
            "nsalpago": 0,
            "ctipenvio": rng.choice("1234"),
            "dfecpago": pago,
            "ccodpago": rng.randint(1, 9),
            "dfecconfirma": pago,
            "dfecfactura": facturado,
            "dfecentrega": facturado if estado == "6" else FECHA_CERO,
            "dfecdevolucion": None,
            "cestcredito": "0",
            "dfecncredito": FECHA_CERO,
            "ccodnota": 0,
            "dfecanulacion": iso(pedido) if estado == "9" else FECHA_CERO,
            "dfecmodifica": fecha_hora(rng, pedido),
        }


def gen_documentodetalle(ctx, rng):
    pedidos = ctx.n["documento"]
    productos = ctx.n["contenido"]
    for i in range(1, ctx.n["documentodetalle"] + 1):
        cantidad = rng.choices((1, 2, 3), cum_weights=(80, 95, 100))[0]
        precio = rng.randrange(1990, 29990, 100)
        # El 10% del detalle apunta a productos que ya no están en el catálogo.
        producto = rng.randint(1, productos)
        if rng.random() < 0.1:
            producto += productos
        yield {
            "idpedido": i,
            "ccodpedido": rng.randint(1, pedidos),
            "ccodcontenido": producto,
            "ccodcolor": rng.randint(1, N_COLORES),
            "ccodtalla": rng.randint(1, N_TALLAS),
            "ccategoria": "1",
            "ncantidad": cantidad,
            "nprecio": soles(precio),
            "nprepromo": 0,
            "nimporte": soles(precio * cantidad),
            "wstotal": 0,
            "dfecmodifica": fecha_hora(rng, rng.randint(ctx.primer_dia, ctx.hoy)),
            "estado": "1",
        }


def gen_stockcontrol(ctx, rng):
    for i in range(1, ctx.n["stockcontrol"] + 1):
        producto, color, talla = ctx.variante(i - 1)
        stock = rng.randrange(120)
        yield {
            "ccodstock": i,
            "ccodcontenido": producto,
            "ccodcolor": color,
            "ccodtalla": talla,
            "nstock": stock,
            "nstockrete": min(stock, rng.choice((0, 0, 0, 1, 2))),
            "nstockmin": rng.choice((0, 0, 5, 10)),
            "dfecmodifica": fecha_hora(rng, rng.randint(ctx.primer_dia, ctx.hoy)),
        }


def gen_stocknotas(ctx, rng):
    pedidos = ctx.n["documento"]
    personas = ctx.n["persona"]
    for i in range(1, ctx.n["stocknotas"] + 1):
        salida = rng.random() < 0.85
        dia = rng.randint(ctx.primer_dia, ctx.hoy)
        yield {
            "ccodnota": i,
            "ctipnota": "S" if salida else "E",
            # El concepto 9 no está en el catálogo de parámetros.
            "cconnota": rng.choices("123459", cum_weights=(70, 80, 88, 94, 99, 100))[0],
            "dfecnota": iso(dia),
            "nmonnota": 0,
            "ccodpersona": rng.randint(1, personas),
            # Solo los despachos vienen de un pedido.
            "ccodpedido": rng.randint(1, pedidos) if salida and rng.random() < 0.6 else 0,
            "cestnota": "1",
            "dfecmodifica": fecha_hora(rng, dia),
        }


def gen_stockmovi(ctx, rng):
    notas = ctx.n["stocknotas"]
    for i in range(1, ctx.n["stockmovi"] + 1):
        # Incluye variantes que ya no están en el control de stock.
        producto, color, talla = ctx.variante(rng.randrange(ctx.variantes))
        yield {
            "ccodmovi": i,
            "ccodnota": rng.randint(1, notas),
            "ccodcontenido": producto,
            "ccodcolor": color,
            "ccodtalla": talla,
            "ncantidad": rng.randint(1, 20),
            "nprecio": 0,
            "nstock": rng.randrange(200),
            "dfecmodifica": fecha_hora(rng, rng.randint(ctx.primer_dia, ctx.hoy)),
            "estado": "1",
        }


def gen_contenidoprenda(ctx, rng):
    variantes = ctx.n["stockcontrol"]
    campanas = ctx.n["campana"]
    for i in range(ctx.n["contenidoprenda"]):
        stock = i % variantes + 1
        yield {
            "ccodstock": stock,
            "ccodcampana": (i // variantes + stock) % campanas + 1,
            "npagpublica": rng.randrange(270),
            "dfecmodifica": fecha_hora(rng, rng.randint(ctx.primer_dia, ctx.hoy)),
            "cestado": "1",
        }


def gen_campanarangos(ctx, rng):
    campanas = ctx.n["campana"]
    for i in range(ctx.n["campanarangos"]):
        tramo = i // campanas
        yield {
            "idrango": i + 1,
            "cnivrango": "1",
            "ccodcampana": i % campanas + 1,
            "nmontoini": soles(tramo * 20000),
            "nmontofin": soles(tramo * 20000 + 19999),
            "nporcentaje": min(20 + 5 * tramo, 40),
        }


def gen_sventas(ctx, rng):
    for i in range(1, ctx.n["sventas"] + 1):
        total = rng.randrange(3000, 90000)
        base = round(total / 1.18)
        yield {
            "ccodventas": i,
            "ctipdoc": rng.choice(("01", "03", "07")),
            "cserdoc": "B001",
            "cnumdoc": f"{i:08d}",
            "curldocumento": f"https://ejemplo.test/doc/{i}.pdf",
            "cestdoc": "1",
            "nmonventa": soles(base),
            "nmonigv": soles(total - base),
            "nmontotal": soles(total),
            "ccodcliente": rng.randint(1, ctx.n["persona"]),
            "ccodpedido": rng.randint(1, ctx.n["documento"]),
            "dfecventa": fecha(rng, ctx.primer_dia, ctx.hoy),
        }


def gen_personasaldos(ctx, rng):
    for i in range(1, ctx.n["personasaldos"] + 1):
        yield {
            "ccodsaldo": i,
            "ccodpersona": rng.randint(1, ctx.n["persona"]),
            "dfecsaldo": fecha(rng, ctx.primer_dia, ctx.hoy),
            "nmonsaldo": soles(rng.randrange(100, 50000)),
            "ccodoperacion": rng.choice("1234"),
            "ccodpedido": rng.randint(1, ctx.n["documento"]) if rng.random() < 0.05 else None,
            "cperrelacion": None,
            "cdessaldo": f"Saldo de prueba {i}",
        }


def gen_documentofile(ctx, rng):
    for i in range(1, ctx.n["documentofile"] + 1):
        yield {
            "ccodfile": i,
            "ccodpedido": rng.randint(1, ctx.n["documento"]),
            "cnomfile": f"comprobante_{i}.jpg",
        }


def gen_seccion(ctx, rng):
    for i, codigo in enumerate(ctx.secciones, start=1):
        dia = rng.randint(ctx.primer_dia, ctx.hoy)
        yield {
            "ccodseccion": codigo,
            "ccodmodulo": 1,
            "cnomseccion": f"Sección {i}",
            "camiseccion": f"seccion-{i}",
            "cestseccion": "1",
            # Las subsecciones (como Sandalias dentro de Calzado) son de nivel 2.
            "cnivseccion": "1" if codigo.endswith("0" * 8) else "2",
            "dfecseccion": iso(dia),
            "dfecmodifica": fecha_hora(rng, dia),
        }


def gen_seccioncontenido(ctx, rng):
    # Menos de la mitad de los productos tiene sección: se usan los impares.
    for i in range(1, ctx.n["seccioncontenido"] + 1):
        yield {
            "ccodseccion": rng.choice(ctx.secciones),
            "ccodcontenido": 2 * i - 1,
        }


def gen_webparametros(ctx, rng):
    colores = [color + tono for tono in TONOS for color in COLORES]
    grupos = (
        ("0015", "Almacen Conceptos Entradas", enumerate(CONCEPTOS_ENTRADA, start=1)),
        ("0016", "Almacen Conceptos Salidas", enumerate(CONCEPTOS_SALIDA, start=1)),
        ("0027", "Estados del Pedido", ESTADOS_PEDIDO),
        ("0028", "TALLAS", enumerate(TALLAS, start=1)),
        ("0029", "COLORES", enumerate(colores, start=1)),
    )
    for grupo, titulo, valores in grupos:
        # El tipo 0 es el título del grupo; el tipo 1, sus valores.
        filas = [("0", "", titulo)] + [("1", str(valor), nombre) for valor, nombre in valores]
        for tipo, valor, nombre in filas:
            yield {
                "ccodparametro": grupo,
                "ctipparametro": tipo,
                "cvalparametro": valor,
                "cestparametro": "1",
                "cnombrees": nombre,
                "cadmparametro": "0",
            }


def gen_webmodulos(ctx, rng):
    for i, nombre in enumerate(("Contenidos", "Tienda", "Catálogo"), start=1):
        yield {"ccodmodulo": i, "cnommodulo": nombre, "cestmodulo": "1"}


def gen_pagepagos(ctx, rng):
    for i in range(1, 10):
        yield {
            "ccodpagos": i,
            "cnompagos": f"Medio de pago {i}",
            "ctippago": "1" if i <= 6 else "2",
            "ncomision": 0,
            "cestpagos": "1",
        }


GENERADORES = {
    "persona": gen_persona,
    "contenido": gen_contenido,
    "campana": gen_campana,
    "documento": gen_documento,
    "documentodetalle": gen_documentodetalle,
    "stockcontrol": gen_stockcontrol,
    "stockmovi": gen_stockmovi,
    "stocknotas": gen_stocknotas,
    "contenidoprenda": gen_contenidoprenda,
    "campanarangos": gen_campanarangos,
    "sventas": gen_sventas,
    "personasaldos": gen_personasaldos,
    "webparametros": gen_webparametros,
    "webmodulos": gen_webmodulos,
    "pagepagos": gen_pagepagos,
    "seccion": gen_seccion,
    "seccioncontenido": gen_seccioncontenido,
    "documentofile": gen_documentofile,
}
TABLAS = tuple(GENERADORES)


# --- Adaptación de los valores al esquema real ---


def primera_opcion(columna: Columna) -> str:
    """Primer valor permitido de una columna enum o set."""
    opciones = re.findall(r"'((?:[^']|'')*)'", columna.tipo_completo)
    return opciones[0].replace("''", "'") if opciones else ""


def vacio(columna: Columna):
    """Valor "sin dato" de una columna que no admite NULL."""
    if columna.tipo in ENTEROS or columna.tipo in DECIMALES:
        return 0
    if columna.tipo == "date":
        return FECHA_CERO
    if columna.tipo in {"datetime", "timestamp"}:
        return FECHA_CERO + " 00:00:00"
    if columna.tipo == "time":
        return "00:00:00"
    if columna.tipo in {"enum", "set"}:
        return primera_opcion(columna)
    return ""


def adaptar(valor, columna: Columna):
    """Convierte el valor de una regla al tipo que tiene la columna en la base."""
    if valor is None:
        return None if columna.admite_nulos else vacio(columna)
    if columna.tipo in ENTEROS:
        return int(valor or 0)
    if columna.tipo in DECIMALES:
        return Decimal(valor or 0) if isinstance(valor, str) else valor
    if columna.tipo in TEXTOS:
        texto = str(valor)
        return texto[: columna.longitud] if columna.longitud else texto
    if columna.tipo == "date":
        return str(valor)[:10]
    return valor


def relleno(columna: Columna):
    """Función que da el valor genérico de una columna sin regla en la fila i."""
    tipo = columna.tipo
    if columna.clave in {"PRI", "UNI"}:
        # Las columnas únicas no pueden repetir valor.
        return (lambda i: i) if tipo in ENTEROS else (lambda i: str(i))
    if tipo == "year":
        return lambda i: 2020 + i % 5
    if tipo in ENTEROS:
        return lambda i: i % 2
    if tipo in DECIMALES:
        return lambda i: i % 10
    if tipo in TEXTOS:
        largo = columna.longitud or 20
        valores = [f"{columna.nombre[:10]} {k}"[:largo] if largo > 2 else str(k % 10)[:largo]
                   for k in range(50)]
        return lambda i: valores[i % 50]
    if tipo == "date":
        return lambda i: iso(PRIMER_DIA.toordinal() + i % 3000)
    if tipo in {"datetime", "timestamp"}:
        return lambda i: iso(PRIMER_DIA.toordinal() + i % 3000) + " 12:00:00"
    if tipo == "time":
        return lambda i: "12:00:00"
    if tipo in {"enum", "set"}:
        opcion = primera_opcion(columna)
        return lambda i: opcion
    if tipo == "json":
        return lambda i: "{}"
    return lambda i: b""  # binary, varbinary y blobs


def columnas_insertables(columnas: list[Columna], con_regla: set[str]) -> list[Columna]:
    """Columnas que lleva el INSERT: todas menos las que calcula la base."""
    insertables = []
    for columna in columnas:
        extra = columna.extra.lower()
        if "generated" in extra or "virtual" in extra or "stored" in extra:
            continue
        if "auto_increment" in extra and columna.nombre not in con_regla:
            continue
        insertables.append(columna)
    return insertables


def filas_para_insertar(tabla: str, columnas: list[Columna], ctx: Contexto):
    """Devuelve las columnas del INSERT y un iterador con las filas ya adaptadas."""
    rng = random.Random(f"{ctx.semilla}-{tabla}")
    generador = GENERADORES[tabla](ctx, rng)
    primera = next(generador)
    existentes = {columna.nombre for columna in columnas}
    sobrantes = sorted(set(primera) - existentes)
    if sobrantes:
        print(f"  aviso: {tabla} no tiene las columnas {', '.join(sobrantes)}; se omiten")
    insertables = columnas_insertables(columnas, set(primera))
    plan = [
        (columna, columna.nombre in primera, None if columna.nombre in primera else relleno(columna))
        for columna in insertables
    ]

    def filas():
        fila = primera
        i = 0
        while fila is not None:
            i += 1
            try:
                yield tuple(
                    adaptar(fila[columna.nombre], columna) if con_regla else genera(i)
                    for columna, con_regla, genera in plan
                )
            except (ValueError, ArithmeticError) as error:
                raise ValueError(
                    f"{tabla}: un valor no encaja en el tipo de su columna ({error}). Fila: {fila}"
                ) from error
            fila = next(generador, None)

    return insertables, filas()


# --- Acceso a la base ---


def conectar():
    import pymysql

    return pymysql.connect(
        host=os.environ["MYSQL_HOST"],
        user=os.environ["MYSQL_USER"],
        password=os.environ["MYSQL_PASSWORD"],
        database=os.environ["MYSQL_DATABASE"],
        port=int(os.environ["MYSQL_PORT"]),
        charset="utf8mb4",
        autocommit=False,
    )


def leer_columnas(conexion, tabla: str) -> list[Columna]:
    with conexion.cursor() as cursor:
        cursor.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, CHARACTER_MAXIMUM_LENGTH,
                   NUMERIC_PRECISION, NUMERIC_SCALE, IS_NULLABLE, COLUMN_KEY, EXTRA
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (tabla,),
        )
        filas = cursor.fetchall()
    if not filas:
        raise SystemExit(
            f"La tabla {tabla} no existe en la base. Carga primero el esquema del origen "
            "(mysqldump --no-data)."
        )
    return [
        Columna(nombre, tipo.lower(), tipo_completo, longitud, precision, escala,
                nulos == "YES", clave or "", extra or "")
        for nombre, tipo, tipo_completo, longitud, precision, escala, nulos, clave, extra in filas
    ]


def nombre_sql(identificador: str) -> str:
    return "`" + identificador.replace("`", "``") + "`"


def cargar_tabla(conexion, tabla: str, columnas: list[Columna], ctx: Contexto, lote: int) -> int:
    insertables, filas = filas_para_insertar(tabla, columnas, ctx)
    nombres = ", ".join(nombre_sql(columna.nombre) for columna in insertables)
    marcadores = ", ".join(["%s"] * len(insertables))
    sql = f"INSERT INTO {nombre_sql(tabla)} ({nombres}) VALUES ({marcadores})"
    total = 0
    pendientes = []
    with conexion.cursor() as cursor:
        for fila in filas:
            pendientes.append(fila)
            if len(pendientes) == lote:
                cursor.executemany(sql, pendientes)
                conexion.commit()
                total += len(pendientes)
                pendientes = []
        if pendientes:
            cursor.executemany(sql, pendientes)
            conexion.commit()
            total += len(pendientes)
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="Genera datos sintéticos para la prueba de volumen.")
    parser.add_argument("--factor", type=float, default=1.0,
                        help="multiplicador del volumen del origen (por defecto 1)")
    parser.add_argument("--semilla", type=int, default=42,
                        help="semilla: la misma semilla y factor dan los mismos datos")
    parser.add_argument("--lote", type=int, default=5000, help="filas por INSERT")
    parser.add_argument("--vaciar", action="store_true",
                        help="vacía las tablas (TRUNCATE) antes de generar")
    parser.add_argument("--host-remoto", action="store_true",
                        help="permite escribir en un servidor que no es local")
    args = parser.parse_args()

    faltantes = [variable for variable in VARIABLES if not os.environ.get(variable)]
    if faltantes:
        raise SystemExit(f"Faltan variables de entorno: {', '.join(faltantes)}")
    if args.factor <= 0:
        raise SystemExit("--factor debe ser mayor que cero")
    host = os.environ["MYSQL_HOST"]
    # El script escribe y puede vaciar tablas: nunca debe apuntar al origen real.
    if host not in HOSTS_LOCALES and not args.host_remoto:
        raise SystemExit(
            f"{host} no es un servidor local. Si es la instancia de prueba, repite con --host-remoto."
        )

    ctx = Contexto(args.factor, args.semilla)
    conexion = conectar()
    try:
        esquemas = {tabla: leer_columnas(conexion, tabla) for tabla in TABLAS}
        with conexion.cursor() as cursor:
            # Modo estricto sin NO_ZERO_DATE: admite '0000-00-00', como el origen, y
            # falla si un valor no cabe en su columna en lugar de recortarlo.
            cursor.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES'")
            cursor.execute("SET SESSION time_zone = '+00:00'")
            cursor.execute("SET SESSION foreign_key_checks = 0")
            con_datos = []
            for tabla in TABLAS:
                cursor.execute(f"SELECT 1 FROM {nombre_sql(tabla)} LIMIT 1")
                if cursor.fetchone():
                    con_datos.append(tabla)
            if con_datos and not args.vaciar:
                raise SystemExit(
                    f"Estas tablas ya tienen datos: {', '.join(con_datos)}. "
                    "Usa --vaciar para reemplazarlos."
                )
            for tabla in con_datos:
                cursor.execute(f"TRUNCATE TABLE {nombre_sql(tabla)}")

        total = 0
        for tabla in TABLAS:
            inicio = time.monotonic()
            filas = cargar_tabla(conexion, tabla, esquemas[tabla], ctx, args.lote)
            total += filas
            print(f"{tabla}: {filas:,} filas en {time.monotonic() - inicio:.1f} s", flush=True)
        print(f"Total: {total:,} filas (factor {args.factor:g}, semilla {args.semilla})")
    finally:
        conexion.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
