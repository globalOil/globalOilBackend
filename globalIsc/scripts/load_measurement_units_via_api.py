#!/usr/bin/env python3
"""Seed measurement units used by the historical laboratory schema via API."""
import argparse
import json

from load_global_oil_via_api import Api


# Only units explicitly present in the historical test definitions are seeded.
UNITS = (
    ("Viscosidad cinemática", "Centistokes", "cSt"),
    ("Temperatura", "Grados Celsius", "°C"),
    ("Densidad", "Gramos por centímetro cúbico", "g/cm³"),
    ("Absorbancia por longitud", "Absorbancia por centímetro", "A/cm"),
    ("Concentración", "Porcentaje", "%"),
    ("Concentración", "Partes por millón", "ppm"),
    ("Número ácido o básico", "Miligramos de KOH por gramo", "mg KOH/g"),
    ("Relación de volumen", "Mililitros por mililitro", "mL/mL"),
    ("Longitud", "Micrómetro", "µm"),
)


def seed_units(api):
    result = {"magnitudes_creadas": 0, "unidades_creadas": 0, "existentes": 0, "advertencias": []}
    categories = {}
    for magnitude, name, symbol in UNITS:
        if magnitude not in categories:
            matches = [item for item in api.get("technical-catalogs/unit-categories/", {"search": magnitude, "page_size": 1000}) if item.get("nombre", "").casefold() == magnitude.casefold()]
            if len(matches) > 1:
                raise RuntimeError(f"Hay varias magnitudes llamadas {magnitude}.")
            category = matches[0] if matches else api.post("technical-catalogs/unit-categories/", {"nombre": magnitude, "activo": True})
            if not matches:
                result["magnitudes_creadas"] += 1
            categories[magnitude] = category
        category = categories[magnitude]
        matches = [item for item in api.get("technical-catalogs/units/", {"search": symbol, "page_size": 1000}) if item.get("simbolo") == symbol]
        if matches:
            result["existentes"] += 1
            if matches[0].get("categoria") != category["id"] or not matches[0].get("activo", True):
                result["advertencias"].append(f"{symbol}: unidad existente inactiva o asociada a otra magnitud; no se modificó.")
        elif not category.get("activo", True):
            result["advertencias"].append(f"{magnitude}: magnitud inactiva; no se creó {symbol}.")
        else:
            api.post("technical-catalogs/units/", {"nombre": name, "simbolo": symbol, "categoria": category["id"], "activo": True})
            result["unidades_creadas"] += 1
    return result


def main():
    parser = argparse.ArgumentParser(description="Carga las magnitudes y unidades de los ensayos históricos.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--email")
    parser.add_argument("--password")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        print(json.dumps({"mode": "dry_run", "unidades": len(UNITS), "magnitudes": len({unit[0] for unit in UNITS})}, ensure_ascii=False))
        return
    if not args.email or not args.password:
        parser.error("--email y --password son obligatorios con --apply")
    print(json.dumps(seed_units(Api(args.base_url, args.email, args.password)), ensure_ascii=False))


if __name__ == "__main__":
    main()
