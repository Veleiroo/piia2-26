"""Lectura unificada de pilas y preparación del volumen para Cellpose-SAM en 3D.

Las exportaciones del lote G10 son RGB con anotaciones y se leen con
`datos.entrada`; las del lote nuevo son monocromas (o solo overlay) y se leen
con `microsam.entrada.describir`. Ambas acaban en el mismo volumen Z/Y/X con
su calibración, exclusión y procedencia.
"""

from dataclasses import dataclass, field
from pathlib import Path
import argparse
import math
import sys

import numpy as np
import tifffile

from ..configuracion import DATOS
from ..datos.archivos import huella
from ..datos.entrada import leer_metadatos, leer_plano_dapi, listar_planos, validar_cabeceras
from ..datos.preprocesado import mascara_exclusion, proponer_exclusion
from ..microsam.entrada import describir, nombre_pila

PERCENTILES = (1.0, 99.8)

# Serie y condición de cada carpeta; la salida reproduce la organización de output/datos.
SERIES = {
    "control raw": ("7-um", "controles"), "control 2 raw": ("7-um", "controles"),
    "control 3 raw": ("7-um", "controles"), "8 um surcos raw": ("7-um", "surcos"),
    "8 um surcos raw 2": ("7-um", "surcos"),
    "control 1": ("10-um", "controles"), "control 2": ("10-um", "controles"),
    "control 3": ("10-um", "controles"), "canales g10": ("10-um", "surcos"),
    "canales g10 2": ("10-um", "surcos"), "canales g10 3": ("10-um", "surcos"),
    "control 30 um HDF": ("30-um", "controles"), "control 30 um HDF 2": ("30-um", "controles"),
    "30 um HDF": ("30-um", "surcos"), "30 um HDF 2": ("30-um", "surcos"),
}


@dataclass
class PilaLeida:
    """Señal nativa de una pila, sin normalizar ni reducir."""
    carpeta: Path
    volumen: np.ndarray                 # uint8 Z/Y/X
    exclusion: np.ndarray               # bool Y/X, True = píxel sin señal utilizable
    espaciado_um_zyx: tuple[float, float, float]
    formato: str                        # "rgb_anotado", "ch00" o "azul-overlay"
    archivos: list[Path] = field(default_factory=list)
    roi_excluida: tuple[int, int, int, int] | None = None


@dataclass
class VolumenPreparado:
    """Entrada lista para el modelo: float32 en [0, 1] y calibración de trabajo."""
    senal: np.ndarray
    exclusion: np.ndarray
    espaciado_um_zyx: tuple[float, float, float]
    procedencia: dict


def destino_por_defecto(carpeta: Path, salidas: Path) -> Path:
    """Ruta `output/datos/<serie>/<grupo>/<pila>` usada por las campañas anteriores."""
    serie, grupo = SERIES.get(carpeta.name, ("sin-serie", "sin-grupo"))
    nombre = nombre_pila(carpeta).lower().replace(" ", "-")
    return salidas / "datos" / serie / grupo / nombre


def resolucion_trabajo(paso_xy_um: float) -> float:
    """Resolución XY de trabajo acordada en el ADR según el objetivo de la serie."""
    if paso_xy_um < 0.09:      # 63x con zoom 2: G10 y controles 1-3
        return 0.126
    if paso_xy_um < 0.2:       # 63x con zoom 1: serie RAW
        return 0.25
    return paso_xy_um          # 20x: serie HDF a resolución nativa


def _formato(carpeta: Path) -> str:
    ch00 = sorted(carpeta.glob("*_ch00*.tif"))
    if not ch00:
        if any(carpeta.glob("*_overlay.tif")):
            return "azul-overlay"
        raise ValueError(f"{carpeta.name}: no hay planos ch00 ni overlays.")
    with tifffile.TiffFile(ch00[0]) as tif:
        return "rgb_anotado" if tif.pages[0].ndim == 3 else "ch00"


def leer_pila(carpeta: Path) -> PilaLeida:
    """Leer cualquier carpeta de `data/` sin modificar los originales."""
    carpeta = Path(carpeta)
    formato = _formato(carpeta)
    if formato == "rgb_anotado":
        metadatos = leer_metadatos(carpeta)
        nz, ny, nx = metadatos["shape_zyx"]
        planos = listar_planos(carpeta, metadatos["channel"], nz)
        validar_cabeceras(planos, (ny, nx))
        roi = proponer_exclusion(planos, (ny, nx))
        exclusion = mascara_exclusion((ny, nx), roi, 1)
        volumen = np.empty((nz, ny, nx), dtype=np.uint8)
        for z, ruta in planos:
            volumen[z], _ = leer_plano_dapi(ruta)
        esp = metadatos["spacing_um"]
        espaciado = (esp["Z"], esp["Y"], esp["X"])
        archivos = [metadatos["numeric_xml"], metadatos["properties_xml"], *(p for _, p in planos)]
    else:
        descripcion, planos = describir(carpeta, formato)
        ny, nx = descripcion["forma_zyx"][1:]
        roi = proponer_exclusion(planos, (ny, nx)) if formato == "azul-overlay" else None
        exclusion = mascara_exclusion((ny, nx), roi, 1)
        volumen = np.empty(descripcion["forma_zyx"], dtype=np.uint8)
        for z, ruta in planos:
            imagen = tifffile.imread(ruta)
            volumen[z] = imagen[..., 2] if formato == "azul-overlay" else imagen
        espaciado = tuple(float(v) for v in descripcion["espaciado_um_zyx"])
        archivos = [*descripcion["xmls"], *(p for _, p in planos)]
    volumen[:, exclusion] = 0
    if not volumen.any():
        raise ValueError(f"{carpeta.name}: la señal está vacía tras la exclusión.")
    return PilaLeida(carpeta, volumen, exclusion, espaciado, formato, archivos,
                     tuple(int(v) for v in roi) if roi is not None else None)


