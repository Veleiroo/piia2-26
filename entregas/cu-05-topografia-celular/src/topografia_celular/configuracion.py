"""Configuración compartida por la interfaz y el procesamiento."""

from dataclasses import dataclass
from pathlib import Path


PROYECTO = Path(__file__).resolve().parents[2]
DATOS = PROYECTO / "data"
SALIDAS = PROYECTO / "output"
TEMPORALES = PROYECTO / "tmp"
CACHE_MODELOS = TEMPORALES / "modelos" / "cellpose"

ROI = tuple[int, int, int, int]


def segmentacion_conservada(salidas: Path, ruta: Path) -> Path:
    """Localizar un resultado anterior aunque se haya movido a descartados."""
    ruta = ruta.absolute()
    salidas = salidas.absolute()
    if not ruta.exists() and ruta.is_relative_to(salidas / "segmentacion"):
        archivada = salidas / "descartados" / ruta.relative_to(salidas)
        if archivada.exists():
            return archivada
    return ruta


@dataclass(frozen=True)
class Configuracion:
    datos: Path = DATOS
    paso_xy: int = 2
    z_inicio: int = 0
    z_fin: int | None = None
    modelo: str = "cpsam_v2"
    diametro: float | None = None
    umbral_probabilidad: float = 1.1
    umbral_flujo: float = 0.4
    normalizacion: str = "global"
    area_minima_um2: float = 5.0
    roi: ROI | None = None
    sin_exclusion: bool = False
    permitir_cpu: bool = False
