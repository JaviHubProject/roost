"""Genera los iconos del panel a partir de los originales en alta resolución.

Uso (necesita Pillow, que no es dependencia de Roost):
    python scripts/iconos.py RoostIco.png RoostLogo.png

- RoostIco.png: pájaro blanco sobre fondo transparente. Se pone sobre el azul
  del logo para el favicon y los iconos de la app; blanco sobre transparente
  no se vería en una pestaña con tema claro, e iOS rellena de negro la
  transparencia del apple-touch-icon.
- RoostLogo.png: logo completo (cuadrado redondeado azul) para la cabecera.
- loader-240.png: RoostIco.png tal cual (blanco sobre transparente) para la
  animación de carga; el panel es oscuro, así que no necesita fondo.

Escribe en roost/web/icons/.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "roost" / "web" / "icons"
NAVY = (16, 29, 55, 255)  # fondo de RoostLogo.png


def resize(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Redimensiona con alfa premultiplicado: el color oculto de los píxeles transparentes no mancha los bordes."""
    return im.convert("RGBa").resize(size, Image.LANCZOS).convert("RGBA")


def glyph(src: Path) -> Image.Image:
    im = Image.open(src).convert("RGBA")
    box = im.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    return im.crop(box)


def on_background(g: Image.Image, size: int, fill: float, radius: float) -> Image.Image:
    """`g` centrado ocupando `fill` del lado, sobre azul. `radius`: 0 = cuadrado a sangre."""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(canvas).rounded_rectangle((0, 0, size - 1, size - 1), radius=round(size * radius), fill=NAVY)
    side = round(size * fill)
    w, h = g.size
    scale = side / max(w, h)
    small = resize(g, (max(1, round(w * scale)), max(1, round(h * scale))))
    canvas.alpha_composite(small, ((size - small.width) // 2, (size - small.height) // 2))
    return canvas


def save(im: Image.Image, name: str, **kw) -> None:
    path = OUT / name
    im.save(path, optimize=True, **kw)
    print(f"{path.relative_to(OUT.parent.parent.parent)}  {im.width}x{im.height}  {path.stat().st_size} B")


def main(ico: str, logo: str) -> int:
    OUT.mkdir(exist_ok=True)
    g = glyph(Path(ico))
    # Favicon: cuadrado redondeado con margen, visible en temas claros y oscuros.
    fav = on_background(g, 256, fill=0.72, radius=0.22)
    save(resize(fav, (32, 32)), "favicon-32.png")
    resize(fav, (48, 48)).save(OUT / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
    print(f"roost/web/icons/favicon.ico  16/32/48  {(OUT / 'favicon.ico').stat().st_size} B")
    # iOS redondea las esquinas y no admite transparencia: cuadrado a sangre.
    save(on_background(g, 180, fill=0.66, radius=0), "apple-touch-icon.png")
    # Manifest: "any" con esquinas redondeadas y "maskable" a sangre, con el pájaro dentro de la zona segura (80 %).
    for size in (192, 512):
        save(on_background(g, size, fill=0.72, radius=0.22), f"icon-{size}.png")
    save(on_background(g, 512, fill=0.58, radius=0), "icon-maskable-512.png")
    # Cabecera: el logo completo a 64 px (se muestra a 32 px; nítido en pantallas de alta densidad).
    save(resize(Image.open(logo).convert("RGBA"), (64, 64)), "logo-64.png")
    # Animación de carga: el pájaro sin fondo a 240 px (se muestra a 120 px).
    w, h = g.size
    scale = 240 / max(w, h)
    save(resize(g, (round(w * scale), round(h * scale))), "loader-240.png")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2]))
