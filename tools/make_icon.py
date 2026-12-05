#!/usr/bin/env python3
"""Regenerate the app icons in assets/icons/ from the plant's own leaf drawing.

    .venv/bin/python tools/make_icon.py [output_dir]      (default: assets/icons)

A big upright monstera leaf (holes and all, pattern #1) on a mint rounded tile, rendered at
1024 px and scaled down to the sizes the icon theme expects.
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as plant  # noqa: E402
from PyQt6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PyQt6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

SIZES = (512, 256, 128, 64, 48, 32)
N = 1024


def render_master(widget):
    img = QImage(N, N, QImage.Format.Format_ARGB32)
    img.fill(0)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

    tile = QPainterPath()
    tile.addRoundedRect(QRectF(24, 24, N - 48, N - 48), 210, 210)
    grad = QLinearGradient(0, 0, 0, N)
    grad.setColorAt(0, QColor(236, 247, 238))
    grad.setColorAt(1, QColor(176, 219, 188))
    p.fillPath(tile, QBrush(grad))
    p.setClipPath(tile)

    stem = QPainterPath(QPointF(N * 0.40, N * 0.93))
    stem.quadTo(QPointF(N * 0.49, N * 0.84), QPointF(N * 0.5, N * 0.72))
    pen = QPen(QColor(70, 140, 70), 34)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.drawPath(stem)

    pm, ox, oy = widget._leaf_pixmap(600, 1.0, 1.0, 0.0, 1)   # notch at (ox, oy), tip toward +x
    p.translate(N * 0.5, N * 0.745)
    p.rotate(-90)                                              # tip up
    p.drawPixmap(QPointF(-ox, -oy), pm)
    p.end()
    return img


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "assets", "icons")
    os.makedirs(out, exist_ok=True)
    app = QApplication([])  # noqa: F841
    if hasattr(plant, "SCALE"):
        plant.SCALE = 1.0   # leaf bitmaps at full resolution, whatever size the widget is drawn at
    state = plant.PlantState(os.path.join(out, ".unused.json"))
    widget = plant.PlantWidget(state, plant.IdleMonitor())
    for t in (widget._tick_timer, widget._idle_timer, widget._save_timer):
        t.stop()
    master = render_master(widget)
    for size in SIZES:
        scaled = master.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
        scaled.save(os.path.join(out, f"{size}.png"))
    print("wrote", ", ".join(f"{s}.png" for s in SIZES), "to", out)


if __name__ == "__main__":
    main()