def reducir_xy(volumen: np.ndarray, exclusion: np.ndarray, factor: int) -> tuple[np.ndarray, np.ndarray]:
    """Media por bloques factor × factor; un bloque con algún píxel excluido queda excluido.

    Se recortan los últimos píxeles que no completan un bloque para no inventar señal.
    """
    if factor < 1:
        raise ValueError("El factor de reducción debe ser >= 1.")
    nz, ny, nx = volumen.shape
    my, mx = ny // factor, nx // factor
    if my == 0 or mx == 0:
        raise ValueError("La reducción deja la imagen vacía.")
    excl = exclusion[:my * factor, :mx * factor].reshape(my, factor, mx, factor).any(axis=(1, 3))
    salida = np.empty((nz, my, mx), dtype=np.float32)
    for z in range(nz):   # plano a plano para no duplicar en memoria las pilas grandes
        plano = volumen[z, :my * factor, :mx * factor].astype(np.float32)
        salida[z] = plano.reshape(my, factor, mx, factor).mean(axis=(1, 3))
    salida[:, excl] = 0
    return salida, excl


def preparar_volumen(pila: PilaLeida, resolucion_xy_um: float | None = None,
                     percentiles: tuple[float, float] = PERCENTILES) -> VolumenPreparado:
    """Reducir XY a la resolución de trabajo y normalizar con un contraste común a toda la pila."""
    dz, dy, dx = pila.espaciado_um_zyx
    if not math.isclose(dy, dx, rel_tol=1e-3):
        raise ValueError(f"Píxeles no cuadrados ({dy} × {dx} µm); no contemplado.")
    objetivo = resolucion_trabajo(dx) if resolucion_xy_um is None else resolucion_xy_um
    factor = max(1, round(objetivo / dx))
    senal, exclusion = reducir_xy(pila.volumen, pila.exclusion, factor)
    validos = senal[:, ~exclusion]
    inferior, superior = (float(v) for v in np.percentile(validos, percentiles))
    if not superior > inferior:
        raise ValueError(f"{pila.carpeta.name}: rango de intensidad nulo; revisa canal y exclusión.")
    np.subtract(senal, inferior, out=senal)
    np.divide(senal, superior - inferior, out=senal)
    np.clip(senal, 0, 1, out=senal)
    senal[:, exclusion] = 0
    espaciado = (dz, dy * factor, dx * factor)
    procedencia = {
        "pila": nombre_pila(pila.carpeta), "carpeta": pila.carpeta.name, "formato": pila.formato,
        "forma_nativa_zyx": list(pila.volumen.shape), "espaciado_nativo_um_zyx": list(pila.espaciado_um_zyx),
        "factor_xy": factor, "forma_trabajo_zyx": list(senal.shape), "espaciado_trabajo_um_zyx": list(espaciado),
        "recorte_borde_px_yx": [pila.volumen.shape[1] - senal.shape[1] * factor,
                                pila.volumen.shape[2] - senal.shape[2] * factor],
        "contraste": {"percentiles": list(percentiles), "limites_uint8": [inferior, superior],
                      "ambito": "vóxeles válidos de toda la pila tras reducir"},
        "roi_excluida_px_nativos_y0y1x0x1": pila.roi_excluida,
    }
    return VolumenPreparado(senal, exclusion, espaciado, procedencia)


def huellas_originales(pila: PilaLeida) -> dict:
    return {str(p.relative_to(pila.carpeta)): huella(p) for p in pila.archivos}


def comprobar(datos: Path = DATOS) -> int:
    """Leer y preparar todas las carpetas, informando de las que no son compatibles."""
    fallos = 0
    for carpeta in sorted(p for p in datos.iterdir() if p.is_dir()):
        try:
            pila = leer_pila(carpeta)
            preparado = preparar_volumen(pila)
            p = preparado.procedencia
            print(f"{carpeta.name:22s} {pila.formato:12s} nativa {p['forma_nativa_zyx']} "
                  f"trabajo {p['forma_trabajo_zyx']} µm {[round(v, 3) for v in p['espaciado_trabajo_um_zyx']]} "
                  f"contraste {[round(v, 1) for v in p['contraste']['limites_uint8']]}", flush=True)
            del pila, preparado
        except (ValueError, OSError) as error:
            fallos += 1
            print(f"{carpeta.name:22s} NO COMPATIBLE: {error}", flush=True)
    return 1 if fallos else 0


def principal(argumentos: list[str] | None = None) -> int:
    interfaz = argparse.ArgumentParser(description="Segmentación 3D de núcleos con Cellpose-SAM.")
    interfaz.add_argument("--datos", type=Path, default=DATOS)
    interfaz.add_argument("--comprobar", action="store_true",
                          help="Leer y preparar todas las pilas sin segmentar.")
    opciones = interfaz.parse_args(argumentos)
    if opciones.comprobar:
        return comprobar(opciones.datos)
    interfaz.error("Indica una acción (por ahora: --comprobar).")
    return 2


if __name__ == "__main__":
    sys.exit(principal())
