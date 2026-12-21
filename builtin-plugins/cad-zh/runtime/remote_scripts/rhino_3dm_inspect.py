"""Standalone `rhino3dm` `.3dm` inspection script executed in the CAD venv."""

# pylint: disable=g-import-not-at-top,import-outside-toplevel

import json
import sys


def main() -> None:
  import rhino3dm

  abs_in = sys.argv[1]
  model = rhino3dm.File3dm.Read(abs_in)
  if model is None:
    print(
        json.dumps({
            "status": "error",
            "error": f"rhino3dm failed to read `.3dm` file: {abs_in}",
        })
    )
    return
  layers = [getattr(ly, "Name", "") for ly in model.Layers]
  obj_types: dict[str, int] = {}
  for obj in model.Objects:
    gtype = type(getattr(obj, "Geometry", obj)).__name__
    obj_types[gtype] = obj_types.get(gtype, 0) + 1
  print(
      json.dumps({
          "status": "ok",
          "tool": "rhino3dm",
          "input_path": abs_in,
          "layer_count": len(layers),
          "layers": layers[:50],
          "object_count": len(model.Objects),
          "geometry_type_counts": obj_types,
          "unit_system": str(
              getattr(
                  model.Settings.ModelUnitSystem,
                  "name",
                  model.Settings.ModelUnitSystem,
              )
          ),
      })
  )


if __name__ == "__main__":
  main()
