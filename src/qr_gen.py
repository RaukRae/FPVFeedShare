"""QR code generation for Wi-Fi auto-join and viewer URLs."""

from __future__ import annotations

import io
from xml.etree import ElementTree as ET

import qrcode
import qrcode.image.svg


def _escape_wifi_field(value: str) -> str:
    """Escape special characters per ZXing Wi-Fi QR specification."""
    for ch in ("\\", ";", ",", ":", '"'):
        value = value.replace(ch, f"\\{ch}")
    return value


def wifi_qr_payload(ssid: str, password: str, security: str = "WPA") -> str:
    """Build standard WIFI: QR payload recognized by iOS and Android cameras."""
    sec = security.upper() if password else "nopass"
    if sec not in {"WPA", "WEP", "nopass", "SAE"}:
        sec = "WPA"
    esc_ssid = _escape_wifi_field(ssid)
    if sec == "nopass":
        return f"WIFI:T:nopass;S:{esc_ssid};;"
    esc_pw = _escape_wifi_field(password)
    return f"WIFI:T:{sec};S:{esc_ssid};P:{esc_pw};;"


def viewer_url(host: str, port: int = 8080) -> str:
    """Build the viewer URL encoded into the HDMI QR code."""
    host = host.strip() or "10.42.0.1"
    if port == 80:
        return f"http://{host}/"
    return f"http://{host}:{port}/"


def generate_qr_svg(
    data: str,
    fg: str = "#0d1214",
    bg: str = "#ffffff",
    border: int = 2,
) -> str:
    """Generate a crisp, resolution-independent SVG QR code."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)

    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg_text = buf.getvalue().decode("utf-8")

    # Apply explicit foreground and background colors cleanly on the SVG root/path.
    try:
        ET.register_namespace("", "http://www.w3.org/2000/svg")
        root = ET.fromstring(svg_text)
        if bg and bg != "transparent":
            vb = root.attrib.get("viewBox", "")
            parts = vb.split()
            if len(parts) == 4:
                rect = ET.Element(
                    "{http://www.w3.org/2000/svg}rect",
                    {
                        "x": parts[0],
                        "y": parts[1],
                        "width": parts[2],
                        "height": parts[3],
                        "fill": bg,
                    },
                )
                root.insert(0, rect)
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "path":
                elem.set("fill", fg)
        svg_text = ET.tostring(root, encoding="unicode")
    except ET.ParseError:
        pass

    return svg_text


def generate_qr_png_bytes(data: str, fg: str = "#0d1214", bg: str = "#ffffff", border: int = 2) -> bytes:
    """Generate a PNG QR code as raw bytes."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color=fg, back_color=bg)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
