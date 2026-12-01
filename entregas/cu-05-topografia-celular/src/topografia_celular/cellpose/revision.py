"""Comprobación de máscaras guardadas y de su procedencia antes de medir."""

from dataclasses import dataclass
import json
from pathlib import Path

import numpy as np
import tifffile

from ..datos.archivos import huella, ruta_local
from ..datos.entrada import leer_metadatos, leer_plano_dapi
from ..datos.preprocesado import mascara_exclusion


@dataclass
class ResultadoPila:
    carpeta: Path
    procedencia: dict
    etiquetas: np.ndarray
    exclusion: np.ndarray
    informe: dict


def cargar_pila(carpeta: Path, datos: Path) -> ResultadoPila:
    procedencia = json.loads((carpeta / "procedencia.json").read_text())
    if procedencia.get("estado_ejecucion") != "completada":
        raise ValueError(f"La pila no está completada: {carpeta}")
    nombre = procedencia["pila"]
    metadatos = leer_metadatos(ruta_local(datos, nombre))
    paso = procedencia["paso_xy"]
    if not isinstance(paso, int) or paso < 1:
        raise ValueError("Paso XY inválido en la procedencia.")
    for clave, clave_huella in (("xml_numerico", "sha256_xml_numerico"),
                               ("xml_propiedades", "sha256_xml_propiedades")):
        if huella(ruta_local(datos, procedencia[clave])) != procedencia[clave_huella]:
            raise ValueError(f"Ha cambiado el archivo {clave} de {nombre}.")

    forma_nativa = metadatos["shape_zyx"]
    forma_yx = tuple((n + paso - 1) // paso for n in forma_nativa[1:])
    espaciado = [metadatos["spacing_um"][eje] * (1 if eje == "Z" else paso)
                 for eje in ("Z", "Y", "X")]
    if (procedencia["forma_nativa_zyx"] != forma_nativa
            or tuple(procedencia["forma_mascara_yx"]) != forma_yx
            or not np.allclose(espaciado, procedencia["spacing_mascara_um_zyx"], rtol=1e-9, atol=0)):
        raise ValueError(f"Dimensiones o calibración incoherentes en {nombre}.")
    inicio, fin = procedencia["rango_z_exclusivo"]
    if not 0 <= inicio < fin <= forma_nativa[0]:
        raise ValueError("Rango Z fuera de la adquisición.")
    registros = procedencia["planos"]
    if [registro["z_original"] for registro in registros] != list(range(inicio, fin)):
        raise ValueError(f"Hay planos ausentes, repetidos o desordenados en {nombre}.")
    origen = [inicio * espaciado[0], 0, 0]
    if not np.allclose(origen, procedencia["origen_mascara_um_zyx"], rtol=1e-9, atol=0):
        raise ValueError(f"Origen físico incorrecto en {nombre}.")

    exclusion = tifffile.imread(ruta_local(carpeta, procedencia["archivo_zona_excluida"]))
    esperada = mascara_exclusion(tuple(forma_nativa[1:]),
                                 procedencia["roi_excluida_px_nativos_y0y1x0x1"], paso)
    if not np.array_equal(exclusion, esperada):
        raise ValueError(f"La exclusión no corresponde a la ROI nativa en {nombre}.")
    exclusion = exclusion.astype(bool)
    mascaras, conteos, huellas = [], [], {}
    for registro in registros:
        ruta = ruta_local(carpeta, registro["archivo_mascara"])
        etiquetas = tifffile.imread(ruta)
        if etiquetas.dtype != np.uint32 or etiquetas.shape != forma_yx:
            raise ValueError(f"Máscara con formato incorrecto: {ruta}")
        if etiquetas[exclusion].any():
            raise ValueError(f"La máscara incluye una zona excluida: {ruta}")
        ids, cantidades = np.unique(etiquetas[etiquetas != 0], return_counts=True)
        areas = {int(i): int(n) for i, n in zip(ids, cantidades)}
        registradas = {r["id_local_al_plano"]: r["area_px"] for r in registro["instancias"]}
        if len(ids) != registro["n_instancias"] or areas != registradas:
            raise ValueError(f"Las etiquetas no coinciden con la procedencia: {ruta}")
        if huella(ruta_local(datos, registro["archivo_entrada"])) != registro["sha256_entrada"]:
            raise ValueError(f"Ha cambiado la imagen original del plano {registro['z_original']}.")
        huellas[ruta.name] = huella(ruta)
        conteos.append(len(ids))
        mascaras.append(etiquetas)
    if len(list(carpeta.glob("mascara-z*.tif"))) != len(registros):
        raise ValueError(f"Existen máscaras no registradas en {nombre}.")

    informe = {
        "pila": nombre, "estado": "correcto", "planos": len(registros),
        "adquisicion_completa": inicio == 0 and fin == forma_nativa[0],
        "planos_sin_mascara": [r["z_original"] for r, n in zip(registros, conteos) if n == 0],
        "objetos_por_plano": conteos, "hashes_originales": "coinciden_con_procedencia",
        "huellas_mascaras": huellas,
        "limitacion_integridad": "El lote no registra mtimes anteriores; no se pueden comprobar retrospectivamente.",
    }
    return ResultadoPila(carpeta, procedencia, np.stack(mascaras), exclusion, informe)


def dibujar(resultado: ResultadoPila, etiquetas: np.ndarray, datos: Path, destino: Path) -> None:
    """Comparar señal y etiquetas en cortes físicos XY/XZ/YZ del objeto mayor."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as error:
        raise RuntimeError("Las figuras requieren el extra [revision] o las dependencias del notebook.") from error

    procedencia = resultado.procedencia
    paso = procedencia["paso_xy"]
    imagenes = []
    for registro in procedencia["planos"]:
        imagen, _ = leer_plano_dapi(ruta_local(datos, registro["archivo_entrada"]))
        imagenes.append(imagen[::paso, ::paso])
    intensidad = np.stack(imagenes).astype(float)
    intensidad[:, resultado.exclusion] = np.nan
    inferior, superior = np.nanpercentile(intensidad, (1, 99.8))
    ids, cantidades = np.unique(etiquetas[etiquetas != 0], return_counts=True)
    centro = (np.argwhere(etiquetas == ids[np.argmax(cantidades)]).mean(axis=0).astype(int)
              if len(ids) else np.array(etiquetas.shape) // 2)
    z, y, x = centro
    sz, sy, sx = procedencia["spacing_mascara_um_zyx"]
    oz, oy, ox = procedencia["origen_mascara_um_zyx"]
    nz, ny, nx = etiquetas.shape
    vistas = [
        (intensidad[z], etiquetas[z], (ox, ox + nx*sx, oy + ny*sy, oy), "XY", "X", "Y"),
        (intensidad[:, y, :], etiquetas[:, y, :], (ox, ox + nx*sx, oz + nz*sz, oz), "XZ", "X", "Z"),
        (intensidad[:, :, x], etiquetas[:, :, x], (oy, oy + ny*sy, oz + nz*sz, oz), "YZ", "Y", "Z"),
    ]
    figura, ejes = plt.subplots(2, 3, figsize=(11, 9))
    for columna, (imagen, mascara, limites, nombre, horizontal, vertical) in enumerate(vistas):
        for fila in (0, 1):
            eje = ejes[fila, columna]
            eje.imshow(imagen, cmap="gray", vmin=inferior, vmax=superior,
                       extent=limites, aspect="equal")
            if fila == 1:
                eje.imshow(np.ma.masked_equal(mascara, 0), cmap="tab20", alpha=0.45,
                           vmin=0, vmax=max(1, int(etiquetas.max())), extent=limites, aspect="equal")
            eje.set_title(f"{nombre} · {'señal' if fila == 0 else 'IDs asociados'}")
            eje.set_xlabel(f"{horizontal} (µm)")
            eje.set_ylabel(f"{vertical} (µm)")
    figura.suptitle(f"{procedencia['pila']} · propuesta automática pendiente de revisión")
    figura.tight_layout()
    figura.savefig(destino, dpi=140)
    plt.close(figura)
