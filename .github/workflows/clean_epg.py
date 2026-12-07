from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

EPG_PATH = Path("miEPG.xml")


def read_and_repair_raw_xml(path: Path) -> str:
    """Lee el archivo y, si está cortado o mal anidado, intenta dejar un XML recuperable."""
    raw = path.read_text(encoding="utf-8", errors="replace")

    # Asegurar cabecera XML si falta
    if not raw.lstrip().startswith("<?xml"):
        raw = '<?xml version="1.0" encoding="UTF-8"?>\n' + raw.lstrip()

    # Si está cortado antes de </tv>, recortar hasta el último cierre de bloque completo
    if "</tv>" not in raw:
        last_prog_close = raw.rfind("</programme>")
        last_chan_close = raw.rfind("</channel>")
        cut_pos = max(last_prog_close + len("</programme>") if last_prog_close != -1 else -1,
                      last_chan_close + len("</channel>") if last_chan_close != -1 else -1)
        if cut_pos > 0:
            raw = raw[:cut_pos] + "\n</tv>\n"
        else:
            raw = raw + "\n</tv>\n"

    return raw


def is_valid_icon_src(src: str | None) -> bool:
    if not src:
        return False
    src = src.strip()
    if not src:
        return False
    # Evitar URLs pegadas o esquemas rotos
    if src.count("http://") + src.count("https://") > 1:
        return False
    return bool(re.match(r"^https?://\S+$", src))


def parse_xml_with_fallback(xml_text: str) -> ET.Element:
    """Intenta parsear el XML; si hay <channel> anidados o mal cerrados, los normaliza."""
    try:
        root = ET.fromstring(xml_text)
        if root.tag == "tv":
            return root
    except ET.ParseError:
        pass

    # Fallback: extraer cabecera <tv ...>, bloques <channel> y bloques <programme>
    tv_open_match = re.search(r"<tv\b[^>]*>", xml_text)
    tv_open = tv_open_match.group(0) if tv_open_match else "<tv>"

    # Cerrar etiquetas <channel> que abren otro <channel> sin cerrarse antes
    fixed_channels_text = re.sub(
        r"(<channel\b[^>]*>.*?)(?=(?:<channel\b|</channel>|<programme\b|</tv>))",
        lambda m: m.group(1) + ("\n  </channel>" if not m.group(1).rstrip().endswith("</channel>") else ""),
        xml_text,
        flags=re.DOTALL,
    )

    # Recortar hasta el último </programme> o </channel> si había un corte a mitad de etiqueta
    last_end = max(fixed_channels_text.rfind("</programme>"), fixed_channels_text.rfind("</channel>"))
    if last_end != -1:
        end_tag = "</programme>" if fixed_channels_text.rfind("</programme>") == last_end else "</channel>"
        body = fixed_channels_text[: last_end + len(end_tag)]
    else:
        body = ""

    # Extraer solo <channel ...>...</channel> y <programme ...>...</programme> válidos
    channels = re.findall(r"<channel\b[^>]*>.*?</channel>", body, flags=re.DOTALL)
    programmes = re.findall(r"<programme\b[^>]*>.*?</programme>", body, flags=re.DOTALL)

    rebuilt = f'<?xml version="1.0" encoding="UTF-8"?>\n{tv_open}\n' + "\n".join(channels + programmes) + "\n</tv>\n"
    return ET.fromstring(rebuilt)


def clean_epg(path: Path) -> tuple[int, int]:
    if not path.exists():
        raise FileNotFoundError(f"No se encontró el archivo: {path}")

    repaired_raw = read_and_repair_raw_xml(path)
    old_root = parse_xml_with_fallback(repaired_raw)

    new_root = ET.Element("tv")
    for attr_k, attr_v in old_root.attrib.items():
        if attr_k and attr_v:
            new_root.set(attr_k, attr_v)

    seen_channels: dict[str, ET.Element] = {}

    # 1. Procesar y deduplicar canales
    for ch in old_root.findall("channel"):
        ch_id = (ch.get("id") or "").strip()
        if not ch_id:
            continue

        if ch_id not in seen_channels:
            new_ch = ET.SubElement(new_root, "channel", {"id": ch_id})

            display_names = [
                (dn.text or "").strip()
                for dn in ch.findall("display-name")
                if (dn.text or "").strip()
            ]
            # Usar el primer display-name válido (o el propio id si no hay)
            main_name = display_names[0] if display_names else ch_id
            dn_elem = ET.SubElement(new_ch, "display-name")
            dn_elem.text = main_name

            # Conservar un único <icon> válido
            valid_icon_src = None
            for icon in ch.findall("icon"):
                src = icon.get("src")
                if is_valid_icon_src(src):
                    valid_icon_src = src.strip()
                    break

            if valid_icon_src:
                ET.SubElement(new_ch, "icon", {"src": valid_icon_src})

            seen_channels[ch_id] = new_ch
        else:
            # Completar icono si el canal ya existía sin él
            existing_ch = seen_channels[ch_id]
            if existing_ch.find("icon") is None:
                for icon in ch.findall("icon"):
                    src = icon.get("src")
                    if is_valid_icon_src(src):
                        ET.SubElement(existing_ch, "icon", {"src": src.strip()})
                        break

    # 2. Procesar y deduplicar programas
    seen_programmes: set[tuple[str, str, str, str]] = set()
    kept_programmes = 0

    for prog in old_root.findall("programme"):
        ch_id = (prog.get("channel") or "").strip()
        start = (prog.get("start") or "").strip()
        stop = (prog.get("stop") or "").strip()

        if not ch_id or ch_id not in seen_channels or not start:
            continue

        title_elem = prog.find("title")
        title_text = ((title_elem.text or "").strip() if title_elem is not None else "")

        dedup_key = (ch_id, start, stop, title_text)
        if dedup_key in seen_programmes:
            continue
        seen_programmes.add(dedup_key)

        new_prog = ET.SubElement(new_root, "programme", {"channel": ch_id, "start": start})
        if stop:
            new_prog.set("stop", stop)

        for child in list(prog):
            # Evitar hijos vacíos o rotos
            if child.tag == "icon" and not is_valid_icon_src(child.get("src")):
                continue
            new_prog.append(child)

        kept_programmes += 1

    # 3. Formatear y validar el XML final
    ET.indent(new_root, space="  ")
    xml_bytes = ET.tostring(new_root, encoding="utf-8", xml_declaration=True)
    final_xml = xml_bytes.decode("utf-8") + "\n"

    # Validación estricta final
    validated_root = ET.fromstring(final_xml)
    if validated_root.tag != "tv" or len(validated_root.findall("channel")) == 0:
        raise ValueError("La validación final falló: el XML no contiene canales válidos.")

    if not final_xml.rstrip().endswith("</tv>"):
        raise ValueError("La validación final falló: falta el cierre </tv>.")

    path.write_text(final_xml, encoding="utf-8")
    return len(seen_channels), kept_programmes


def main() -> int:
    try:
        num_channels, num_programmes = clean_epg(EPG_PATH)
        print(f"OK -> Canales válidos: {num_channels} | Programas válidos: {num_programmes}")
        return 0
    except Exception as exc:
        print(f"ERROR al limpiar/validar {EPG_PATH}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
