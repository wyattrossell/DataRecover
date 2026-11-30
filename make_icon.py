"""Draws the application icon: a USB thumb drive in front of a caduceus (winged staff, two snakes).

Usage: python make_icon.py <out.ico>      (also writes a .png preview next to it)
"""
import math
import sys

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath, QPen)

GOLD, GOLD_DARK = QColor("#F4BC4A"), QColor("#C98A1B")
NAVY_TOP, NAVY_BOTTOM = QColor("#22386A"), QColor("#121C33")
CX = 128.0


def snake(phase: float) -> tuple[QPainterPath, QPointF]:
    """One snake winding down the staff; returns its body path and where its head is."""
    path = QPainterPath()
    top, bottom = 94.0, 244.0
    first = None
    for i in range(0, 201):
        t = i / 200
        y = top + (bottom - top) * t
        amp = (88 - 50 * t) * (1 - t ** 8)             # wide coils at the top, closing at the tail
        x = CX + phase * amp * math.cos(t * math.pi * 3.0)
        if first is None:
            first = QPointF(x, y)
            path.moveTo(first)
        else:
            path.lineTo(x, y)
    return path, first


def wing(side: int) -> QPainterPath:
    p = QPainterPath()
    s = side
    p.moveTo(CX + s * 8, 50)
    p.cubicTo(CX + s * 36, 14, CX + s * 92, 16, CX + s * 118, 30)
    p.lineTo(CX + s * 96, 40)
    p.lineTo(CX + s * 106, 50)
    p.lineTo(CX + s * 80, 54)
    p.lineTo(CX + s * 88, 64)
    p.lineTo(CX + s * 58, 64)
    p.lineTo(CX + s * 60, 72)
    p.quadTo(CX + s * 26, 76, CX + s * 8, 66)
    p.closeSubpath()
    return p


def draw(size: int = 256) -> QImage:
    img = QImage(256, 256, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)

    # badge background
    bg = QLinearGradient(0, 0, 0, 256)
    bg.setColorAt(0, NAVY_TOP)
    bg.setColorAt(1, NAVY_BOTTOM)
    p.setPen(Qt.NoPen)
    p.setBrush(bg)
    p.drawRoundedRect(QRectF(4, 4, 248, 248), 56, 56)

    # ---- caduceus (behind) ----
    p.setBrush(GOLD)
    p.setPen(QPen(GOLD_DARK, 2))
    for side in (-1, 1):
        p.drawPath(wing(side))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(QRectF(CX - 6, 22, 12, 226), 6, 6)        # staff
    p.setPen(QPen(GOLD_DARK, 2))
    p.drawEllipse(QPointF(CX, 24), 13, 13)                      # knob
    for phase in (-1, 1):
        body, head = snake(phase)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(GOLD_DARK, 15, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(body)
        p.setPen(QPen(GOLD, 11, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(body)
        p.setPen(QPen(GOLD_DARK, 2))
        p.setBrush(GOLD)
        p.drawEllipse(QPointF(head.x() - phase * 3, head.y() - 4), 12, 9)     # head
        p.setPen(Qt.NoPen)
        p.setBrush(NAVY_BOTTOM)
        p.drawEllipse(QPointF(head.x() - phase * 6, head.y() - 6), 2.4, 2.4)  # eye

    # ---- USB thumb drive (in front) ----
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(0, 0, 0, 70))
    p.drawRoundedRect(QRectF(CX - 31, 138, 70, 84), 14, 14)     # soft shadow
    metal = QLinearGradient(CX - 20, 0, CX + 20, 0)
    metal.setColorAt(0, QColor("#AEB8C8"))
    metal.setColorAt(0.5, QColor("#EEF2F7"))
    metal.setColorAt(1, QColor("#AEB8C8"))
    p.setBrush(metal)
    p.setPen(QPen(QColor("#7C889B"), 2))
    p.drawRoundedRect(QRectF(CX - 20, 104, 40, 34), 4, 4)        # metal plug
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#55617A"))
    p.drawRect(QRectF(CX - 13, 112, 9, 9))
    p.drawRect(QRectF(CX + 4, 112, 9, 9))
    shell = QLinearGradient(CX - 35, 0, CX + 35, 0)
    shell.setColorAt(0, QColor("#2F74E6"))
    shell.setColorAt(0.5, QColor("#4C8DF5"))
    shell.setColorAt(1, QColor("#1D56BE"))
    p.setBrush(shell)
    p.setPen(QPen(QColor("#12408F"), 2))
    p.drawRoundedRect(QRectF(CX - 35, 132, 70, 84), 14, 14)     # body
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("white"))
    p.drawRoundedRect(QRectF(CX - 23, 146, 46, 38), 7, 7)       # label
    p.setBrush(QColor("#D93A3A"))
    p.drawRect(QRectF(CX - 4, 152, 8, 26))                      # medical cross on the label
    p.drawRect(QRectF(CX - 13, 161, 26, 8))
    p.setBrush(QColor("#7CF29A"))
    p.drawEllipse(QPointF(CX, 200), 4.5, 4.5)                       # activity light
    p.end()
    return img


if __name__ == "__main__":
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    out = sys.argv[1]
    image = draw()
    image.save(out.rsplit(".", 1)[0] + ".png", "PNG")
    if not image.save(out, "ICO"):
        sys.exit("could not write .ico")
