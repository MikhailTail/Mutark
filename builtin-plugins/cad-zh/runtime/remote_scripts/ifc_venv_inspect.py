"""Standalone `ifcopenshell` `.ifc` inspection script executed in the CAD venv."""

# pylint: disable=g-import-not-at-top,import-outside-toplevel

import json
import sys


def main() -> None:
  import ifcopenshell

  model = ifcopenshell.open(sys.argv[1])
  print(
      json.dumps({
          "parser": "ifcopenshell",
          "ifc_schema": getattr(model, "schema", ""),
          "projects": [
              getattr(x, "Name", "") for x in model.by_type("IfcProject")
          ],
          "buildings": [
              getattr(x, "Name", "") for x in model.by_type("IfcBuilding")
          ],
          "storey_count": len(model.by_type("IfcBuildingStorey")),
          "space_count": len(model.by_type("IfcSpace")),
          "element_count": len(model.by_type("IfcElement")),
      })
  )


if __name__ == "__main__":
  main()
