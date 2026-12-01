"""Lectura unificada y preparación del volumen para la segmentación 3D."""

from pathlib import Path
import tempfile
import unittest

import numpy as np
import tifffile

from topografia_celular.cellpose.volumen import (
    destino_por_defecto, leer_pila, preparar_volumen, reducir_xy, resolucion_trabajo,
)


def escribir_xml(carpeta: Path, nz: int, ny: int, nx: int, dxy_um: float, dz_um: float) -> None:
    dimensiones = "".join(
        f'<DimensionDescription DimID="{i}" NumberOfElements="{n}" Length="{(n - 1) * d * 1e-6}" Unit="m"/>'
        for i, n, d in ((1, nx, dxy_um), (2, ny, dxy_um), (3, nz, dz_um)))
    (carpeta / "captura.xml").write_text(
        f"<Raiz>{dimensiones}<ChannelDescription ChannelTag='0'><ChannelProperty>"
        "<Key>DyeName</Key><Value>DAPI</Value></ChannelProperty></ChannelDescription></Raiz>")
    (carpeta / "captura_Properties.xml").write_text("<Raiz/>")


class PruebasLectura(unittest.TestCase):
    def setUp(self):
        temporal = tempfile.TemporaryDirectory()
        self.addCleanup(temporal.cleanup)
        self.raiz = Path(temporal.name)

    def test_rgb_anotado(self):
        """Exportación G10: RGB con el DAPI en azul y un texto blanco abajo que debe excluirse."""
        carpeta = self.raiz / "canales prueba"
        carpeta.mkdir()
        escribir_xml(carpeta, 3, 40, 30, 0.063, 0.333)
        for z in (2, 0, 1):                                   # orden de escritura desordenado
            rgb = np.zeros((40, 30, 3), dtype=np.uint8)
            rgb[5:15, 5:15, 2] = 10 * (z + 1)
            rgb[36:39, 20:28] = 255                            # anotación blanca en el margen
            tifffile.imwrite(carpeta / f"captura_z{z:02d}_ch00_SV.tif", rgb, photometric="rgb")
        pila = leer_pila(carpeta)
        self.assertEqual(pila.formato, "rgb_anotado")
        self.assertEqual([int(pila.volumen[z, 10, 10]) for z in range(3)], [10, 20, 30])
        self.assertTrue(pila.exclusion[37, 24])
        self.assertEqual(int(pila.volumen[:, pila.exclusion].max()), 0)
        np.testing.assert_allclose(pila.espaciado_um_zyx, (0.333, 0.063, 0.063), rtol=1e-6)

    def test_ch00_directo(self):
        """Exportación del lote nuevo: TIFF monocromo sin sufijo _SV y sin exclusión."""
        carpeta = self.raiz / "control prueba raw"
        carpeta.mkdir()
        escribir_xml(carpeta, 2, 8, 8, 0.126, 1.0)
        for z in range(2):
            tifffile.imwrite(carpeta / f"captura_z{z:02d}_ch00.tif", np.full((8, 8), z + 1, np.uint8))
        pila = leer_pila(carpeta)
        self.assertEqual(pila.formato, "ch00")
        self.assertFalse(pila.exclusion.any())
        np.testing.assert_allclose(pila.espaciado_um_zyx, (1.0, 0.126, 0.126), rtol=1e-6)

    def test_plano_ausente(self):
        """Un hueco en la secuencia Z se rechaza antes de segmentar."""
        carpeta = self.raiz / "incompleta"
        carpeta.mkdir()
        escribir_xml(carpeta, 3, 8, 8, 0.126, 1.0)
        for z in (0, 2):
            tifffile.imwrite(carpeta / f"captura_z{z:02d}_ch00.tif", np.ones((8, 8), np.uint8))
        with self.assertRaises(ValueError):
            leer_pila(carpeta)


class PruebasPreparacion(unittest.TestCase):
    def test_reduccion_por_bloques(self):
        """Media de bloques, exclusión contagiosa y recorte del resto que no completa un bloque."""
        volumen = np.arange(2 * 5 * 5, dtype=np.uint8).reshape(2, 5, 5)
        exclusion = np.zeros((5, 5), bool)
        exclusion[0, 3] = True
        reducido, excl = reducir_xy(volumen, exclusion, 2)
        self.assertEqual(reducido.shape, (2, 2, 2))
        self.assertAlmostEqual(float(reducido[0, 0, 0]), volumen[0, :2, :2].mean())
        self.assertTrue(excl[0, 1])
        self.assertEqual(float(reducido[1, 0, 1]), 0.0)

    def test_espaciado_y_contraste(self):
        """El espaciado de trabajo sigue al factor y el contraste es reproducible y común a toda Z."""
        from topografia_celular.cellpose.volumen import PilaLeida
        generador = np.random.default_rng(0)
        volumen = generador.integers(0, 120, size=(4, 20, 20), dtype=np.uint8)
        pila = PilaLeida(Path("control prueba raw"), volumen, np.zeros((20, 20), bool),
                         (1.0, 0.126, 0.126), "ch00")
        a, b = preparar_volumen(pila), preparar_volumen(pila)
        np.testing.assert_allclose(a.espaciado_um_zyx, (1.0, 0.252, 0.252))
        self.assertEqual(a.senal.shape, (4, 10, 10))
        np.testing.assert_array_equal(a.senal, b.senal)
        self.assertGreaterEqual(float(a.senal.min()), 0.0)
        self.assertLessEqual(float(a.senal.max()), 1.0)
        self.assertEqual(a.procedencia["factor_xy"], 2)

    def test_resolucion_por_serie(self):
        """G10 a 0,126 µm, RAW a 0,25 µm y HDF a su resolución nativa."""
        self.assertEqual(resolucion_trabajo(0.0631), 0.126)
        self.assertEqual(resolucion_trabajo(0.1261), 0.25)
        self.assertEqual(resolucion_trabajo(0.568), 0.568)

    def test_destino(self):
        """Las carpetas 8 um se publican como 7 µm dentro de su serie."""
        destino = destino_por_defecto(Path("data/8 um surcos raw 2"), Path("output"))
        self.assertEqual(destino, Path("output/datos/7-um/surcos/7-um-surcos-raw-2"))


if __name__ == "__main__":
    unittest.main()
