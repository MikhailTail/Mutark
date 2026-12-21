#!/usr/bin/env python3
"""Unified zero-dependency stdlib search core for EDA API catalogs.

Canonical copy lives in `em_tool_router/scripts/search_core.py` and is vendored
byte-identically into the four vendor simulation skill `scripts/` directories
so every skill runs standalone offline with zero third-party dependencies.

Supports both Schema 1.3 (`u32le_b64` `postings` and `postings_tsv`) and
Schema 1.4 (`hex_dv_v1` 4-field delta-varint postings, `row_ids`, `row_meta`,
`cards`, `families`, and embedded `lexicon`), plus unindexed or reference-
overlaid catalogs without mutating caller dictionaries.
"""

from __future__ import annotations

import array
import binascii
import bisect
import collections
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import gc
import hashlib
import json
import math
import os
import re
import sys
from types import MappingProxyType
from typing import Any
import zlib

SCHEMA_VERSION_V2 = "1.4"
LEXICON_VERSION = "1.4.0"
INDEX_VERSION_V2 = 2
INDEX_ENCODING_V2 = "hex_dv_v1"
INDEX_FIELDS: tuple[str, ...] = ("name", "sig", "module", "purpose")
CATALOG_COLUMNS: tuple[str, ...] = (
    "vendor",
    "module",
    "signature",
    "purpose",
    "layer",
    "solver",
    "verified",
)

_IS_BIG_ENDIAN = sys.byteorder != "little"
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_IDENT_CHUNK_RE = re.compile(r"[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)+")
_CAMEL_PART_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
_CAMEL_SEP_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_PAREN_SPACE_OPEN_RE = re.compile(r"\s*\(\s*")
_PAREN_SPACE_CLOSE_RE = re.compile(r"\s*\)")
_DOC_URI_RE = re.compile(r"\(doc:\s*[^)]+\)")
_TRAILING_QUESTION_RE = re.compile(r"^[^|\\^$\[\]*+?()]+\?+$")
_REGEX_META_RE = re.compile(r"[|\\\[\]^$*+?]")
_BRACKET_SPAN_RE = re.compile(r"\[([^\[\]]*)\]")
_CHAR_RANGE_RE = re.compile(r"[A-Za-z0-9]-[A-Za-z0-9]")
_C11_BARE_SIGRITY_RE = re.compile(
    r"^[a-z][a-zA-Z0-9]*\s+[A-Za-z0-9_]+(?:\s+-[A-Za-z0-9_].*)?$"
)
_FLAG_TOKEN_RE = re.compile(r"(?:^|\s)(-[A-Za-z][A-Za-z0-9_.-]*)")
_INHERITED_NOTE_RE = re.compile(r"\s*Inherited from `[^`]+`\.?\s*$")
_ASCII_LOWER = "abcdefghijklmnopqrstuvwxyz"

_PY_PREFIXES: frozenset[str] = frozenset({
    "class",
    "property",
    "classmethod",
    "staticmethod",
    "static",
    "abstractmethod",
    "async",
})

_PROSE_FUNC_WORDS: frozenset[str] = frozenset({
    "the",
    "and",
    "or",
    "in",
    "for",
    "of",
    "with",
    "from",
    "to",
    "by",
    "through",
    "using",
    "how",
    "when",
    "into",
    "between",
})

_CST_DOC_MODULE_PREFIXES: tuple[str, ...] = (
    "CST PCB Studio (",
    "CST 3D Modeling",
    "CST Design Studio (",
    "CST HF Examples",
    "IdEM Macromodeling",
    "FEST3D Waveguide Synthesis",
    "SPARK3D Breakdown Analysis",
    "Opera 3D Reference",
    "Opera User Manual",
)

# ---------------------------------------------------------------------------
# Shared Schema 1.4 default lexicon (exact parity with refine_catalog.py)
# ---------------------------------------------------------------------------
NO_SINGULAR: frozenset[str] = frozenset({
    "abs",
    "acs",
    "ads",
    "ael",
    "afs",
    "alias",
    "always",
    "analysis",
    "ansys",
    "axis",
    "basis",
    "bbs",
    "bias",
    "bios",
    "bus",
    "calculus",
    "canvas",
    "celsius",
    "chassis",
    "class",
    "clear",
    "cmos",
    "cns",
    "corpus",
    "cos",
    "cross",
    "cs",
    "csdf",
    "current",
    "datos",
    "dds",
    "diagnosis",
    "ds",
    "ems",
    "express",
    "focus",
    "gas",
    "gauss",
    "gds",
    "glass",
    "grass",
    "harness",
    "hfss",
    "hysteresis",
    "ibis",
    "ibs",
    "ics",
    "less",
    "locus",
    "loss",
    "lvds",
    "mass",
    "meas",
    "mems",
    "modulus",
    "mps",
    "mumps",
    "mws",
    "nexus",
    "options",
    "pass",
    "pcbs",
    "phasis",
    "plus",
    "powersi",
    "process",
    "progress",
    "ps",
    "radius",
    "rcs",
    "resis",
    "rms",
    "sens",
    "serdes",
    "series",
    "sigrity",
    "sin",
    "spdlinks",
    "species",
    "status",
    "stress",
    "success",
    "synopsis",
    "synthesis",
    "thesis",
    "thickness",
    "this",
    "trans",
    "uga",
    "wcs",
    "windows",
    "wireless",
    "yes",
})

IRREGULAR_SINGULAR: Mapping[str, str] = MappingProxyType({
    "analyses": "analysis",
    "axes": "axis",
    "bodies": "body",
    "boundaries": "boundary",
    "cavities": "cavity",
    "entries": "entry",
    "frequencies": "frequency",
    "geometries": "geometry",
    "indices": "index",
    "libraries": "library",
    "matrices": "matrix",
    "properties": "property",
    "queries": "query",
    "series": "series",
    "species": "species",
    "topologies": "topology",
    "vertices": "vertex",
})

STOPWORDS: tuple[str, ...] = (
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "has",
    "have",
    "how",
    "in",
    "into",
    "is",
    "it",
    "its",
    "of",
    "on",
    "or",
    "that",
    "the",
    "their",
    "these",
    "this",
    "those",
    "to",
    "was",
    "were",
    "when",
    "where",
    "which",
    "while",
    "who",
    "will",
    "with",
)
_STOPWORD_SET: frozenset[str] = frozenset(STOPWORDS)

# 40 DF-evidenced EDA domain compound concepts (each verified DF > 0 in
# `eda_api_catalog.json.gz`, zero banned strings).
DEFAULT_COMPOUND_CONCEPTS: Mapping[str, str] = MappingProxyType({
    "__sparam__": r"\b(?:s[-_\s]?param(?:eter)?s?|s\d*n?p)\b",
    "__zparam__": r"\bz[-_\s]?param(?:eter)?s?\b",
    "__yparam__": r"\by[-_\s]?param(?:eter)?s?\b",
    "__open_add_space__": (
        r"\b(?:open\s*\(?\s*add(?:ed)?[-_\s]+space|"
        r"open[-_\s]+add[-_\s]+space|expanded[-_\s]+open)\b"
    ),
    "__dcir__": r"\b(?:dc[-_\s]?ir|ir[-_\s]?drop|irdrop(?:analysis)?)\b",
    "__3dlayout__": r"\b(?:3d[-_\s]?layout|hfss3dlayout)\b",
    "__wave_port__": (
        r"\b(?:wave(?:guide)?[-_\s]?ports?|waveport|waveguideport)\b"
    ),
    "__lumped_port__": r"\b(?:lumped[-_\s]?ports?|lumpedport)\b",
    "__edge_port__": r"\b(?:edge[-_\s]?ports?|edgeport)\b",
    "__discrete_port__": r"\bdiscrete[-_\s]?(?:face[-_\s]?)?ports?\b",
    "__via_stitch__": (
        r"\b(?:via[-_\s]?stitch(?:ing|ed)?|stitch(?:ing|ed)[-_\s]?vias?|"
        r"via[-_\s]?fences?)\b"
    ),
    "__bbspice__": r"\b(?:broadband[-_\s]?spice|bbscon|bbsoption)\b",
    "__eye_diagram__": (
        r"\beye[-_\s]?(?:diagram|probe|analysis|height|width)s?\b"
    ),
    "__touchstone__": r"\b(?:touchstone\d*|writesnp|\.s\d+p)\b",
    "__return_loss__": r"\breturn[-_\s]?loss\b",
    "__insertion_loss__": r"\binsertion[-_\s]?loss\b",
    "__current_density__": r"\bcurrent[-_\s]?density\b",
    "__decap__": r"\b(?:decaps?|decoupling[-_\s]?cap(?:acitor)?s?)\b",
    "__power_tree__": r"\bpower[-_\s]?tree\b",
    "__ground_plane__": r"\b(?:ground|reference)[-_\s]?planes?\b",
    "__diff_pair__": r"\bdiff(?:erential)?[-_\s]?pairs?\b",
    "__far_field__": r"\bfar[-_\s]?fields?\b",
    "__near_field__": r"\bnear[-_\s]?fields?\b",
    "__modal_solution__": r"\b(?:modal[-_\s]?solution|driven[-_\s]?modal)\b",
    "__driven_terminal__": r"\bdriven[-_\s]?terminal\b",
    "__freq_sweep__": r"\bfreq(?:uency)?[-_\s]?sweeps?\b",
    "__impedance_check__": (
        r"(?:\bimpedance[-_\s]?checks?|isimpedance\b|trace[-_\s]?check)"
    ),
    "__coupling_check__": (
        r"(?:\bcoupling[-_\s]?checks?|iscoupline\b|crosstalk\b)"
    ),
    "__drc__": r"\b(?:drc|design[-_\s]?rule[-_\s]?check(?:ing)?)\b",
    "__padstack__": r"\bpad[-_\s]?stacks?\b",
    "__stackup__": r"\bstack[-_\s]?ups?\b",
    "__target_impedance__": r"\btarget[-_\s]?impedance\b",
    "__power_ground__": r"\bpower[-_\s]?(?:and[-_\s]?|/)?ground\b",
    "__harmonic_balance__": r"\bharmonic[-_\s]?balance\b",
    "__channel_sim__": r"\bchannel[-_\s]?sim(?:ulator|ulation)?\b",
    "__bondwire__": r"\bbond[-_\s]?wires?\b",
    "__solder_ball__": r"\bsolder[-_\s]?balls?\b",
    "__transmission_line__": r"\btransmission[-_\s]?lines?\b",
    "__mesh_refinement__": (
        r"\bmesh[-_\s]?(?:refinement|operation|adapt(?:ive|ion))s?\b"
    ),
    "__rlgc__": r"\b(?:rlgc|rlcg)\b",
})

# Curated union of `_COMPOUND_SPLITS` across builder + all 5 engines.
DEFAULT_COMPOUND_SPLITS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "addcuttingpolygon": ("add", "cutting", "polygon", "cutout"),
    "adsmomwrapper": ("ads", "momentum", "wrapper", "batch"),
    "amlibgen": ("amm", "lib", "library", "gen", "powertree"),
    "ammworkflow": ("amm", "workflow", "powertree"),
    "archiveworkspace": ("archive", "workspace", "7zads"),
    "asciiexport": ("ascii", "export"),
    "asymptoticsolver": ("asymptotic", "sbr", "ray", "solver"),
    "batchsim": ("batch", "sim", "sweep"),
    "bbscon": ("bbs", "broadband", "spice", "broadbandspice"),
    "bondwiregi": ("bondwire", "wire", "bond"),
    "brd2spd": ("brd", "spd", "extracta"),
    "brd2spdcon": ("brd", "spd", "extracta", "brd2spd"),
    "broadbandspice": ("broadband", "spice"),
    "bussim": ("bus", "sim", "ddr", "memory"),
    "bystatic": ("static", "t2b"),
    "bytransient": ("transient", "t2b", "ibis"),
    "cableport": ("cable", "port"),
    "calcdcpoint": ("calc", "dc", "point"),
    "celsius3d": ("celsius", "3d", "thermal"),
    "celsiuscfd": ("celsius", "cfd", "thermal", "fluid"),
    "celsiusec": ("celsius", "ec", "cooling", "commander", "thermal"),
    "channelsim": ("channel", "sim", "simulation", "ibis", "ami"),
    "chtsolver": ("cht", "conjugate", "heat", "transfer", "thermal", "solver"),
    "clarity3dtransientsolvertclcmd": (
        "clarity3d",
        "transient",
        "solver",
        "fdtd",
    ),
    "cmsa3d": ("cmsa", "3d", "clarity", "clarity3d", "python"),
    "cmsaoptimality": ("cmsa", "optimality", "clarity", "clarity3d", "python"),
    "coaxialport": ("coaxial", "port"),
    "coaxport": ("coax", "coaxial", "port"),
    "computerresource": ("computer", "resource"),
    "convectioncoeff": ("convection", "coeff", "coefficient"),
    "createworkspace": ("create", "workspace"),
    "currentport": ("current", "port"),
    "cutbyarea": ("cut", "area"),
    "cutout": ("cut", "net", "margin"),
    "cuttingpolygon": ("cutting", "polygon", "cutout"),
    "dataframe": ("data", "frame", "pandas", "dataset"),
    "datatools": ("data", "tool", "dataset", "network"),
    "dcfitted": ("dc", "fitted", "customized"),
    "dcir": ("dc", "ir", "pdc", "irdrop"),
    "designenvironment": ("design", "environment", "session", "headless"),
    "discretefaceport": ("discrete", "face", "port"),
    "discreteport": ("discrete", "port", "lumped"),
    "dsdump": ("dataset", "dump", "ds", "ascii"),
    "dxf2spd": ("dxf", "spd"),
    "dxf2spdcon": ("dxf", "spd", "extracta", "dxf2spd"),
    "dynamicclarity3dparameter": (
        "dynamic",
        "clarity3d",
        "parameter",
        "femfrequency",
    ),
    "dynamicclarity3dresource": (
        "dynamic",
        "clarity3d",
        "resource",
        "computerresource",
    ),
    "edatoolbox": ("eda", "toolbox", "circuit", "simulator"),
    "eigenmodesolver": ("eigenmode", "eigen", "mode", "solver"),
    "empro": ("em", "pro", "xxpro", "fem"),
    "emtools": ("em", "tool", "empro"),
    "enableoutputtouchstone1": (
        "enable",
        "output",
        "touchstone",
        "touchstone1",
    ),
    "eqssolver": ("eqs", "electroquasistatic", "lf", "solver"),
    "estaticsolver": ("electrostatic", "static", "solver"),
    "farfieldarray": ("farfield", "far", "field", "array", "antenna"),
    "farfieldcalculator": ("farfield", "far", "field", "calculator"),
    "farfieldplot": ("farfield", "far", "field", "plot", "radiation"),
    "farfieldsource": ("farfield", "far", "field", "source"),
    "fdsolver": ("fd", "frequency", "domain", "solver", "harmonic"),
    "fdtddesigner": ("fdtd", "designer", "transient", "clarity3d"),
    "femfrequency": ("fem", "frequency"),
    "femport": ("fem", "port", "3dfemport"),
    "floquetport": ("floquet", "port", "unit", "cell", "periodic"),
    "gds2spd": ("gds", "spd"),
    "gds2spdcon": ("gds", "spd", "extracta", "gds2spd"),
    "heattransfercoefficient": (
        "heat",
        "transfer",
        "coefficient",
        "convection",
    ),
    "hpeesofsim": ("hp", "eesof", "sim", "circuit", "simulator", "netlist"),
    "idemmp": ("idem", "macromodel"),
    "iesolver": ("ie", "integral", "equation", "solver", "mlfmm"),
    "irdrop": ("ir", "drop", "pdc"),
    "irdropanalysis": ("irdrop", "analysis", "drop"),
    "jsonlog": ("json", "log", "commander"),
    "lfsolver": ("lf", "low", "frequency", "solver"),
    "linecalc": ("line", "calc", "impedance", "synthesis"),
    "linedesigner": ("line", "designer", "impedance", "linecalc"),
    "lumpedport": ("lumped", "port"),
    "marginforcutbynet": ("margin", "cut", "net", "cutout"),
    "mclin": ("microstrip", "coupled", "line"),
    "mcm2spd": ("mcm", "spd", "extracta"),
    "mcm2spdcon": ("mcm", "spd", "extracta", "mcm2spd"),
    "mlin": ("microstrip", "line"),
    "mlsubstraten": ("ml", "substrate", "multilayer", "roughness"),
    "momengine": ("momentum", "engine", "planar", "em", "batch"),
    "mqstdsolver": ("mqs", "magnetoquasistatic", "td", "solver"),
    "mstaticsolver": ("magnetostatic", "static", "solver"),
    "networkrlgc": ("network", "rlgc"),
    "numdgt": ("digit", "precision", "options"),
    "numthreads": ("num", "thread", "cpu", "parallel"),
    "odb2spd": ("odb", "spd"),
    "odb2spdcon": ("odb", "spd", "extracta", "odb2spd"),
    "openworkspace": ("open", "workspace"),
    "optimizepi": ("optimize", "pi", "opi"),
    "orderofbasisfunctions": ("order", "basis", "function"),
    "padstack": ("pad", "stack"),
    "padstackdef": ("padstack", "def", "pad"),
    "padstackgi": ("padstack", "via", "pad", "drill"),
    "parametersweep": ("parameter", "sweep"),
    "partialckt": ("partial", "ckt", "circuit", "subcircuit"),
    "pcline": ("pcb", "line", "coupled"),
    "pdcaccuracymode": ("pdc", "accuracy", "mode"),
    "pdcresist": ("pdc", "resist", "resistance"),
    "pdcsimmode": ("pdc", "sim", "mode"),
    "pdcsink": ("pdc", "sink"),
    "pdcvrm": ("pdc", "vrm"),
    "pdndomain": ("pdn", "domain", "t2b", "ibis"),
    "picsolver": ("pic", "particle", "cell", "solver"),
    "pipro": ("pi", "pro", "xxpro", "empro", "fem", "dcir", "ac"),
    "polygonsimplify": ("polygon", "simplify"),
    "postprocess1d": ("post", "process", "1d", "result"),
    "powerdc": ("power", "dc", "pdc"),
    "powersi": ("power", "si", "psi"),
    "powertree": ("power", "tree", "ptc", "amm"),
    "projectfile": ("project", "file", "result", "archive"),
    "psspeedemg": ("spdgen", "speed", "emg"),
    "resistancemeasurement": ("resistance", "measurement"),
    "result0d": ("result", "0d", "scalar"),
    "result1d": ("result", "1d", "curve"),
    "result1dcomplex": ("result", "1d", "complex", "curve"),
    "result3d": ("result", "3d", "field"),
    "resultfilehastouchstone": ("result", "file", "touchstone"),
    "resultitem": ("result", "item", "xdata", "ydata"),
    "resultmodule": ("result", "module", "treepath"),
    "resulttree": ("result", "tree", "navigation"),
    "rfpro": ("rf", "pro", "xxpro", "empro", "fem", "momentum"),
    "runsimulation": ("run", "simulation", "commander"),
    "sclin": ("stripline", "coupled", "line"),
    "sdareliability": ("sda", "reliability", "powertree"),
    "segmentstring": ("segment", "string", "polyline", "curve"),
    "shapegi": ("shape", "polygon", "copper", "plane"),
    "sipro": ("si", "pro", "xxpro", "empro", "fem"),
    "slin": ("stripline", "line"),
    "solderball": ("solder", "ball", "pkg", "bump"),
    "sparam": ("parameter",),
    "sparameter": ("sparam", "parameter"),
    "spdif": ("spd", "if"),
    "spdgen": ("spd", "gen", "psspeedemg", "speedem"),
    "spdlinks": ("spd", "link", "translator", "spdlinkscon"),
    "spdlinkscon": ("spd", "link", "links", "spdlinks", "extracta"),
    "subcircuit": ("sub", "circuit", "subckt"),
    "subsheet": ("sub", "sheet"),
    "thermalcondition": ("thermal", "condition"),
    "thermalsolver": ("thermal", "heat", "solver"),
    "thermaltdsolver": ("thermal", "transient", "td", "solver"),
    "touchstone": ("sparam", "snp"),
    "tracecheck": ("trace", "check"),
    "traceckresult": ("trace", "check", "result"),
    "tracegi": ("trace", "track", "routing"),
    "trackingsolver": ("tracking", "particle", "solver"),
    "unarchivefile": ("unarchive", "file", "7zads", "workspace"),
    "varblock": ("var", "variable", "netlist"),
    "waveguideport": ("waveguide", "wave", "port"),
    "waveport": ("wave", "port"),
    "withgpu": ("gpu", "acceleration", "hardware"),
    "withmpi": ("mpi", "cluster", "distributed"),
    "writesnp": ("write", "snp", "touchstone", "export"),
    "xcitepi": ("xcite", "pi", "xpi"),
    "xcitepicon": ("xcite", "pi", "xpi", "xcitepi"),
    "xtractim": ("xtract", "im", "xim", "extract"),
    "xxpro": ("empro", "sipro", "pipro", "rfpro", "fem"),
    "yparam": ("parameter",),
    "yparameter": ("yparam", "parameter"),
    "zparam": ("parameter",),
    "zparameter": ("zparam", "parameter"),
})

# Curated query-time synonyms: clean union of genuine domain/stem equivalences
# across all 5 engines (tokens normalized to lowercase alphanumeric so every
# synonym target can match indexed postings; overfit noise removed).
DEFAULT_SYNONYMS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "2way": ("two",),
    "7zads": ("archive", "archiveworkspace", "unarchive", "unarchivefile"),
    "ael": ("call", "db", "deinfo", "decl"),
    "afs": ("adaptive", "cti", "momengine", "momentum"),
    "allegro": ("brd", "brd2spd", "extracta", "sdareliability", "techfile"),
    "ambient": (
        "ambienttemp",
        "ambienttemperature",
        "celsius",
        "thermalcondition",
    ),
    "ami": ("channelsim", "eye", "eyeanalysistask", "ibis", "ibisamitask"),
    "amlibgen": ("ammworkflow", "ammx", "powertree"),
    "archive": ("7zads", "archiveworkspace"),
    "attach": ("connect",),
    "attached": ("attach", "connect"),
    "attaching": ("attach", "connect"),
    "batch": (
        "adsmomwrapper",
        "batchsim",
        "hpeesofsim",
        "momengine",
        "nograph",
        "noui",
    ),
    "bbs": ("bbs2p", "broadband", "broadbandspice", "spice"),
    "bbscon": ("bbsoption", "broadbandspice"),
    "brd": ("brd2spd", "extracta", "import"),
    "camera": ("drawbox", "plot", "restoreview", "zoomtostructure"),
    "capacit": ("capacitance",),
    "capacitance": ("capacit",),
    "causality": ("idemmpcausality",),
    "cfd": ("celsius", "celsiuscfd", "celsiusec", "commander"),
    "cild": ("controlled", "impedance", "linecalc", "linedesigner"),
    "circuit": ("ac", "circuitsimulator", "dc", "hb", "hpeesofsim", "sparam"),
    "cmsa3d": ("clarity3d", "cmsaoptimality"),
    "cns": ("constraint",),
    "coax": ("3dfemport", "coaxial", "coaxport", "waveport", "waveporttype"),
    "coaxial": ("3dfemport", "coax", "coaxport", "waveport", "waveporttype"),
    "commander": ("celsius", "celsiusec", "jsonlog", "runsimulation"),
    "cond": ("conductivity",),
    "conductivity": ("cond",),
    "config": ("configuration",),
    "configuration": ("config",),
    "connect": ("connection",),
    "connected": ("connect", "connection"),
    "connecting": ("connect", "connection"),
    "connection": ("connect",),
    "constraint": ("cns",),
    "convection": (
        "celsius",
        "convectioncoeff",
        "heattransfercoefficient",
        "thermalcondition",
    ),
    "convective": (
        "celsius",
        "convectioncoeff",
        "heattransfercoefficient",
        "thermalcondition",
    ),
    "corona": ("breakdown", "multipactor", "spark3d"),
    "crosstalk": ("couplingcheck", "cplinereport", "iscoupline", "tracecheck"),
    "cutout": (
        "addcuttingpolygon",
        "cut",
        "cutbyarea",
        "cuttingpolygon",
        "marginforcutbynet",
        "netbasedareaselection",
        "polygonsimplify",
        "selectarea",
        "selectpolygonalarea",
    ),
    "dataframe": ("dataset", "todataframe", "varblock"),
    "dataset": ("dataframe", "ds", "dsdump", "opendataset", "varblock"),
    "dcfitted": (
        "calcdcpoint",
        "dcfittedcustomized",
        "enableoutputtouchstone1",
    ),
    "dcir": ("dc", "irdrop", "pipro", "powerdc", "sink", "vrm", "xxpro"),
    "dcr": ("pdcresist", "resist", "resistance", "resistancemeasurement"),
    "ddr": ("bussim", "dq", "dqs", "memory"),
    "dds": ("ddsfile", "newddsfile", "openddsfile", "plot", "trace"),
    "decap": (
        "capacitor",
        "decoupling",
        "opi",
        "opioption",
        "opitargetimpedance",
        "optimizepi",
    ),
    "decoupling": (
        "capacitor",
        "decap",
        "opioption",
        "opitargetimpedance",
        "optimizepi",
    ),
    "eye": (
        "ami",
        "bathtub",
        "ber",
        "channelsim",
        "eyeanalysistask",
        "eyeprobe",
    ),
    "fdtd": (
        "clarity3d",
        "clarity3dtransientsolvertclcmd",
        "fdtddesigner",
        "transient",
    ),
    "fem": (
        "3dfemextraction",
        "3dfemport",
        "dynamicclarity3dparameter",
        "empro",
        "femfrequency",
        "pipro",
        "rfpro",
        "sipro",
        "xxpro",
    ),
    "freq": ("frequency",),
    "frequency": ("freq",),
    "harmonic": ("hb", "hpeesofsim"),
    "hb": ("balance", "harmonic"),
    "headless": (
        "adsmomwrapper",
        "batch",
        "designenvironment",
        "hide",
        "hpeesofsim",
        "momengine",
        "nograph",
        "noui",
        "powerdc",
        "powersi",
        "quietmode",
        "setquietmode",
        "tcl",
    ),
    "history": ("addtohistory", "fullhistoryrebuild", "model3d"),
    "huray": ("mlsubstraten", "roughness"),
    "ibis": (
        "ami",
        "bussim",
        "bytransient",
        "channelsim",
        "ibisamitask",
        "ibs",
        "pdndomain",
        "t2b",
        "ximoption",
        "xtractim",
    ),
    "icm": ("ximoption", "xtractim"),
    "idem": (
        "bbsoption",
        "calcdcpoint",
        "dcfittedcustomized",
        "idemmp",
        "idemmpcausality",
        "idemmpdc",
        "idemmpexport",
        "idemmpfitting",
        "idemmppassivity",
    ),
    "imped": ("impedance",),
    "impedance": ("imped", "linecalc", "linedesigner", "stoz", "z0"),
    "induct": ("inductance",),
    "inductance": ("induct",),
    "ipc2581": ("celsius", "import", "thermalcondition"),
    "irdr": (
        "currentport",
        "getpisolversettings",
        "pcb",
        "pisolversettings",
    ),
    "irdrop": (
        "autoexportdist2txt",
        "dc",
        "irdropanalysis",
        "pdcsink",
        "pdcvrm",
        "pipro",
        "sink",
        "vrm",
        "xxpro",
    ),
    "layout": ("createlayout", "dbuu", "polygon", "shape", "trace", "via"),
    "linecalc": (
        "cild",
        "cml",
        "csl",
        "linedesigner",
        "mclin",
        "mlin",
        "sclin",
        "synthesize",
    ),
    "loop": ("pdcresist", "resistancemeasurement"),
    "lumped": (
        "discretefaceport",
        "discreteport",
        "lumpedelement",
        "lumpedfaceelement",
    ),
    "macrocircuit": ("bbsoption", "broadband", "subcircuit"),
    "macromodel": (
        "bbscon",
        "bbsoption",
        "broadband",
        "dcfittedcustomized",
        "idemmpexport",
        "idemmpfitting",
        "idemmppassivity",
        "networkparameterextraction",
    ),
    "magnetostatic": ("opera", "operapy", "tosca"),
    "mcm": ("import", "mcm2spd", "pkg", "solderball"),
    "mcp": ("adsmcp", "keysighttcdmcp", "keysightxxpromcp", "xxpro"),
    "momentum": ("adsmomwrapper", "afs", "ltd", "momengine", "proj"),
    "mpi": ("cluster", "cpus", "distributed", "withmpi"),
    "multipactor": ("breakdown", "corona", "spark3d"),
    "netlist": ("circuitsimulator", "ckt", "hpeesofsim", "options", "sparam"),
    "padstack": (
        "createpadstack",
        "padstackgi",
        "setdrillgeometry",
        "setpadgeometry",
    ),
    "param": ("parameter",),
    "parameter": ("param",),
    "passiv": ("passive", "passivity"),
    "passive": ("passivity",),
    "passivity": ("enforcepassivity", "idemmppassivity", "passive"),
    "pdn": (
        "ac",
        "decap",
        "getpisolversettings",
        "impedance",
        "pcb",
        "pipro",
        "pisolversettings",
        "xxpro",
    ),
    "permittivity": ("epsilon",),
    "powertree": ("ammworkflow", "ptassignmodel", "ptree", "sdareliability"),
    "quiet": ("inquietmode", "quietmodeenabled", "setquietmode"),
    "rational": ("bbscon", "bbsoption", "broadband", "dcfittedcustomized"),
    "rcs": ("asymptoticsolver", "farfieldplot", "planewave", "radar"),
    "resist": ("pdcresist", "resistance", "resistancemeasurement"),
    "resistance": ("pdcresist", "resist", "resistancemeasurement"),
    "rlcg": ("networkrlgc", "rlgc", "tracecheck"),
    "rlgc": ("networkrlgc", "tracecheck", "ximoption", "xtractim"),
    "rm": ("pdcresist", "pdcsimmode", "resistance", "resistancemeasurement"),
    "roughness": ("hammerstad", "huray", "ltd", "mlsubstraten"),
    "sbr": ("asymptotic", "asymptoticsolver", "raysegment", "raytree"),
    "schematic": ("createschematic", "dbuu", "design", "instance"),
    "screenshot": ("exportimage", "plot", "restoreview", "zoomtostructure"),
    "sim": ("simulation",),
    "simulate": ("simulation",),
    "simulation": ("sim", "simulate"),
    "sink": ("ammworkflowic", "pdcsink"),
    "snp": (
        "enableoutputtouchstone1",
        "idemmpexport",
        "sparam",
        "subcircuit",
        "touchstone",
        "writesnp",
    ),
    "spdgen": ("psspeedemg", "speed2000", "speedem"),
    "spice": ("broadband", "netlist", "s2spice", "subckt"),
    "stackup": (
        "checklayerstackup",
        "fixlayerstackup",
        "layer",
        "layerstacking",
        "ldf",
        "loadstackup",
        "ltd",
        "subst",
        "substrate",
    ),
    "substrate": ("conductor", "dielectric", "ltd", "msib", "stackup", "subst"),
    "sweep": ("freq", "frequency", "simulationfrequencysettingoption"),
    "t2b": ("bystatic", "bytransient", "ibis", "pdn", "pdndomain"),
    "tangent": ("tand", "tandelta"),
    "tcd": ("electrothermal", "interconnect", "thermal"),
    "tdr": ("impedance", "pulse", "stoz", "vtpulse"),
    "temp": (
        "ambienttemp",
        "ambienttemperature",
        "temperature",
        "thermalcondition",
    ),
    "temperature": ("ambienttemp", "temp", "thermalcondition"),
    "touchstone": (
        "afs",
        "cti",
        "enableoutputtouchstone1",
        "idemmpexport",
        "networkparameterextraction",
        "resultfilehastouchstone",
        "snp",
        "sparam",
        "subcircuit",
        "writesnp",
    ),
    "tracecheck": (
        "couplingcheck",
        "impedancecheck",
        "iscoupline",
        "isimpedance",
        "traceckresult",
    ),
    "transient": (
        "bytransient",
        "convolution",
        "fdtddesigner",
        "tran",
        "trans",
    ),
    "two": ("2way",),
    "unarchive": ("7zads", "unarchivefile"),
    "vector": ("idemmpfitting", "vectorplot2d", "vectorplot3d"),
    "via": ("createpadstack", "drill", "isplated", "padstackgi"),
    "vrm": ("ammworkflowvrm", "pdcvrm"),
    "waveguide": ("mode", "multipin", "port", "waveguideport"),
    "waveport": ("3dfemport", "port", "wave", "waveporttype"),
    "workspace": ("7zads", "createworkspace", "openworkspace", "wrk"),
    "xcitepi": ("xcitepicon", "xpi", "xpidme"),
    "xpi": ("xcitepi", "xcitepicon"),
})

DEFAULT_INTENT_VENDORS: Mapping[str, str] = MappingProxyType({
    "ads": "ads",
    "aedt": "aedt",
    "allegro": "allegro",
    "ansys": "aedt|pyedb",
    "celsius": "sigrity",
    "clarity": "sigrity",
    "clarity3d": "sigrity",
    "cst": "cst",
    "custom waveview": "snps",
    "edb": "pyedb",
    "empro": "ads",
    "fest3d": "cst",
    "finesim": "snps",
    "hfss": "aedt",
    "hpeesofsim": "ads",
    "hspice": "snps",
    "icepak": "aedt",
    "idem": "cst",
    "idemmp": "cst",
    "keysight": "ads",
    "linecalc": "ads",
    "maxwell": "aedt",
    "momentum": "ads",
    "opera": "cst",
    "optimizepi": "sigrity",
    "pipro": "ads",
    "powerdc": "sigrity",
    "powersi": "sigrity",
    "powertree": "sigrity",
    "primesim": "snps",
    "pspice": "sigrity",
    "pyaedt": "aedt",
    "pyedb": "pyedb",
    "q2d": "aedt",
    "q3d": "aedt",
    "rfpro": "ads",
    "sigrity": "sigrity",
    "simulia": "cst",
    "sipro": "ads",
    "siwave": "aedt",
    "skill": "allegro",
    "snps": "snps",
    "spark3d": "cst",
    "synopsys": "snps",
    "waveview": "snps",
    "xcitepi": "sigrity",
    "xtractim": "sigrity",
    "xxpro": "ads",
})

DEFAULT_INTENT_SOLVERS: Mapping[str, str] = MappingProxyType({
    "3d layout": "hfss3dlayout",
    "asymptotic": "asymptotic",
    "broadband spice": "broadband_spice",
    "cavity": "eigenmode",
    "celsius": "celsius",
    "channel sim": "channel_sim",
    "clarity": "clarity3d_layout|clarity3d_workbench",
    "clarity3d": "clarity3d_layout|clarity3d_workbench",
    "dcir": "powerdc",
    "decap": "optimize_pi",
    "edb": "edb",
    "eigenmode": "eigenmode",
    "fdtd": "time_domain",
    "frequency domain": "frequency_domain",
    "harmonic balance": "circuit",
    "hfss": "hfss",
    "hfss3dlayout": "hfss3dlayout",
    "hpeesofsim": "circuit",
    "icepak": "icepak",
    "idem": "idem",
    "integral equation": "integral_equation",
    "ir drop": "powerdc",
    "magnetic": "maxwell",
    "magnetics": "maxwell",
    "maxwell": "maxwell",
    "maxwell2d": "maxwell",
    "maxwell3d": "maxwell",
    "momentum": "momentum",
    "nexxim": "circuit",
    "optimizepi": "optimize_pi",
    "particle": "time_domain",
    "power integrity": "pcb|optimize_pi",
    "powerdc": "powerdc",
    "powersi": "powersi",
    "powertree": "powertree",
    "pspice": "pspice",
    "q2d": "q2d",
    "q3d": "q3d",
    "sbr": "asymptotic",
    "siwave": "siwave",
    "thermal": "icepak|celsius",
    "time domain": "time_domain",
    "wakefield": "time_domain",
    "xcitepi": "xcitepi",
    "xtractim": "xtractim",
})

DEFAULT_INTENT_LAYERS: Mapping[str, str] = MappingProxyType({
    ".net": "dotnet_edb",
    "ael": "ael",
    "batch": "cli|idem_cli",
    "c#": "dotnet_edb",
    "cli": "cli|idem_cli",
    "com": "com",
    "command line": "cli|idem_cli",
    "command-line": "cli|idem_cli",
    "data display": "ads_dds",
    "dds": "ads_dds",
    "dotnet": "dotnet_edb",
    "executable": "cli|idem_cli",
    "fest3d": "fest3d",
    "ironpython": "dotnet_edb",
    "linecalc": "linecalc",
    "mcp": "mcp|vendor_mcp",
    "netlist": "netlist",
    "odesign": "com",
    "odesktop": "com",
    "odoc": "siwave_cmd",
    "oeditor": "com",
    "omodule": "com",
    "opera": "opera",
    "oproject": "com",
    "pyaedt": "pyaedt",
    "pyedb": "pyedb",
    "python": "python",
    "sax basic": "sax_basic",
    "siwave script": "siwave_cmd",
    "spark3d": "spark3d",
    "spd": "spd_format",
    "tcd": "tcd",
    "tcl": "sigrity_tcl",
    "vba": "vba_3d",
    "vbs": "com",
    "vbscript": "com",
})

_CONCEPTS_CACHE: dict[str, re.Pattern[str]] | None = None


def _get_default_compiled_concepts() -> Mapping[str, re.Pattern[str]]:
  """Lazily compiles the 40 default compound concept regexes on first use."""
  global _CONCEPTS_CACHE
  if _CONCEPTS_CACHE is None:
    _CONCEPTS_CACHE = {
        tok: re.compile(pat, re.IGNORECASE)
        for tok, pat in DEFAULT_COMPOUND_CONCEPTS.items()
    }
  return _CONCEPTS_CACHE


# ---------------------------------------------------------------------------
# General query-time IR tables (domain-general English & IEEE/EDA vocabulary)
# ---------------------------------------------------------------------------
_EXTRA_QUERY_STOPWORDS: frozenset[str] = frozenset({
    "about",
    "across",
    "actually",
    "after",
    "along",
    "also",
    "among",
    "any",
    "around",
    "basically",
    "been",
    "being",
    "between",
    "can",
    "contain",
    "containing",
    "contains",
    "correctly",
    "could",
    "currently",
    "did",
    "directly",
    "do",
    "does",
    "during",
    "each",
    "easily",
    "etc",
    "every",
    "existing",
    "generally",
    "given",
    "had",
    "having",
    "help",
    "here",
    "i",
    "inside",
    "just",
    "let",
    "lets",
    "may",
    "me",
    "might",
    "must",
    "my",
    "need",
    "onto",
    "other",
    "over",
    "particular",
    "perform",
    "performing",
    "please",
    "properly",
    "quickly",
    "really",
    "shall",
    "should",
    "simply",
    "some",
    "specifically",
    "specified",
    "such",
    "tell",
    "than",
    "them",
    "then",
    "there",
    "they",
    "through",
    "toward",
    "towards",
    "upon",
    "use",
    "used",
    "using",
    "versa",
    "very",
    "vice",
    "want",
    "way",
    "ways",
    "well",
    "what",
    "whether",
    "whom",
    "whose",
    "why",
    "within",
    "would",
    "you",
    "your",
})

_ACTION_VERBS: frozenset[str] = frozenset({
    "abort",
    "activate",
    "add",
    "adjust",
    "apply",
    "assign",
    "build",
    "calculate",
    "cancel",
    "change",
    "check",
    "clean",
    "clear",
    "close",
    "compute",
    "configure",
    "convert",
    "copy",
    "create",
    "define",
    "delete",
    "detect",
    "disable",
    "display",
    "drop",
    "enable",
    "execute",
    "export",
    "extract",
    "fetch",
    "find",
    "fix",
    "generate",
    "get",
    "heal",
    "identify",
    "import",
    "insert",
    "inspect",
    "launch",
    "list",
    "load",
    "make",
    "measure",
    "merge",
    "modify",
    "move",
    "obtain",
    "open",
    "parse",
    "place",
    "plot",
    "query",
    "read",
    "remove",
    "rename",
    "repair",
    "replace",
    "report",
    "retrieve",
    "return",
    "run",
    "sanitize",
    "save",
    "select",
    "set",
    "show",
    "skip",
    "solve",
    "specify",
    "split",
    "start",
    "stop",
    "switch",
    "toggle",
    "update",
    "validate",
    "verify",
    "write",
})

# General programming & engineering query-time synonyms (applied at 0.5 weight,
# combined by max within each query concept so terms never double-count).
_GENERAL_QUERY_SYNONYMS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "abort": ("cancel", "stop", "terminate"),
    "accuracy": ("precision", "tolerance"),
    "activate": ("enable", "switch"),
    "add": ("create", "insert", "new"),
    "adjust": ("modify", "set", "update"),
    "assign": ("apply", "enable", "set"),
    "auto": ("automatic",),
    "automatic": ("auto",),
    "automatically": ("auto", "automatic"),
    "average": ("avg", "mean"),
    "averaged": ("average", "avg"),
    "avg": ("average", "mean"),
    "build": ("create", "generate"),
    "calc": ("calculate", "compute"),
    "calculate": ("calc", "compute", "evaluate"),
    "cancel": ("abort", "stop"),
    "cap": ("capacitance", "capacitor"),
    "capacitor": ("cap",),
    "check": ("detect", "identify", "inspect", "validate", "verify"),
    "ckt": ("circuit", "subckt"),
    "clean": ("fix", "heal", "repair", "sanitize"),
    "clear": ("delete", "erase", "remove"),
    "cli": ("batch", "cmd", "command", "exe"),
    "coeff": ("coefficient",),
    "coefficient": ("coeff",),
    "combine": ("join", "merge", "unite"),
    "command": ("cli", "cmd"),
    "comp": ("component",),
    "component": ("comp", "part"),
    "compute": ("calc", "calculate", "evaluate"),
    "cond": ("conductivity", "sigma"),
    "conductivity": ("cond", "sigma"),
    "configure": ("config", "set", "setup"),
    "coord": ("coordinate",),
    "coordinate": ("coord",),
    "copy": ("clone", "duplicate"),
    "corresponding": ("equivalent", "matching"),
    "create": ("add", "define", "generate", "insert", "new"),
    "curve": ("plot", "trace"),
    "define": ("create", "set", "specify"),
    "delete": ("clear", "drop", "erase", "remove"),
    "dep": ("dependence", "dependency", "dependent"),
    "dependent": ("dep", "dependence", "dependency"),
    "dest": ("destination",),
    "destination": ("dest", "output"),
    "detect": ("check", "find", "identify", "scan"),
    "diff": ("difference", "differential"),
    "dir": ("directory", "folder", "path"),
    "directory": ("dir", "folder"),
    "disable": ("deactivate", "ignore", "skip", "suppress"),
    "dist": ("distance", "distribution"),
    "electric": ("electrical",),
    "electrical": ("electric",),
    "elem": ("element",),
    "element": ("elem",),
    "empty": ("blank", "none", "zero"),
    "enable": ("activate", "allow", "set"),
    "encode": ("encrypt",),
    "encrypt": ("encode",),
    "env": ("environment",),
    "environment": ("env",),
    "equiv": ("equivalent",),
    "equivalent": ("corresponding", "equiv"),
    "executable": ("batch", "cli", "exe"),
    "execute": ("launch", "run", "start"),
    "export": ("dump", "output", "save", "write"),
    "expr": ("expression",),
    "expression": ("expr", "formula"),
    "extract": ("export", "get", "retrieve"),
    "extremum": ("max", "maximum", "min", "minimum", "peak"),
    "fetch": ("get", "read", "retrieve"),
    "find": ("check", "detect", "get", "identify", "locate", "search"),
    "fix": ("clean", "heal", "repair"),
    "folder": ("dir", "directory"),
    "geom": ("geometry",),
    "geometry": ("geom", "shape"),
    "get": ("fetch", "find", "list", "query", "read", "retrieve", "return"),
    "gnd": ("ground",),
    "ground": ("gnd",),
    "heal": ("clean", "fix", "repair"),
    "horiz": ("horizontal",),
    "horizontal": ("horiz",),
    "identify": ("check", "detect", "find"),
    "import": ("load", "open", "read"),
    "ind": ("inductance", "inductor"),
    "inductance": ("ind", "induct"),
    "init": ("initialize",),
    "initialize": ("init",),
    "interp": ("interpolate", "interpolation"),
    "interpolate": ("interp",),
    "launch": ("execute", "run", "start"),
    "lib": ("library",),
    "library": ("lib",),
    "load": ("import", "open", "read"),
    "location": ("coord", "coordinate", "pos", "position"),
    "mag": ("magnetic", "magnitude"),
    "magnetic": ("mag", "magnetics", "maxwell"),
    "magnetics": ("mag", "magnetic", "maxwell"),
    "magnitude": ("mag",),
    "mat": ("material",),
    "material": ("mat",),
    "max": ("extremum", "maximum", "peak"),
    "maximum": ("extremum", "max", "peak"),
    "merge": ("combine", "join", "unite"),
    "min": ("extremum", "minimum"),
    "minimum": ("extremum", "min"),
    "modify": ("adjust", "change", "edit", "set", "update"),
    "move": ("shift", "translate"),
    "new": ("add", "create"),
    "none": ("empty", "null", "zero"),
    "num": ("count", "number"),
    "number": ("count", "num"),
    "outdated": ("date", "old", "stale"),
    "part": ("component", "device"),
    "peak": ("extremum", "max", "maximum"),
    "permeability": ("mu",),
    "phys": ("physical",),
    "physical": ("phys",),
    "place": ("add", "create", "insert"),
    "poly": ("polygon",),
    "polygon": ("poly", "shape"),
    "pos": ("location", "position"),
    "position": ("location", "pos"),
    "pwr": ("power",),
    "rail": ("power", "supply"),
    "rect": ("rectangle", "rectangular"),
    "rectangle": ("rect", "rectangular"),
    "rectangular": ("rect", "rectangle"),
    "ref": ("reference",),
    "reference": ("ref",),
    "remove": ("clear", "delete", "drop", "erase"),
    "repair": ("clean", "fix", "heal", "sanitize"),
    "resonance": ("eigenmode", "mode", "resonant"),
    "resonant": ("eigenmode", "mode", "resonance"),
    "retrieve": ("fetch", "get", "read", "return"),
    "run": ("execute", "launch", "solve", "start"),
    "sanitize": ("clean", "fix", "heal", "repair"),
    "save": ("export", "write"),
    "set": ("assign", "configure", "define", "specify", "update"),
    "shift": ("move", "offset"),
    "sigma": ("cond", "conductivity"),
    "skip": ("disable", "ignore", "omit"),
    "sol": ("solution", "solve"),
    "solution": ("sol",),
    "specify": ("define", "set"),
    "src": ("source",),
    "start": ("begin", "execute", "launch", "run"),
    "stop": ("abort", "cancel", "end", "halt", "terminate"),
    "supply": ("power", "rail", "vrm"),
    "surf": ("surface",),
    "surface": ("surf",),
    "switch": ("activate", "change", "select", "toggle"),
    "table": ("csv", "report"),
    "term": ("terminal",),
    "terminal": ("pin", "port", "term"),
    "thermal": ("heat", "temp", "temperature"),
    "tol": ("accuracy", "tolerance"),
    "tolerance": ("accuracy", "precision", "tol"),
    "vert": ("vertical",),
    "vertical": ("vert",),
    "vol": ("volume",),
    "volt": ("voltage",),
    "voltage": ("volt",),
    "volume": ("vol",),
    "wave": ("waveguide", "waveport"),
    "write": ("export", "output", "save"),
    "zero": ("empty", "none", "null"),
})

# Universal IEEE / EM textbook multi-word phrase -> standard acronym map.
_UNIVERSAL_PHRASE_ACRONYMS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("finite", "element", "boundary", "integral"), "febi"),
    (("shooting", "and", "bouncing", "rays"), "sbr"),
    (("finite", "difference", "time", "domain"), "fdtd"),
    (("radar", "cross", "section"), "rcs"),
    (("working", "coordinate", "system"), "wcs"),
    (("perfectly", "matched", "layer"), "pml"),
    (("perfect", "electric", "conductor"), "pec"),
    (("perfect", "magnetic", "conductor"), "pmc"),
    (("time", "domain", "reflectometry"), "tdr"),
    (("power", "distribution", "network"), "pdn"),
    (("voltage", "regulator", "module"), "vrm"),
    (("printed", "circuit", "board"), "pcb"),
    (("method", "of", "moments"), "mom"),
    (("equivalent", "series", "resistance"), "esr"),
    (("equivalent", "series", "inductance"), "esl"),
    (("bit", "error", "rate"), "ber"),
    (("quality", "factor"), "qfactor"),
    (("parameterized", "cell"), "pcell"),
    (("microwave", "studio"), "mws"),
    (("command", "line"), "cli"),
    (("loss", "tangent"), "tandelta"),
    (("finite", "element"), "fem"),
    (("electromagnetic", "interference"), "emi"),
    (("electromagnetic", "compatibility"), "emc"),
    (("working", "coordinate"), "wcs"),
)

_DOC_SEEKING_WORDS: frozenset[str] = frozenset({
    "chapter",
    "documentation",
    "guide",
    "manual",
    "overview",
    "tutorial",
    "walkthrough",
})

_IRREGULAR_MORPH: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "adaption": ("adapt", "adaptation"),
    "adaptation": ("adapt", "adaption"),
    "adaptive": ("adapt", "adaptation", "adaption"),
    "swept": ("sweep",),
    "indices": ("index",),
    "matrices": ("matrix",),
    "vertices": ("vertex",),
    "axes": ("axis",),
    "analyses": ("analysis", "analyze"),
    "dependent": ("dep", "dependence", "dependency"),
    "dependency": ("dep", "dependence", "dependent"),
    "electrical": ("electric",),
    "electric": ("electrical",),
    "magnetic": ("magnetics",),
    "magnetics": ("magnetic",),
    "resonant": ("resonance",),
    "resonance": ("resonant",),
    "convergence": ("converge",),
    "converge": ("convergence",),
    "dispersive": ("dispersion",),
    "dispersion": ("dispersive",),
    "periodic": ("periodicity",),
    "orthotropic": ("anisotropic",),
    "conductivity": ("conduct", "conductor"),
    "propagation": ("propagate",),
    "radiation": ("radiate",),
    "compression": ("comp", "compress"),
    "insertion": ("insert",),
    "extraction": ("extract",),
    "exclusion": ("exclude",),
    "computation": ("compute",),
    "calculation": ("calculate",),
    "optimization": ("optimize",),
    "excitation": ("excite",),
    "interpolation": ("interp", "interpolate"),
    "validation": ("validate",),
    "verification": ("verify",),
    "visualization": ("visualize",),
    "configuration": ("config", "configure"),
    "simulation": ("sim", "simulate"),
    "definition": ("def", "define"),
    "creation": ("create",),
    "generation": ("gen", "generate"),
    "modification": ("modify",),
    "termination": ("terminate",),
    "parameterized": ("parameterize", "param", "parameter"),
    "parameterize": ("parameter", "parameterized"),
    "unwrapped": ("unwrap",),
    "stitched": ("stitch", "stitching"),
    "stitching": ("stitch", "stitched"),
    "sanitizing": ("sanitize",),
    "healing": ("heal",),
})

# ---------------------------------------------------------------------------
# Unified vendor / layer / solver / verified filter schema
# ---------------------------------------------------------------------------
VALID_VENDORS: tuple[str, ...] = (
    "ads",
    "aedt",
    "allegro",
    "ansys",
    "cst",
    "pyedb",
    "sigrity",
    "snps",
)
ANSYS_VENDORS: frozenset[str] = frozenset({"aedt", "pyedb"})
LAYERED_VENDORS: frozenset[str] = frozenset(
    {"aedt", "pyedb", "sigrity", "ads", "cst"}
)
VERIFIED_VENDORS: frozenset[str] = frozenset({"sigrity", "ads", "cst"})

ANSYS_LAYERS: tuple[str, ...] = (
    "pyaedt",
    "pyedb",
    "dotnet_edb",
    "com",
    "siwave_cmd",
    "cli",
    "mcp",
)
SIGRITY_LAYERS: tuple[str, ...] = (
    "sigrity_tcl",
    "clarity_tcl",
    "celsius_tcl",
    "spd_format",
    "amm_python",
    "clarity_python",
    "sda_tcl",
    "cli",
    "commander_json",
    "pspice_netlist",
    "t2b_format",
)
ADS_LAYERS: tuple[str, ...] = (
    "ads_python_de",
    "ads_dataset",
    "ads_dds",
    "ads_hsd",
    "ads_emtools",
    "ael",
    "netlist",
    "momentum",
    "linecalc",
    "xxpro",
    "tcd",
    "vendor_mcp",
    "cli",
)
CST_LAYERS: tuple[str, ...] = (
    "vba_3d",
    "vba_des",
    "vba_pcb",
    "python_interface",
    "python_results",
    "python_eda",
    "idem_cli",
    "sax_basic",
    "cli",
    "fest3d",
    "spark3d",
    "opera",
)

ANSYS_PYTHON_LAYERS: frozenset[str] = frozenset({"pyaedt", "pyedb"})
SIGRITY_PYTHON_LAYERS: frozenset[str] = frozenset(
    {"amm_python", "clarity_python"}
)
ADS_PYTHON_LAYERS: frozenset[str] = frozenset({
    "ads_python_de",
    "ads_dataset",
    "ads_dds",
    "ads_hsd",
    "ads_emtools",
    "xxpro",
    "tcd",
})
CST_PYTHON_LAYERS: frozenset[str] = frozenset({
    "python_interface",
    "python_results",
    "python_eda",
})
CST_VBA_LAYERS: frozenset[str] = frozenset({
    "vba_3d",
    "vba_des",
    "vba_pcb",
})
ALL_PYTHON_LAYERS: frozenset[str] = (
    ANSYS_PYTHON_LAYERS
    | SIGRITY_PYTHON_LAYERS
    | ADS_PYTHON_LAYERS
    | CST_PYTHON_LAYERS
)

VALID_LAYERS: tuple[str, ...] = (
    "pyaedt",
    "pyedb",
    "dotnet_edb",
    "com",
    "siwave_cmd",
    "cli",
    "mcp",
    "sigrity_tcl",
    "clarity_tcl",
    "celsius_tcl",
    "spd_format",
    "amm_python",
    "clarity_python",
    "sda_tcl",
    "commander_json",
    "pspice_netlist",
    "t2b_format",
    "ads_python_de",
    "ads_dataset",
    "ads_dds",
    "ads_hsd",
    "ads_emtools",
    "ael",
    "netlist",
    "momentum",
    "linecalc",
    "xxpro",
    "tcd",
    "vendor_mcp",
    "vba_3d",
    "vba_des",
    "vba_pcb",
    "python_interface",
    "python_results",
    "python_eda",
    "idem_cli",
    "sax_basic",
    "fest3d",
    "spark3d",
    "opera",
)

ANSYS_SOLVERS: tuple[str, ...] = (
    "hfss",
    "hfss3dlayout",
    "q3d",
    "q2d",
    "maxwell",
    "circuit",
    "icepak",
    "siwave",
    "edb",
    "emit",
    "twinbuilder",
    "mechanical",
    "rmxprt",
    "common",
)
SIGRITY_SOLVERS: tuple[str, ...] = (
    "powerdc",
    "powersi",
    "clarity3d_layout",
    "clarity3d_workbench",
    "clarity3d_transient",
    "powertree",
    "optimize_pi",
    "xtractim",
    "xcitepi",
    "broadband_spice",
    "celsius",
    "pspice",
    "extracta",
    "t2b",
    "spdgen",
    "common",
)
ADS_SOLVERS: tuple[str, ...] = (
    "circuit",
    "momentum",
    "fem",
    "channel_sim",
    "common",
)
CST_SOLVERS: tuple[str, ...] = (
    "time_domain",
    "frequency_domain",
    "eigenmode",
    "integral_equation",
    "asymptotic",
    "circuit",
    "pcb",
    "idem",
    "common",
)
VALID_SOLVERS: tuple[str, ...] = (
    "hfss",
    "hfss3dlayout",
    "q3d",
    "q2d",
    "maxwell",
    "circuit",
    "icepak",
    "siwave",
    "edb",
    "emit",
    "twinbuilder",
    "mechanical",
    "rmxprt",
    "common",
    "powerdc",
    "powersi",
    "clarity3d_layout",
    "clarity3d_workbench",
    "clarity3d_transient",
    "powertree",
    "optimize_pi",
    "xtractim",
    "xcitepi",
    "broadband_spice",
    "celsius",
    "pspice",
    "extracta",
    "t2b",
    "spdgen",
    "momentum",
    "fem",
    "channel_sim",
    "time_domain",
    "frequency_domain",
    "eigenmode",
    "integral_equation",
    "asymptotic",
    "pcb",
    "idem",
)

VALID_VERIFIED_VALUES: tuple[str, ...] = (
    "live-verified",
    "doc-only",
    "NOT verified",
)
VERIFIED_ALIASES: Mapping[str, str] = MappingProxyType({
    "live-verified": "live-verified",
    "live_verified": "live-verified",
    "live": "live-verified",
    "verified": "live-verified",
    "doc-only": "doc-only",
    "doc_only": "doc-only",
    "doc": "doc-only",
    "docs": "doc-only",
    "untested": "doc-only",
    "not verified": "NOT verified",
    "not_verified": "NOT verified",
    "not-verified": "NOT verified",
    "unverified": "NOT verified",
})

ANSYS_LAYER_ALIASES: Mapping[str, str] = MappingProxyType({
    "aedt": "pyaedt",
    "py_aedt": "pyaedt",
    "ansys.aedt.core": "pyaedt",
    "py_edb": "pyedb",
    "ansys.edb.core": "pyedb",
    "dotnet": "dotnet_edb",
    ".net": "dotnet_edb",
    "net": "dotnet_edb",
    "edb_dotnet": "dotnet_edb",
    "dotnet_api": "dotnet_edb",
    "vbscript": "com",
    "vb": "com",
    "aedt_com": "com",
    "com_api": "com",
    "siwave_command": "siwave_cmd",
    "siwave_script": "siwave_cmd",
    "siwave_exec": "siwave_cmd",
    "batch": "cli",
    "batch_cli": "cli",
    "command_line": "cli",
})
ANSYS_LAYER_UMBRELLAS: Mapping[str, frozenset[str]] = MappingProxyType({
    "python": ANSYS_PYTHON_LAYERS,
    "py": ANSYS_PYTHON_LAYERS,
})
ANSYS_SOLVER_ALIASES: Mapping[str, str] = MappingProxyType({
    "hfss3d": "hfss",
    "q2dextractor": "q2d",
    "pyedb": "edb",
    "dotnet_edb": "edb",
    "hfss_3d_layout": "hfss3dlayout",
    "hfss3d_layout": "hfss3dlayout",
    "hfss_3dlayout": "hfss3dlayout",
    "3d_layout": "hfss3dlayout",
    "3dlayout": "hfss3dlayout",
    "h3dl": "hfss3dlayout",
    "q3d_extractor": "q3d",
    "q3dextractor": "q3d",
    "q2d_extractor": "q2d",
    "2d_extractor": "q2d",
    "2dextractor": "q2d",
    "maxwell2d": "maxwell",
    "maxwell3d": "maxwell",
    "maxwell_2d": "maxwell",
    "maxwell_3d": "maxwell",
    "nexxim": "circuit",
    "circuit_designer": "circuit",
    "aedt_circuit": "circuit",
    "si_wave": "siwave",
    "aedb": "edb",
    "twin_builder": "twinbuilder",
    "simplorer": "twinbuilder",
    "aedt_mechanical": "mechanical",
    "rmxprt_design": "rmxprt",
})

SIGRITY_LAYER_ALIASES: Mapping[str, str] = MappingProxyType({
    "sigrity_tcl": "sigrity_tcl",
    "sigrity": "sigrity_tcl",
    "tcl": "sigrity_tcl",
    "layout_tcl": "sigrity_tcl",
    "clarity_tcl": "clarity_tcl",
    "clarity": "clarity_tcl",
    "clarity3d_tcl": "clarity_tcl",
    "celsius_tcl": "celsius_tcl",
    "celsius": "celsius_tcl",
    "spd_format": "spd_format",
    "spd": "spd_format",
    ".spd": "spd_format",
    "spdformat": "spd_format",
    "amm_python": "amm_python",
    "amm": "amm_python",
    "python": "amm_python",
    "py": "amm_python",
    "powertree_python": "amm_python",
    "clarity_python": "clarity_python",
    "clarity3d_python": "clarity_python",
    "clarity3d_api": "clarity_python",
    "cmsa3d": "clarity_python",
    "cmsaoptimality": "clarity_python",
    "sda_tcl": "sda_tcl",
    "sda": "sda_tcl",
    "sdareliability": "sda_tcl",
    "cli": "cli",
    "batch_cli": "cli",
    "batch": "cli",
    "commander_json": "commander_json",
    "commander": "commander_json",
    "json": "commander_json",
    "celsius_ec_json": "commander_json",
    "pspice_netlist": "pspice_netlist",
    "pspice": "pspice_netlist",
    "netlist": "pspice_netlist",
    "spice": "pspice_netlist",
    "t2b_format": "t2b_format",
    "t2b": "t2b_format",
    ".t2b": "t2b_format",
})
SIGRITY_LAYER_UMBRELLAS: Mapping[str, frozenset[str]] = MappingProxyType({
    "python": SIGRITY_PYTHON_LAYERS,
    "py": SIGRITY_PYTHON_LAYERS,
})
SIGRITY_SOLVER_ALIASES: Mapping[str, str] = MappingProxyType({
    "powerdc": "powerdc",
    "pdc": "powerdc",
    "powersi": "powersi",
    "psi": "powersi",
    "clarity3d_layout": "clarity3d_layout",
    "clarity3dlayout": "clarity3d_layout",
    "clarity_layout": "clarity3d_layout",
    "3dfemextraction": "clarity3d_layout",
    "clarity3d_workbench": "clarity3d_workbench",
    "clarity3dworkbench": "clarity3d_workbench",
    "clarity_workbench": "clarity3d_workbench",
    "clarity3d": "clarity3d_workbench",
    "clarity3d_transient": "clarity3d_transient",
    "clarity3dtransient": "clarity3d_transient",
    "clarity_transient": "clarity3d_transient",
    "fdtd": "clarity3d_transient",
    "fdtddesigner": "clarity3d_transient",
    "transient": "clarity3d_transient",
    "powertree": "powertree",
    "power_tree": "powertree",
    "ptree": "powertree",
    "ptc": "powertree",
    "pwt": "powertree",
    "amlibgen": "powertree",
    "optimize_pi": "optimize_pi",
    "optimizepi": "optimize_pi",
    "opi": "optimize_pi",
    "xtractim": "xtractim",
    "xim": "xtractim",
    "xcitepi": "xcitepi",
    "xpi": "xcitepi",
    "xcitepicon": "xcitepi",
    "broadband_spice": "broadband_spice",
    "broadbandspice": "broadband_spice",
    "bbs": "broadband_spice",
    "bbscon": "broadband_spice",
    "celsius": "celsius",
    "celsius3d": "celsius",
    "celsiuscfd": "celsius",
    "celsiusec": "celsius",
    "commander": "celsius",
    "thermal": "celsius",
    "pspice": "pspice",
    "extracta": "extracta",
    "brd2spd": "extracta",
    "spdlinks": "extracta",
    "translator": "extracta",
    "translators": "extracta",
    "t2b": "t2b",
    "ibis": "t2b",
    "transistor2behavioral": "t2b",
    "spdgen": "spdgen",
    "speedem": "spdgen",
    "speed2000": "spdgen",
    "common": "common",
    "layoutworkbench": "common",
    "cda": "common",
})
SIGRITY_EXPANDED_SOLVERS: Mapping[str, frozenset[str]] = MappingProxyType({
    "clarity3d_workbench": frozenset(
        {"clarity3d_workbench", "clarity3d_transient", "common"}
    ),
    "powersi": frozenset({"powersi", "xcitepi", "spdgen", "common"}),
    "extracta": frozenset({"extracta", "spdgen", "common"}),
})

ADS_LAYER_ALIASES: Mapping[str, str] = MappingProxyType({
    "de": "ads_python_de",
    "python_de": "ads_python_de",
    "db_uu": "ads_python_de",
    "subst": "ads_python_de",
    "edatoolbox": "ads_python_de",
    "ann": "ads_python_de",
    "dataset": "ads_dataset",
    "datatools": "ads_dataset",
    "dds": "ads_dds",
    "data_display": "ads_dds",
    "hsd": "ads_hsd",
    "emtools": "ads_emtools",
    "hpeesofsim": "netlist",
    "spice": "netlist",
    "ckt": "netlist",
    "mom": "momentum",
    "momengine": "momentum",
    "cild": "linecalc",
    "linedesigner": "linecalc",
    "empro": "xxpro",
    "sipro": "xxpro",
    "pipro": "xxpro",
    "rfpro": "xxpro",
    "mcp": "vendor_mcp",
    "ads_mcp": "vendor_mcp",
    "xxpro_mcp": "vendor_mcp",
    "tcd_mcp": "vendor_mcp",
    "ads-mcp": "vendor_mcp",
    "xxpro-mcp": "vendor_mcp",
    "tcd-mcp": "vendor_mcp",
    "batch": "cli",
})
ADS_LAYER_UMBRELLAS: Mapping[str, frozenset[str]] = MappingProxyType({
    "python": ADS_PYTHON_LAYERS,
    "py": ADS_PYTHON_LAYERS,
})
ADS_SOLVER_ALIASES: Mapping[str, str] = MappingProxyType({
    "hpeesofsim": "circuit",
    "sp": "circuit",
    "sparam": "circuit",
    "hb": "circuit",
    "tran": "circuit",
    "transient": "circuit",
    "ac": "circuit",
    "dc": "circuit",
    "mom": "momentum",
    "momengine": "momentum",
    "planar_em": "momentum",
    "rfpro": "fem",
    "sipro": "fem",
    "pipro": "fem",
    "empro": "fem",
    "3d_em": "fem",
    "channelsim": "channel_sim",
    "bussim": "channel_sim",
    "ami": "channel_sim",
    "ibis": "channel_sim",
    "ibis_ami": "channel_sim",
    "ddr": "channel_sim",
    "serdes": "channel_sim",
})

CST_LAYER_ALIASES: Mapping[str, str] = MappingProxyType({
    "vba": "vba_3d",
    "history": "vba_3d",
    "add_to_history": "vba_3d",
    "mws": "vba_3d",
    "3d": "vba_3d",
    "vba3d": "vba_3d",
    "exp_hf": "vba_3d",
    "des": "vba_des",
    "ds": "vba_des",
    "design_studio": "vba_des",
    "schematic": "vba_des",
    "vbades": "vba_des",
    "pcbs": "vba_pcb",
    "pcb_vba": "vba_pcb",
    "pcb_studio": "vba_pcb",
    "vbapcb": "vba_pcb",
    "interface": "python_interface",
    "de": "python_interface",
    "cst_interface": "python_interface",
    "cst.interface": "python_interface",
    "units": "python_interface",
    "cst.units": "python_interface",
    "results": "python_results",
    "cst_results": "python_results",
    "cst.results": "python_results",
    "asymptotic_py": "python_results",
    "cst.asymptotic": "python_results",
    "radar": "python_results",
    "cst.radar": "python_results",
    "eda": "python_eda",
    "pcb_api": "python_eda",
    "geometry2d": "python_eda",
    "cst_eda": "python_eda",
    "cst.eda": "python_eda",
    "idem": "idem_cli",
    "idemmp": "idem_cli",
    "sax": "sax_basic",
    "saxbasic": "sax_basic",
    "winwrap": "sax_basic",
    "com": "sax_basic",
    "ole": "sax_basic",
    "batch": "cli",
    "cst_de": "cli",
    "antenna_magus": "cli",
    "antennamagus": "cli",
    "magus": "cli",
    "wasp_net": "cli",
    "operapy": "opera",
})
CST_LAYER_UMBRELLAS: Mapping[str, frozenset[str]] = MappingProxyType({
    "python": CST_PYTHON_LAYERS,
    "py": CST_PYTHON_LAYERS,
    "vba": CST_VBA_LAYERS,
})
CST_LAYER_UMBRELLA_FALLBACKS: Mapping[str, frozenset[str]] = MappingProxyType({
    "python": CST_PYTHON_LAYERS | frozenset({"opera"}),
    "py": CST_PYTHON_LAYERS | frozenset({"opera"}),
    "vba": CST_VBA_LAYERS | frozenset({"sax_basic"}),
})
CST_SOLVER_ALIASES: Mapping[str, str] = MappingProxyType({
    "t": "time_domain",
    "t_solver": "time_domain",
    "td": "time_domain",
    "transient": "time_domain",
    "fit": "time_domain",
    "tlm": "time_domain",
    "wakefield": "time_domain",
    "pic": "time_domain",
    "f": "frequency_domain",
    "f_solver": "frequency_domain",
    "fd": "frequency_domain",
    "fem": "frequency_domain",
    "harmonic": "frequency_domain",
    "tetrahedral": "frequency_domain",
    "e": "eigenmode",
    "e_solver": "eigenmode",
    "eigen": "eigenmode",
    "cavity": "eigenmode",
    "i": "integral_equation",
    "i_solver": "integral_equation",
    "ie": "integral_equation",
    "mlfmm": "integral_equation",
    "mom": "integral_equation",
    "multilayer": "integral_equation",
    "a": "asymptotic",
    "a_solver": "asymptotic",
    "sbr": "asymptotic",
    "ray": "asymptotic",
    "ray_tracing": "asymptotic",
    "rcs": "asymptotic",
    "ds": "circuit",
    "des": "circuit",
    "design_studio": "circuit",
    "schematic": "circuit",
    "spice": "circuit",
    "ibis": "circuit",
    "ami": "circuit",
    "eye": "circuit",
    "pcbs": "pcb",
    "pcb_studio": "pcb",
    "si_td": "pcb",
    "sitd": "pcb",
    "si_fd": "pcb",
    "pi": "pcb",
    "pi_solver": "pcb",
    "irdr": "pcb",
    "ir_drop": "pcb",
    "2d_tl": "pcb",
    "idemmp": "idem",
    "macromodel": "idem",
    "vector_fitting": "idem",
    "passivity": "idem",
})

CORE_EM_SOLVERS: frozenset[str] = frozenset({
    "hfss",
    "hfss3dlayout",
    "q3d",
    "q2d",
    "maxwell",
    "circuit",
    "icepak",
    "siwave",
    "edb",
    "common",
})
NON_CORE_SOLVER_TOKENS: frozenset[str] = frozenset({
    "emit",
    "twinbuilder",
    "twin_builder",
    "simplorer",
    "mechanical",
    "rmxprt",
    "filtersolution",
    "filtersolutions",
    "fea",
})

_VENDOR_REDUNDANT_TOKENS: Mapping[str, frozenset[str]] = MappingProxyType({
    "ansys": frozenset({"ansys"}),
    "aedt": frozenset({"ansys", "aedt"}),
    "pyedb": frozenset({"ansys", "pyedb"}),
    "sigrity": frozenset({"sigrity", "cadence"}),
    "ads": frozenset({"ads", "keysight"}),
    "cst": frozenset({"cst", "studio", "simulia"}),
    "allegro": frozenset({"allegro", "cadence"}),
    "snps": frozenset({"snps", "synopsys"}),
})

# Global frozen BM25F & Stage 2 rerank weights (validated via 5-fold CV;
# zero per-query rules).
_BM25_K1 = 1.2
_V2_FIELD_WEIGHTS: tuple[float, float, float, float] = (3.0, 1.0, 1.4, 1.0)
_V2_FIELD_B: tuple[float, float, float, float] = (0.65, 0.60, 0.45, 0.65)
_V1_FIELD_WEIGHTS: tuple[float, float, float] = (2.2, 1.2, 1.0)
_V1_FIELD_B: tuple[float, float, float] = (0.55, 0.45, 0.60)
_W_SYNONYM = 0.35
_W_LEGACY_SYNONYM = 0.0
_W_SYN_COV = 0.38
_W_SYN_IDF_CAP = 0.65
_W_MORPH = 0.78
_W_EDIT1 = 0.85
_W_ACRONYM = 0.75
_W_CONCEPT_BONUS = 0.50
_W_BOUND_MULTIWORD_CONCEPT = 1.00
_W_BOUND_COMPONENT_SCALE = 0.30
_W_PURPOSE_ONLY_PENALTY = 1.50
_W_COV = 2.5
_W_JOIN = 0.50
_W_PROX_UNORD = 0.45
_W_PROX_ORD = 0.12
_W_INTENT_VENDOR = 3.2
_W_INTENT_SOLVER = 1.6
_W_INTENT_LAYER = 4.5
_W_EXACT_FILTER = 0.60
_W_CANONICAL_SURFACE = 3.00
_W_NON_CORE = 1.50
_W_CLASS_CTOR_PENALTY = 3.50
_W_CONCRETE_SOLVER = 0.30
_W_VERIFIED_LIVE = 0.22
_W_VERIFIED_NOT = -0.35
_HIGH_CONF_MARGIN = 1.12
_STAGE1_CAP = 500
_STAGE2_CAP = 200
_FAMILY_TOP5_CAP = 2
_CST_CLASS_TOP5_CAP = 4
_LOW_CONF_MAX_RESULTS = 3

# Secondary scripting surfaces penalized gently only when no layer filter or
# lexicon layer cue requests them (neutral against other vendors in cross-vendor
# search, while preferring primary Python APIs on equivalent Ansys symbols).
_SECONDARY_ANSYS_LAYERS: frozenset[str] = frozenset({
    "com",
    "dotnet_edb",
    "siwave_cmd",
    "cli",
})
_NICHE_ADDON_LAYERS: Mapping[str, frozenset[str]] = MappingProxyType({
    "cst": frozenset({"opera", "fest3d", "spark3d"}),
    "ads": frozenset({"vendor_mcp", "tcd"}),
})


# ---------------------------------------------------------------------------
# Codec, tokenizer, and Schema 1.4 metadata helpers (parity with refiner)
# ---------------------------------------------------------------------------
def build_default_lexicon() -> dict[str, Any]:
  """Returns a fresh JSON-serializable 6-table default lexicon."""
  return {
      "version": LEXICON_VERSION,
      "compound_concepts": dict(sorted(DEFAULT_COMPOUND_CONCEPTS.items())),
      "synonyms": {k: list(v) for k, v in sorted(DEFAULT_SYNONYMS.items())},
      "compound_splits": {
          k: list(v) for k, v in sorted(DEFAULT_COMPOUND_SPLITS.items())
      },
      "stopwords": list(STOPWORDS),
      "intents": {
          "vendor": dict(sorted(DEFAULT_INTENT_VENDORS.items())),
          "solver": dict(sorted(DEFAULT_INTENT_SOLVERS.items())),
          "layer": dict(sorted(DEFAULT_INTENT_LAYERS.items())),
      },
  }


def compile_compound_concepts(
    compound_concepts: Mapping[str, str] | None = None,
) -> dict[str, re.Pattern[str]]:
  """Compiles `compound_concepts` token -> regex mappings."""
  if not compound_concepts:
    return dict(_get_default_compiled_concepts())
  return {
      tok: re.compile(pat, re.IGNORECASE)
      for tok, pat in compound_concepts.items()
  }


def singularize_token(word: str) -> str:
  """Returns a deterministic singular form for an English or API token."""
  if len(word) <= 3 or word in NO_SINGULAR:
    return word
  irr = IRREGULAR_SINGULAR.get(word)
  if irr is not None:
    return irr
  if word.endswith("ies") and len(word) > 4:
    return word[:-3] + "y"
  if word.endswith(("ches", "shes", "xes", "zes", "sses")) and len(word) > 4:
    return word[:-2]
  if word.endswith("s") and not word.endswith(("ss", "us", "is")):
    return word[:-1]
  return word


def split_camel_token(word: str) -> tuple[str, ...]:
  """Splits CamelCase or acronym-prefixed words into lowercase sub-tokens."""
  parts = _CAMEL_PART_RE.findall(word)
  if len(parts) <= 1:
    return ()
  return tuple(p.lower() for p in parts if len(p) >= 2)


def _expand_ident_for_concepts(text: str) -> str:
  """Expands `snake_case` and `CamelCase` boundaries for concept regexes."""
  expanded = text.replace("_", " ")
  if any(ch.isupper() for ch in expanded):
    expanded = _CAMEL_SEP_RE.sub(" ", expanded)
  return expanded


def extract_compound_concepts(
    text: str,
    compiled_concepts: Mapping[str, re.Pattern[str]] | None = None,
) -> list[str]:
  """Returns sorted bound compound concept tokens matching `text`."""
  if not text:
    return []
  compiled = compiled_concepts or _get_default_compiled_concepts()
  expanded = _expand_ident_for_concepts(text)
  check_expanded = expanded != text
  matched: list[str] = []
  for tok, rx in compiled.items():
    if rx.search(text) or (check_expanded and rx.search(expanded)):
      matched.append(tok)
  matched.sort()
  return matched


def tokenize_field(
    text: str,
    lexicon: Mapping[str, Any] | None = None,
    *,
    include_ident_chunks: bool = True,
    include_concepts: bool = True,
    include_synonyms: bool = False,
    compiled_concepts: Mapping[str, re.Pattern[str]] | None = None,
) -> tuple[dict[str, int], int]:
  """Extracts term frequencies and token length for one document field."""
  counts: dict[str, int] = {}
  if not text:
    return counts, 0
  if "(doc:" in text:
    text = _DOC_URI_RE.sub("", text)

  stopwords = (
      frozenset(lexicon["stopwords"])
      if lexicon and "stopwords" in lexicon
      else _STOPWORD_SET
  )
  compound_splits = (
      lexicon["compound_splits"]
      if lexicon and "compound_splits" in lexicon
      else DEFAULT_COMPOUND_SPLITS
  )
  synonyms = (
      lexicon["synonyms"]
      if lexicon and "synonyms" in lexicon
      else DEFAULT_SYNONYMS
  )

  def bump(tok: str, inc: int = 1) -> None:
    if len(tok) >= 2:
      counts[tok] = counts.get(tok, 0) + inc

  if include_concepts:
    if compiled_concepts is None and lexicon and "compound_concepts" in lexicon:
      compiled_concepts = compile_compound_concepts(
          lexicon["compound_concepts"]
      )
    for c_tok in extract_compound_concepts(text, compiled_concepts):
      counts[c_tok] = counts.get(c_tok, 0) + 2

  if include_ident_chunks:
    for m in _IDENT_CHUNK_RE.finditer(text):
      joined = re.sub(r"[_-]+", "", m.group(0)).lower()
      if 3 <= len(joined) <= 40:
        bump(joined, 1)

  doc_len = 0
  for w in _WORD_RE.findall(text):
    wl = w.lower()
    if len(wl) < 2 or wl in stopwords:
      continue
    subs = split_camel_token(w)
    if len(subs) > 1:
      doc_len += max(1, sum(1 for sub in subs if sub not in stopwords))
    else:
      doc_len += 1
    bump(wl, 1)
    sing = singularize_token(wl)
    if sing != wl:
      bump(sing, 1)
    for comp in compound_splits.get(sing, ()):
      bump(comp, 1)
    if include_synonyms:
      for syn in synonyms.get(sing, ()):
        counts.setdefault(syn, 1)
    for sub in subs:
      if sub != wl:
        bump(sub, 1)
        sub_s = singularize_token(sub)
        if sub_s != sub:
          bump(sub_s, 1)
        for comp in compound_splits.get(sub_s, ()):
          bump(comp, 1)
        if include_synonyms:
          for syn in synonyms.get(sub_s, ()):
            counts.setdefault(syn, 1)

  return counts, max(1, doc_len)


def tokenize_query(
    query: str,
    lexicon: Mapping[str, Any] | None = None,
    *,
    compiled_concepts: Mapping[str, re.Pattern[str]] | None = None,
) -> dict[str, Any]:
  """Tokenizes a query identically to the Schema 1.4 index contract."""
  q_clean = re.sub(
      r"\[optional\]", " ", query or "", flags=re.IGNORECASE
  ).strip()
  if _TRAILING_QUESTION_RE.match(q_clean):
    q_clean = q_clean.rstrip("?").strip() or q_clean

  stopwords = (
      frozenset(lexicon["stopwords"])
      if lexicon and "stopwords" in lexicon
      else _STOPWORD_SET
  )
  compound_splits = (
      lexicon["compound_splits"]
      if lexicon and "compound_splits" in lexicon
      else DEFAULT_COMPOUND_SPLITS
  )
  synonyms = (
      lexicon["synonyms"]
      if lexicon and "synonyms" in lexicon
      else DEFAULT_SYNONYMS
  )
  if compiled_concepts is None:
    if lexicon and "compound_concepts" in lexicon:
      compiled_concepts = compile_compound_concepts(
          lexicon["compound_concepts"]
      )
    else:
      compiled_concepts = _get_default_compiled_concepts()

  compound_tokens: list[str] = []
  masked_query = q_clean
  for c_tok, rx in compiled_concepts.items():
    if rx.search(q_clean):
      compound_tokens.append(c_tok)
      masked_query = rx.sub(" ", masked_query)
  compound_tokens.sort()

  raw_counts, _ = tokenize_field(
      masked_query,
      lexicon=lexicon,
      include_ident_chunks=True,
      include_concepts=False,
      include_synonyms=False,
  )
  fallback_counts, _ = tokenize_field(
      q_clean,
      lexicon=lexicon,
      include_ident_chunks=True,
      include_concepts=False,
      include_synonyms=False,
  )

  syn_tokens: dict[str, list[str]] = {}
  for w in _WORD_RE.findall(q_clean):
    wl = w.lower()
    if len(wl) < 2 or wl in stopwords:
      continue
    sing = singularize_token(wl)
    targets: set[str] = set()
    for comp in compound_splits.get(sing, ()):
      targets.add(comp)
    for syn in synonyms.get(sing, ()):
      targets.add(syn)
    for sub in split_camel_token(w):
      sub_s = singularize_token(sub)
      for comp in compound_splits.get(sub_s, ()):
        targets.add(comp)
      for syn in synonyms.get(sub_s, ()):
        targets.add(syn)
    if targets:
      syn_tokens[sing] = sorted(targets)

  return {
      "clean_query": q_clean,
      "compound_tokens": compound_tokens,
      "raw_tokens": sorted(raw_counts),
      "fallback_tokens": sorted(fallback_counts),
      "synonym_tokens": syn_tokens,
  }


def encode_uvarint(value: int, out: bytearray) -> None:
  """Appends an unsigned LEB128 varint for non-negative `value` into `out`."""
  if value < 0:
    raise ValueError(f"uvarint requires non-negative value, got {value}")
  while value >= 0x80:
    out.append((value & 0x7F) | 0x80)
    value >>= 7
  out.append(value)


def decode_uvarint(
    buf: bytes | bytearray | memoryview, pos: int
) -> tuple[int, int]:
  """Decodes one unsigned LEB128 varint starting at `pos`."""
  result = 0
  shift = 0
  buf_len = len(buf)
  while pos < buf_len:
    byte_val = buf[pos]
    pos += 1
    result |= (byte_val & 0x7F) << shift
    if not (byte_val & 0x80):
      return result, pos
    shift += 7
    if shift > 63:
      raise ValueError("uvarint overflow (> 64 bits)")
  raise ValueError("truncated uvarint buffer")


def pack_field_tf(cn: int, cs: int, cm: int, cp: int) -> int:
  """Packs 4 field TF counts (clamped 0..3) into an 8-bit integer."""
  return (
      (min(3, max(0, cn)) << 6)
      | (min(3, max(0, cs)) << 4)
      | (min(3, max(0, cm)) << 2)
      | min(3, max(0, cp))
  )


def unpack_field_tf(packed: int) -> tuple[int, int, int, int]:
  """Unpacks `(cn, cs, cm, cp)` from an 8-bit `pack_field_tf` integer."""
  return (
      (packed >> 6) & 3,
      (packed >> 4) & 3,
      (packed >> 2) & 3,
      packed & 3,
  )


def encode_hex_postings(postings: Sequence[tuple[int, int]]) -> str:
  """Encodes sorted `(doc_id, packed_field_tf)` pairs into lowercase hex."""
  buf = bytearray()
  prev_doc_id = 0
  for doc_id, packed_tf in postings:
    if doc_id < prev_doc_id:
      raise ValueError(
          f"postings must be sorted by doc_id: {doc_id} < {prev_doc_id}"
      )
    encode_uvarint(doc_id - prev_doc_id, buf)
    encode_uvarint(packed_tf, buf)
    prev_doc_id = doc_id
  return buf.hex()


def decode_hex_postings(hex_str: str) -> list[tuple[int, int]]:
  """Decodes a `hex_dv_v1` posting string into `(doc_id, packed_field_tf)`."""
  if not hex_str:
    return []
  raw = bytes.fromhex(hex_str)
  out: list[tuple[int, int]] = []
  pos = 0
  doc_id = 0
  raw_len = len(raw)
  while pos < raw_len:
    delta, pos = decode_uvarint(raw, pos)
    packed_tf, pos = decode_uvarint(raw, pos)
    doc_id += delta
    out.append((doc_id, packed_tf))
  return out


def _decode_hex_postings_compact(
    hex_str: str,
) -> tuple[array.array[int], bytes]:
  """Fast compact decoder into parallel `(doc_ids, packed_tfs)` arrays."""
  if not hex_str:
    return array.array("I"), b""
  raw = bytes.fromhex(hex_str)
  doc_ids = array.array("I")
  tfs = bytearray()
  pos = 0
  doc_id = 0
  raw_len = len(raw)
  append_id = doc_ids.append
  append_tf = tfs.append
  while pos < raw_len:
    b = raw[pos]
    pos += 1
    if b < 0x80:
      delta = b
    else:
      delta = b & 0x7F
      shift = 7
      while True:
        b = raw[pos]
        pos += 1
        delta |= (b & 0x7F) << shift
        if b < 0x80:
          break
        shift += 7
    tb = raw[pos]
    pos += 1
    if tb >= 0x80:
      tb_val = tb & 0x7F
      shift = 7
      while True:
        tb = raw[pos]
        pos += 1
        tb_val |= (tb & 0x7F) << shift
        if tb < 0x80:
          break
        shift += 7
      tb = tb_val
    doc_id += delta
    append_id(doc_id)
    append_tf(tb & 0xFF)
  return doc_ids, bytes(tfs)


def encode_dl_hex(dl_quads: Sequence[tuple[int, int, int, int]]) -> str:
  """Encodes per-document 4-field length tuples into lowercase hex bytes."""
  buf = bytearray(len(dl_quads) * 4)
  for idx, (dn, ds, dm, dp) in enumerate(dl_quads):
    base = idx * 4
    buf[base] = min(255, max(0, dn))
    buf[base + 1] = min(255, max(0, ds))
    buf[base + 2] = min(255, max(0, dm))
    buf[base + 3] = min(255, max(0, dp))
  return buf.hex()


def decode_dl_hex(hex_str: str) -> bytes:
  """Decodes a hex-encoded 4-byte-per-doc length array."""
  return bytes.fromhex(hex_str) if hex_str else b""


def _parse_cst_header_object(sig_s: str) -> str:
  """Extracts `<Obj>` from CST `<Obj> Object` or `With <Obj> [...] End With`."""
  if sig_s.endswith(" Object") and not any(
      ch in sig_s for ch in ("(", ".", ">")
  ):
    cand = sig_s[: -len(" Object")].strip()
    if cand and len(cand.split()) <= 3:
      return cand
  if sig_s.startswith("With ") and sig_s.endswith(" End With"):
    cand = sig_s[5 : -len(" End With")].strip()
    if cand.endswith(" ..."):
      cand = cand[:-4].strip()
    elif cand.endswith("..."):
      cand = cand[:-3].strip()
    if cand and len(cand.split()) <= 3:
      return cand
  return ""


def is_prose_heading(vendor: str, mod: str, sig: str) -> bool:
  """Unified classifier tagging whether `sig` is a doc heading (`kind=doc`)."""
  sig_s = sig.strip()
  if vendor == "sigrity":
    if (
        mod.startswith(("Cadence Sigrity (", ".spd Format"))
        and " " in sig_s
        and "::" not in sig_s
        and not sig_s.startswith(("-", "."))
    ):
      if "=" in sig_s or "<" in sig_s:
        return False
      if _C11_BARE_SIGRITY_RE.match(sig_s):
        return False
      return True
    if (
        mod.startswith("Cadence Sigrity Tcl (CelsiusCFD")
        and len(sig_s.split()) >= 3
        and not any(
            ch in sig_s
            for ch in ("(", ")", "::", "_", "/", "=", "[", "]", ".", "<", ":")
        )
        and not sig_s.startswith("-")
        and not _C11_BARE_SIGRITY_RE.match(sig_s)
        and sig_s[0].isupper()
    ):
      return True
    return False

  if vendor == "ads":
    if (
        mod.startswith("Keysight ADS (")
        and not sig_s.startswith("-")
        and " -" not in sig_s
    ):
      return True
    if (
        not mod.startswith((
            "Python (",
            "MCP (",
            "Batch CLI",
            "ADS CLI",
            "AEL",
            "LineCalc AEL",
            "ADS DDS",
            "Momentum",
            "SPICE Model Generator",
            "hpeesofsim",
        ))
        and not any(
            ch in sig_s
            for ch in (
                "(",
                ")",
                "::",
                "_",
                "/",
                "=",
                "[",
                "]",
                ":",
                ".",
                "-",
                "<",
                "#",
            )
        )
        and len(sig_s.split()) >= 2
    ):
      return True
    return False

  if vendor == "cst":
    if _parse_cst_header_object(sig_s) or (
        sig_s.startswith("With ") and sig_s.endswith(" End With")
    ):
      return False
    if " > " in sig_s or (
        mod.startswith(_CST_DOC_MODULE_PREFIXES)
        and "(" not in sig_s
        and not sig_s.startswith(("-", "."))
        and "." not in sig_s
    ):
      return True
    if (
        mod.startswith("CST (")
        and not any(
            ch in sig_s for ch in ("(", ")", "::", "_", "=", "[", "]", ".", '"')
        )
        and len(sig_s.split()) >= 2
    ):
      return True
    return False

  if mod.startswith(("Batch CLI", "Allegro CLI")):
    return False
  if any(ch in sig_s for ch in ("(", ")", "::", "_", "/", "=", "[", "]", "<")):
    return False
  words = sig_s.split()
  return len(words) >= 4 and any(w.lower() in _PROSE_FUNC_WORDS for w in words)


def extract_callable_names(sig: str) -> tuple[str, str, str]:
  """Extracts `(head_str, full_callable_lower, leaf_callable_lower)`."""
  s = sig.strip()
  first, _, rest = s.partition(" ")
  if first in _PY_PREFIXES and rest:
    s = rest.strip()
  cst_obj = _parse_cst_header_object(s)
  if cst_obj:
    obj_l = cst_obj.lower()
    return cst_obj, obj_l, obj_l
  if s.startswith("<"):
    m_xml = re.match(r"^<\s*/?\s*([A-Za-z_][A-Za-z0-9_.:-]*)", s)
    if m_xml:
      tag = m_xml.group(1)
      tag_l = tag.lower()
      return tag, tag_l, re.split(r"[.:/]+", tag_l)[-1]
  head = re.split(r"[\(\[\s<]", s, maxsplit=1)[0].rstrip(":.,;")
  if "::" in head:
    parts = s.split()
    if (
        len(parts) >= 2
        and not parts[1].startswith("-")
        and re.match(r"^[A-Za-z0-9_.-]+$", parts[1])
    ):
      full_cmd = f"{parts[0]} {parts[1]}".lower()
      return f"{parts[0]} {parts[1]}", full_cmd, parts[1].lower()
  if head == "create":
    parts = s.split()
    if (
        len(parts) >= 2
        and not parts[1].startswith("-")
        and re.match(r"^[A-Za-z0-9_.-]+$", parts[1])
    ):
      full_cmd = f"{parts[0]} {parts[1]}".lower()
      return f"{parts[0]} {parts[1]}", full_cmd, parts[1].lower()
  if ":" in head and "::" not in head:
    card_type = head.split(":", 1)[0]
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", card_type):
      card_l = card_type.lower()
      return card_type, card_l, card_l
  head_l = head.lower()
  leaf_l = re.split(r"[.:/]+", head_l)[-1] if head_l else ""
  return head, head_l, leaf_l


def split_name_and_sig(vendor: str, mod: str, sig: str) -> tuple[str, str]:
  """Splits a catalog signature into `(name_text, sig_tail_text)`."""
  if is_prose_heading(vendor, mod, sig):
    return sig.strip(), ""
  head_str, _, _ = extract_callable_names(sig)
  s = sig.strip()
  cst_obj = _parse_cst_header_object(s)
  if cst_obj:
    return cst_obj, ("With End With" if s.startswith("With ") else "Object")
  s_no_prefix = s
  first, _, rest = s.partition(" ")
  if first in _PY_PREFIXES and rest:
    s_no_prefix = rest.strip()
  idx_head = s_no_prefix.find(head_str)
  if head_str and idx_head == 0:
    tail = s_no_prefix[len(head_str) :].strip()
  else:
    tail = s_no_prefix
  return head_str, tail


def compute_row_id(vendor: str, layer: str, sig: str) -> str:
  """Computes stable `<vendor>:<sha1[:10]>` row identifier."""
  digest = hashlib.sha1(f"{vendor}|{layer}|{sig}".encode("utf-8")).hexdigest()[
      :10
  ]
  return f"{vendor}:{digest}"


def compute_virtual_card_id(
    vendor: str, mod: str, sig: str, purpose: str
) -> str:
  """Computes canonical field-collapsing card key for Schema 1.3 fallback."""
  sig_s = sig.strip()
  if vendor == "cst":
    cst_obj = _parse_cst_header_object(sig_s)
    if cst_obj:
      raw_ck = f"cst_obj|{vendor}|{cst_obj.lower()}"
      return f"card:{vendor}:{hashlib.sha1(raw_ck.encode('utf-8')).hexdigest()[:10]}"
  if vendor in ("aedt", "pyedb", "ads", "cst", "sigrity") and mod.startswith(
      ("Python (", ".NET EDB (")
  ):
    s_clean = sig_s
    first, _, rest = s_clean.partition(" ")
    if first in _PY_PREFIXES and rest:
      s_clean = rest.strip()
    if "(" in s_clean and "." in s_clean.split("(", 1)[0]:
      head, paren_rest = s_clean.split("(", 1)
      _, meth_name = head.rsplit(".", 1)
      if re.match(r"^[A-Za-z_]\w*$", meth_name):
        norm_purp = _INHERITED_NOTE_RE.sub("", purpose).strip()
        norm_args = "(" + paren_rest
        if (
            sig_s.endswith("...")
            and len(norm_args) >= 64
            and norm_purp
            and not norm_purp.startswith("PyEDB method ")
        ):
          norm_args = norm_args[:64] + "..."
        raw_ck = f"py_method|{vendor}|{meth_name}|{norm_args}|{norm_purp}"
        return f"card:{vendor}:{hashlib.sha1(raw_ck.encode('utf-8')).hexdigest()[:10]}"
  norm_sig = _PAREN_SPACE_CLOSE_RE.sub(
      ")", _PAREN_SPACE_OPEN_RE.sub("(", sig_s)
  )
  raw_ck = f"exact_sig|{vendor}|{norm_sig}"
  return (
      f"card:{vendor}:{hashlib.sha1(raw_ck.encode('utf-8')).hexdigest()[:10]}"
  )


def compute_virtual_family_id(vendor: str, sig: str, layer: str) -> str:
  """Computes family ID for Sigrity Tcl heads and CST VBA object families."""
  sig_s = sig.strip()
  if vendor == "sigrity" and "::" in sig_s:
    parts = sig_s.split()
    if (
        len(parts) >= 2
        and not parts[1].startswith(("-", "[", "{", "<", '"', "'"))
        and re.match(r"^[A-Za-z0-9_.:-]+$", parts[1])
    ):
      title = f"{parts[0]} {parts[1]}"
    else:
      title = parts[0]
    fk = f"{vendor}|{title.lower()}"
    return f"fam:{vendor}:{hashlib.sha1(fk.encode('utf-8')).hexdigest()[:10]}"
  if vendor == "cst":
    obj = _parse_cst_header_object(sig_s)
    if (
        not obj
        and "(" in sig_s
        and "." in sig_s.split("(", 1)[0]
        and layer in ("vba_3d", "vba_des", "vba_pcb", "sax_basic")
    ):
      obj = sig_s.split("(", 1)[0].split(".", 1)[0].strip()
    if obj:
      fk = f"{vendor}|{obj.lower()}"
      return f"fam:{vendor}:{hashlib.sha1(fk.encode('utf-8')).hexdigest()[:10]}"
  return ""


def _morph_variants(word: str) -> tuple[str, ...]:
  """Generates safe English morphological variants for query-time matching."""
  if len(word) < 4:
    return ()
  out: list[str] = []
  seen: set[str] = {word}

  def add(cand: str) -> None:
    if len(cand) >= 3 and cand not in seen:
      seen.add(cand)
      out.append(cand)

  for irr in _IRREGULAR_MORPH.get(word, ()):
    add(irr)
  nom_stems: list[str] = []

  def add_nom(cand: str) -> None:
    add(cand)
    if len(cand) >= 4 and cand.isalpha():
      nom_stems.append(cand)

  if word.endswith("ing") and len(word) > 5:
    stem = word[:-3]
    add(stem)
    add(stem + "e")
    if len(stem) >= 4 and stem[-1] == stem[-2]:
      add(stem[:-1])
  elif word.endswith("ied") and len(word) > 4:
    add(word[:-3] + "y")
  elif word.endswith("ed") and len(word) > 4:
    stem = word[:-2]
    add(stem)
    add(stem + "e")
    if len(stem) >= 4 and stem[-1] == stem[-2]:
      add(stem[:-1])
  elif word.endswith(("ization", "isation")) and len(word) > 8:
    add_nom(word[:-5] + "e")
    add(word[:-7])
  elif word.endswith("ation") and len(word) > 6:
    stem = word[:-5]
    add_nom(stem)
    add_nom(stem + "e")
    add_nom(stem + "ate")
  elif word.endswith("tion") and len(word) > 5:
    add_nom(word[:-4] + "te")
    add(word[:-3])
  elif word.endswith("ment") and len(word) > 6:
    add_nom(word[:-4])
  elif word.endswith("ical") and len(word) > 5:
    add(word[:-2])
  elif word.endswith("ly") and len(word) > 5:
    add(word[:-2])
  for st in nom_stems:
    # Link `-ment`/`-ation`/`-tion` nominalizations to past participles
    # (e.g. `refinement` -> `refined`, `adaptation` -> `adapted`).
    add((st + "d") if st.endswith("e") else (st + "ed"))
  return tuple(out)


# ---------------------------------------------------------------------------
# Single unified filter and alias resolver
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class _VendorFilterSpec:
  """Per-vendor canonical values, alias maps, and umbrellas."""

  layers: tuple[str, ...]
  solvers: tuple[str, ...]
  layer_aliases: Mapping[str, str]
  layer_umbrellas: Mapping[str, frozenset[str]]
  layer_umbrella_fallbacks: Mapping[str, frozenset[str]]
  solver_aliases: Mapping[str, str]
  has_verified: bool
  allow_common_solver_fallback: bool
  expanded_solvers: Mapping[str, frozenset[str]]


_VENDOR_SPECS: Mapping[str, _VendorFilterSpec] = MappingProxyType({
    "ansys": _VendorFilterSpec(
        layers=ANSYS_LAYERS,
        solvers=ANSYS_SOLVERS,
        layer_aliases=ANSYS_LAYER_ALIASES,
        layer_umbrellas=ANSYS_LAYER_UMBRELLAS,
        layer_umbrella_fallbacks=MappingProxyType({}),
        solver_aliases=ANSYS_SOLVER_ALIASES,
        has_verified=False,
        allow_common_solver_fallback=False,
        expanded_solvers=MappingProxyType({}),
    ),
    "sigrity": _VendorFilterSpec(
        layers=SIGRITY_LAYERS,
        solvers=SIGRITY_SOLVERS,
        layer_aliases=SIGRITY_LAYER_ALIASES,
        layer_umbrellas=SIGRITY_LAYER_UMBRELLAS,
        layer_umbrella_fallbacks=MappingProxyType({}),
        solver_aliases=SIGRITY_SOLVER_ALIASES,
        has_verified=True,
        allow_common_solver_fallback=True,
        expanded_solvers=SIGRITY_EXPANDED_SOLVERS,
    ),
    "ads": _VendorFilterSpec(
        layers=ADS_LAYERS,
        solvers=ADS_SOLVERS,
        layer_aliases=ADS_LAYER_ALIASES,
        layer_umbrellas=ADS_LAYER_UMBRELLAS,
        layer_umbrella_fallbacks=MappingProxyType({}),
        solver_aliases=ADS_SOLVER_ALIASES,
        has_verified=True,
        allow_common_solver_fallback=True,
        expanded_solvers=MappingProxyType({}),
    ),
    "cst": _VendorFilterSpec(
        layers=CST_LAYERS,
        solvers=CST_SOLVERS,
        layer_aliases=CST_LAYER_ALIASES,
        layer_umbrellas=CST_LAYER_UMBRELLAS,
        layer_umbrella_fallbacks=CST_LAYER_UMBRELLA_FALLBACKS,
        solver_aliases=CST_SOLVER_ALIASES,
        has_verified=True,
        allow_common_solver_fallback=True,
        expanded_solvers=MappingProxyType({}),
    ),
})

_UNPOPULATED_LAYER_SOLVER_VENDORS: frozenset[str] = frozenset(
    {"allegro", "snps"}
)


def _fold_filter(value: str | None) -> str:
  raw = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
  return "" if raw == "all" else raw


def _spec_key_for_vendor(vendor_norm: str) -> str:
  if vendor_norm in ANSYS_VENDORS:
    return "ansys"
  return vendor_norm


def normalize_verified(verified: str | None) -> str:
  """Normalizes a verification filter value or alias."""
  raw = (verified or "").strip().lower()
  if not raw or raw == "all":
    return ""
  return VERIFIED_ALIASES.get(raw, (verified or "").strip())


def normalize_vendor_layer(vendor: str, layer: str | None) -> str:
  """Normalizes a layer filter or alias for a specific vendor."""
  raw = _fold_filter(layer)
  if not raw:
    return ""
  spec = _VENDOR_SPECS.get(_spec_key_for_vendor(vendor))
  if spec is None:
    return raw
  raw_orig = (layer or "").strip().lower()
  if raw_orig in spec.layer_aliases:
    return spec.layer_aliases[raw_orig]
  return spec.layer_aliases.get(raw, raw)


def normalize_vendor_solver(vendor: str, solver: str | None) -> str:
  """Normalizes a solver filter or alias for a specific vendor."""
  raw = _fold_filter(solver)
  if not raw:
    return ""
  spec = _VENDOR_SPECS.get(_spec_key_for_vendor(vendor))
  if spec is None:
    return raw
  return spec.solver_aliases.get(raw, raw)


@dataclasses.dataclass(frozen=True)
class ResolvedFilters:
  """Validated filter resolution result returned by `resolve_filters`.

  Attributes:
    vendor_norm: Canonical vendor filter (or `""`).
    layer_norm: Canonical layer or umbrella display string (or `""`).
    layer_set: Strict set of concrete layers accepted (empty if unfiltered).
    layer_fallback_set: Expanded umbrella layers used only when strict has 0.
    solver_norm: Canonical solver string (or `""`).
    solver_fallback_set: Expanded solver set used only when strict has 0.
    verified_norm: Canonical verification string (or `""`).
    module_raw: Trimmed original module substring filter.
    mod_norm: Lowercased module substring filter.
    kind_norm: Normalized kind filter (`""`, `"api"`, `"doc"`, or `"all"`).
    warnings: Non-fatal filter warnings (e.g. unpopulated vendor fields).
    error: Optional error payload dict when validation fails.
  """

  vendor_norm: str
  layer_norm: str
  layer_set: frozenset[str]
  layer_fallback_set: frozenset[str]
  solver_norm: str
  solver_fallback_set: frozenset[str]
  verified_norm: str
  module_raw: str
  mod_norm: str
  kind_norm: str
  warnings: tuple[str, ...]
  error: dict[str, Any] | None = None


def _err_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
  payload: dict[str, Any] = {
      "ok": False,
      "error": {"code": code, "message": message},
      "matches": [],
  }
  payload.update(extra)
  return payload


def _is_known_global_layer(raw_fold: str, raw_orig: str) -> bool:
  if raw_fold in VALID_LAYERS or raw_fold in ("python", "py", "vba"):
    return True
  for spec in _VENDOR_SPECS.values():
    if (
        raw_orig in spec.layer_aliases
        or raw_fold in spec.layer_aliases
        or raw_fold in spec.layer_umbrellas
    ):
      return True
  return False


def _is_known_global_solver(raw_fold: str) -> bool:
  if raw_fold in VALID_SOLVERS:
    return True
  return any(raw_fold in spec.solver_aliases for spec in _VENDOR_SPECS.values())


def resolve_filters(
    *,
    vendor: str = "",
    scope_vendor: str = "",
    layer: str | None = "",
    solver: str | None = "",
    verified: str | None = "",
    module: str | None = "",
    kind: str | None = "",
    counts_by_vendor: Mapping[str, int] | None = None,
    counts_by_layer: Mapping[str, int] | None = None,
    counts_by_solver: Mapping[str, int] | None = None,
    flag_prefix: str = "",
) -> ResolvedFilters:
  """Single source-of-truth filter and alias resolver across all 5 engines."""
  warnings: list[str] = []
  kind_norm = (kind or "").strip().lower()
  if kind_norm not in ("", "api", "doc", "all"):
    return ResolvedFilters(
        "",
        "",
        frozenset(),
        frozenset(),
        "",
        frozenset(),
        "",
        "",
        "",
        "",
        (),
        error=_err_payload(
            "INVALID_ARGUMENT",
            f"Unknown {flag_prefix}kind {kind!r}; choose from: api, doc, all.",
        ),
    )

  vendor_norm = (vendor or "").strip().lower()
  if vendor_norm == "all":
    vendor_norm = ""
  if not scope_vendor and vendor_norm:
    valid_v = set((counts_by_vendor or {}).keys())
    if valid_v & ANSYS_VENDORS:
      valid_v.add("ansys")
    if not valid_v:
      valid_v = set(VALID_VENDORS)
    if vendor_norm not in valid_v:
      return ResolvedFilters(
          "",
          "",
          frozenset(),
          frozenset(),
          "",
          frozenset(),
          "",
          "",
          "",
          kind_norm,
          (),
          error=_err_payload(
              "INVALID_ARGUMENT",
              f"Unknown {flag_prefix}vendor {vendor!r}; choose from:"
              f" {', '.join(sorted(valid_v))}.",
          ),
      )

  eff_vendor = scope_vendor or vendor_norm
  spec_key = _spec_key_for_vendor(eff_vendor)
  spec = _VENDOR_SPECS.get(spec_key)

  raw_layer_orig = (layer or "").strip().lower()
  raw_layer = _fold_filter(layer)
  raw_solver = _fold_filter(solver)
  verified_norm = normalize_verified(verified)
  module_raw = (module or "").strip()
  mod_norm = module_raw.lower()

  # Unpopulated layer/solver vendors (`allegro`, `snps`).
  layer_norm = ""
  layer_set: frozenset[str] = frozenset()
  layer_fb_set: frozenset[str] = frozenset()
  solver_norm = ""
  solver_fb_set: frozenset[str] = frozenset()

  if eff_vendor in _UNPOPULATED_LAYER_SOLVER_VENDORS:
    if raw_layer:
      if not _is_known_global_layer(raw_layer, raw_layer_orig):
        return ResolvedFilters(
            vendor_norm,
            "",
            frozenset(),
            frozenset(),
            "",
            frozenset(),
            "",
            module_raw,
            mod_norm,
            kind_norm,
            (),
            error=_err_payload(
                "INVALID_ARGUMENT",
                f"Unknown {flag_prefix}layer {layer!r}; {eff_vendor} rows carry"
                " no layer field.",
            ),
        )
      warnings.append(
          f"layer filter ignored: {layer!r} ({eff_vendor} catalog rows carry no"
          " layer value)."
      )
    if raw_solver:
      if not _is_known_global_solver(raw_solver):
        return ResolvedFilters(
            vendor_norm,
            "",
            frozenset(),
            frozenset(),
            "",
            frozenset(),
            "",
            module_raw,
            mod_norm,
            kind_norm,
            (),
            error=_err_payload(
                "INVALID_ARGUMENT",
                f"Unknown {flag_prefix}solver {solver!r}; {eff_vendor} rows"
                " carry no solver field.",
            ),
        )
      warnings.append(
          f"solver filter ignored: {solver!r} ({eff_vendor} catalog rows carry"
          " no solver value)."
      )
  elif spec is not None:
    if raw_layer:
      if raw_layer in spec.layer_umbrellas:
        layer_set = spec.layer_umbrellas[raw_layer]
        layer_fb_set = spec.layer_umbrella_fallbacks.get(raw_layer, layer_set)
        if spec_key == "ansys":
          layer_norm = raw_layer
        elif spec_key == "sigrity":
          layer_norm = "amm_python"
        elif spec_key == "ads":
          layer_norm = "ads_python_de"
        else:
          layer_norm = "vba_3d" if raw_layer == "vba" else "python_interface"
      else:
        mapped = spec.layer_aliases.get(
            raw_layer_orig, spec.layer_aliases.get(raw_layer, raw_layer)
        )
        valid_l = set(spec.layers)
        if scope_vendor and counts_by_layer:
          valid_l |= set(counts_by_layer.keys())
        if mapped not in valid_l:
          umb_note = (
              f" (or umbrella {', '.join(sorted(spec.layer_umbrellas))})"
              if spec.layer_umbrellas
              else ""
          )
          return ResolvedFilters(
              vendor_norm,
              "",
              frozenset(),
              frozenset(),
              "",
              frozenset(),
              "",
              module_raw,
              mod_norm,
              kind_norm,
              (),
              error=_err_payload(
                  "INVALID_ARGUMENT",
                  f"Unknown {flag_prefix}layer {layer!r} for {spec_key}; valid"
                  f" layers: {', '.join(spec.layers)}{umb_note}.",
                  valid_layers=list(spec.layers),
              ),
          )
        layer_norm = mapped
        layer_set = frozenset({mapped})
        layer_fb_set = layer_set

    if raw_solver:
      mapped_s = spec.solver_aliases.get(raw_solver, raw_solver)
      valid_s = set(spec.solvers)
      if scope_vendor and counts_by_solver:
        valid_s |= set(counts_by_solver.keys())
      if mapped_s not in valid_s:
        return ResolvedFilters(
            vendor_norm,
            layer_norm,
            layer_set,
            layer_fb_set,
            "",
            frozenset(),
            "",
            module_raw,
            mod_norm,
            kind_norm,
            (),
            error=_err_payload(
                "INVALID_ARGUMENT",
                f"Unknown {flag_prefix}solver {solver!r} for {spec_key}; valid"
                f" solvers: {', '.join(spec.solvers)}.",
                valid_solvers=list(spec.solvers),
            ),
        )
      solver_norm = mapped_s
      if spec.allow_common_solver_fallback:
        solver_fb_set = spec.expanded_solvers.get(
            mapped_s, frozenset({mapped_s, "common"})
        )
      else:
        solver_fb_set = frozenset({mapped_s})
  else:
    # Unscoped cross-vendor filter resolution.
    valid_l = set(VALID_LAYERS) | set((counts_by_layer or {}).keys())
    if raw_layer:
      if raw_layer in ("python", "py"):
        layer_norm = "python"
        layer_set = ALL_PYTHON_LAYERS
        layer_fb_set = ALL_PYTHON_LAYERS | frozenset({"opera"})
      elif raw_layer == "vba":
        layer_norm = "vba_3d"
        layer_set = CST_VBA_LAYERS
        layer_fb_set = CST_VBA_LAYERS | frozenset({"sax_basic"})
      elif raw_layer in valid_l:
        layer_norm = raw_layer
        layer_set = frozenset({raw_layer})
        layer_fb_set = layer_set
      else:
        mapped = ""
        for v_key in ("ansys", "cst", "ads", "sigrity"):
          v_aliases = _VENDOR_SPECS[v_key].layer_aliases
          if raw_layer_orig in v_aliases:
            mapped = v_aliases[raw_layer_orig]
            break
          if raw_layer in v_aliases:
            mapped = v_aliases[raw_layer]
            break
        if not mapped or mapped not in valid_l:
          return ResolvedFilters(
              vendor_norm,
              "",
              frozenset(),
              frozenset(),
              "",
              frozenset(),
              "",
              module_raw,
              mod_norm,
              kind_norm,
              (),
              error=_err_payload(
                  "INVALID_ARGUMENT",
                  f"Unknown {flag_prefix}layer {layer!r}; choose from:"
                  f" {', '.join(sorted(valid_l))}.",
                  valid_layers=list(VALID_LAYERS),
              ),
          )
        layer_norm = mapped
        layer_set = frozenset({mapped})
        layer_fb_set = layer_set

    valid_s = set(VALID_SOLVERS) | set((counts_by_solver or {}).keys())
    if raw_solver:
      if raw_solver in valid_s:
        solver_norm = raw_solver
      else:
        mapped_s = ""
        for v_key in ("ansys", "cst", "ads", "sigrity"):
          s_aliases = _VENDOR_SPECS[v_key].solver_aliases
          if raw_solver in s_aliases:
            mapped_s = s_aliases[raw_solver]
            break
        if not mapped_s or mapped_s not in valid_s:
          return ResolvedFilters(
              vendor_norm,
              layer_norm,
              layer_set,
              layer_fb_set,
              "",
              frozenset(),
              "",
              module_raw,
              mod_norm,
              kind_norm,
              (),
              error=_err_payload(
                  "INVALID_ARGUMENT",
                  f"Unknown {flag_prefix}solver {solver!r}; choose from:"
                  f" {', '.join(sorted(valid_s))}.",
                  valid_solvers=list(VALID_SOLVERS),
              ),
          )
        solver_norm = mapped_s
      solver_fb_set = SIGRITY_EXPANDED_SOLVERS.get(
          solver_norm, frozenset({solver_norm, "common"})
      )

  # Verification filter validation & unpopulated-vendor handling.
  if verified_norm:
    if verified_norm not in VALID_VERIFIED_VALUES:
      return ResolvedFilters(
          vendor_norm,
          layer_norm,
          layer_set,
          layer_fb_set,
          solver_norm,
          solver_fb_set,
          "",
          module_raw,
          mod_norm,
          kind_norm,
          (),
          error=_err_payload(
              "INVALID_ARGUMENT",
              f"Unknown {flag_prefix}verified {verified!r}; valid verified"
              f" values: {', '.join(VALID_VERIFIED_VALUES)}.",
              valid_verified=list(VALID_VERIFIED_VALUES),
          ),
      )
    if eff_vendor and (
        eff_vendor in _UNPOPULATED_LAYER_SOLVER_VENDORS
        or (spec is not None and not spec.has_verified)
    ):
      warnings.append(
          f"verified filter ignored: {verified!r} ({eff_vendor} catalog rows"
          " carry no verification status)."
      )
      verified_norm = ""
    elif not eff_vendor:
      warnings.append(
          "verified filter excludes aedt, pyedb, allegro, and snps rows because"
          " those vendors carry no verification tier."
      )

  return ResolvedFilters(
      vendor_norm=vendor_norm,
      layer_norm=layer_norm,
      layer_set=layer_set,
      layer_fallback_set=layer_fb_set,
      solver_norm=solver_norm,
      solver_fallback_set=solver_fb_set,
      verified_norm=verified_norm,
      module_raw=module_raw,
      mod_norm=mod_norm,
      kind_norm=kind_norm,
      warnings=tuple(warnings),
      error=None,
  )


# ---------------------------------------------------------------------------
# Fast gzip catalog I/O and dual-schema lazy runtime index
# ---------------------------------------------------------------------------
def load_gzip_json(path: str) -> dict[str, Any]:
  """Loads a `.json.gz` or plain `.json` catalog with fast zlib + JSON parse."""
  with open(path, "rb") as fp:
    raw = fp.read()
  if raw[:2] == b"\x1f\x8b":
    raw = zlib.decompress(raw, 16 + zlib.MAX_WBITS)
  was_enabled = gc.isenabled()
  gc.disable()
  try:
    loaded = json.loads(raw)
  finally:
    if was_enabled:
      gc.enable()
  if not isinstance(loaded, dict):
    raise TypeError(f"Expected JSON object in {path}")
  return loaded


def _infer_verified_default(vendor: str, purp: str, sig: str) -> str:
  if vendor not in VERIFIED_VENDORS:
    return ""
  pl = purp.lstrip().lower()
  if pl.startswith("not verified") or "[not verified]" in pl:
    return "NOT verified"
  if "live-verified" in pl or "live verified" in pl:
    return "live-verified"
  del sig
  return "doc-only"


def _default_row_7(
    row: Sequence[str],
) -> tuple[str, str, str, str, str, str, str]:
  n = len(row)
  v = str(row[0]) if n > 0 else ""
  m = str(row[1]) if n > 1 else ""
  s = str(row[2]) if n > 2 else ""
  p = str(row[3]) if n > 3 else ""
  lyr = str(row[4]) if n > 4 else ""
  slv = str(row[5]) if n > 5 else ""
  if n >= 7:
    ver = str(row[6])
  elif v in VERIFIED_VENDORS:
    ver = _infer_verified_default(v, p, s)
  else:
    ver = ""
  return v, m, s, p, lyr, slv, ver


def _extract_cli_bin_and_flags(sig: str) -> tuple[str, tuple[str, ...]]:
  """Extracts lowercased CLI binary token and `-flag` tokens from `sig`."""
  s = sig.strip()
  bin_name = ""
  if s.startswith('"'):
    end_q = s.find('"', 1)
    if end_q > 1:
      bin_name = s[1:end_q].strip().lower()
      rest = s[end_q + 1 :]
    else:
      rest = s
  else:
    parts = s.split(None, 1)
    if parts:
      first = parts[0].strip().lower()
      if "\\" in first or "/" in first:
        first = re.split(r"[\\/]+", first)[-1]
      bin_name = first
    rest = parts[1] if len(parts) > 1 else ""
  flags = tuple(
      m.group(1).lower().rstrip(",;)]}")
      for m in _FLAG_TOKEN_RE.finditer(" " + rest)
  )
  return bin_name, flags


class _IdentIndex:
  """Lazy O(1) exact and bisect-prefix identifier index over a doc scope."""

  __slots__ = (
      "full_map",
      "class_leaf_map",
      "leaf_map",
      "sig_head_map",
      "cli_flag_map",
      "flag_map",
      "module_map",
      "sorted_keys",
      "key_to_docs",
      "trigrams",
  )

  def __init__(
      self,
      entries: Sequence[Sequence[str]],
      spans: Sequence[tuple[int, int]],
  ) -> None:
    full_map: dict[str, list[int]] = collections.defaultdict(list)
    class_leaf_map: dict[str, list[int]] = collections.defaultdict(list)
    leaf_map: dict[str, list[int]] = collections.defaultdict(list)
    sig_head_map: dict[str, list[int]] = collections.defaultdict(list)
    cli_flag_map: dict[str, list[int]] = collections.defaultdict(list)
    flag_map: dict[str, list[int]] = collections.defaultdict(list)
    module_map: dict[str, list[int]] = collections.defaultdict(list)

    for lo, hi in spans:
      for idx in range(lo, hi):
        row = entries[idx]
        if len(row) < 3:
          continue
        mod = str(row[1])
        sig = str(row[2])
        _, full_l, leaf_l = extract_callable_names(sig)
        if full_l:
          full_map[full_l].append(idx)
          if "." in full_l:
            segs = full_l.split(".")
            if len(segs) >= 2:
              class_leaf_map[f"{segs[-2]}.{segs[-1]}"].append(idx)
          if full_l.endswith(".exe"):
            stem = full_l[:-4]
            if stem:
              leaf_map[stem].append(idx)
        if leaf_l:
          leaf_map[leaf_l].append(idx)
          if leaf_l.endswith(".exe") and len(leaf_l) > 4:
            leaf_map[leaf_l[:-4]].append(idx)

        s_strip = sig.strip()
        if (
            s_strip.startswith('"')
            or " -" in s_strip
            or s_strip.startswith("-")
        ):
          bin_name, flags = _extract_cli_bin_and_flags(s_strip)
          if bin_name:
            sig_head_map[bin_name].append(idx)
            if bin_name.endswith(".exe") and len(bin_name) > 4:
              sig_head_map[bin_name[:-4]].append(idx)
          for fl in flags:
            flag_map[fl].append(idx)
            if bin_name:
              cli_flag_map[f"{bin_name} {fl}"].append(idx)
              if bin_name.endswith(".exe"):
                cli_flag_map[f"{bin_name[:-4]} {fl}"].append(idx)
          if s_strip.startswith("-"):
            first_fl = s_strip.split(None, 1)[0].lower().rstrip(",;)]}")
            flag_map[first_fl].append(idx)
            if first_fl != full_l:
              full_map[first_fl].append(idx)

        head_norm = (
            _PAREN_SPACE_OPEN_RE.split(s_strip, maxsplit=1)[0].strip().lower()
        )
        if head_norm and len(head_norm) <= 80:
          sig_head_map[head_norm].append(idx)

        if "(" in mod and mod.endswith(")"):
          inner = mod[mod.find("(") + 1 : -1].strip().lower()
          if inner and " " not in inner and ("." in inner or "_" in inner):
            module_map[inner].append(idx)

    self.full_map = dict(full_map)
    self.class_leaf_map = dict(class_leaf_map)
    self.leaf_map = dict(leaf_map)
    self.sig_head_map = dict(sig_head_map)
    self.cli_flag_map = dict(cli_flag_map)
    self.flag_map = dict(flag_map)
    self.module_map = dict(module_map)
    self.sorted_keys: list[str] | None = None
    self.key_to_docs: dict[str, list[int]] | None = None
    self.trigrams: dict[str, list[str]] | None = None

  def _ensure_prefix_keys(self) -> tuple[list[str], dict[str, list[int]]]:
    if self.sorted_keys is not None and self.key_to_docs is not None:
      return self.sorted_keys, self.key_to_docs
    combined: dict[str, list[int]] = {}
    for source in (self.full_map, self.leaf_map, self.class_leaf_map):
      for key, docs in source.items():
        if key not in combined:
          combined[key] = list(docs)
        else:
          combined[key].extend(docs)
    skeys = sorted(combined)
    self.sorted_keys = skeys
    self.key_to_docs = combined
    return skeys, combined

  def prefix_matches(self, prefix: str, *, max_keys: int = 400) -> list[int]:
    """Returns doc IDs whose full/leaf/class.leaf key starts with `prefix`."""
    if not prefix:
      return []
    skeys, combined = self._ensure_prefix_keys()
    pos = bisect.bisect_left(skeys, prefix)
    seen: set[int] = set()
    out: list[int] = []
    n_keys = len(skeys)
    keys_checked = 0
    while pos < n_keys and skeys[pos].startswith(prefix):
      keys_checked += 1
      for d in combined[skeys[pos]]:
        if d not in seen:
          seen.add(d)
          out.append(d)
      if keys_checked >= max_keys:
        break
      pos += 1
    return out

  def _ensure_trigrams(self) -> dict[str, list[str]]:
    if self.trigrams is not None:
      return self.trigrams
    tri: dict[str, list[str]] = collections.defaultdict(list)
    for key in self.leaf_map:
      if len(key) < 3:
        continue
      padded = f"^{key}$"
      seen_g: set[str] = set()
      for i in range(len(padded) - 2):
        g = padded[i : i + 3]
        if g not in seen_g:
          seen_g.add(g)
          tri[g].append(key)
    self.trigrams = dict(tri)
    return self.trigrams

  def trigram_candidates(
      self, needle: str, *, top_k: int = 30
  ) -> list[tuple[float, str, list[int]]]:
    """Returns `(jaccard, leaf_key, doc_ids)` for weak-recall fuzzy fallback."""
    nl = needle.strip().lower()
    if len(nl) < 3:
      return []
    tri = self._ensure_trigrams()
    padded = f"^{nl}$"
    q_grams = {padded[i : i + 3] for i in range(len(padded) - 2)}
    if not q_grams:
      return []
    counts: dict[str, int] = collections.defaultdict(int)
    for g in q_grams:
      for key in tri.get(g, ()):
        if abs(len(key) - len(nl)) <= max(4, len(nl) // 2):
          counts[key] += 1
    if not counts:
      return []
    q_len = len(q_grams)
    scored: list[tuple[float, str]] = []
    for key, hit in counts.items():
      if hit < 2:
        continue
      k_len = max(1, len(key))
      jacc = hit / (q_len + k_len - hit)
      if jacc >= 0.25:
        scored.append((jacc, key))
    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    return [(sc, key, self.leaf_map[key]) for sc, key in scored[:top_k]]


class _RuntimeIndex:
  """Read-only lazy runtime index supporting Schema 1.3, 1.4, and overlays."""

  __slots__ = (
      "is_v2",
      "doc_count",
      "base_doc_count",
      "avg_dl",
      "vendor_spans",
      "dl_bytes",
      "postings_map",
      "postings_tsv",
      "decoded_v2",
      "decoded_v1",
      "missing_terms",
      "delta_postings",
      "delta_dl",
      "row_ids",
      "row_meta",
      "cards",
      "families",
      "lexicon",
      "compiled_concepts",
      "stopwords",
      "compound_splits",
      "synonyms",
      "intent_vendors",
      "intent_solvers",
      "intent_layers",
      "scope_stats",
      "ident_cache",
      "edit1_cache",
      "vocab_set",
      "tsv_vocab_checked",
  )

  def __init__(
      self,
      *,
      is_v2: bool,
      doc_count: int,
      base_doc_count: int,
      avg_dl: tuple[float, ...],
      vendor_spans: Mapping[str, Sequence[int]],
      dl_bytes: bytes,
      postings_map: Mapping[str, Any],
      postings_tsv: str,
      delta_postings: dict[str, list[tuple[int, int]]],
      delta_dl: bytes,
      row_ids: Sequence[str],
      row_meta: Sequence[Any],
      cards: Mapping[str, Sequence[int]],
      families: Mapping[str, Any],
      lexicon: Mapping[str, Any],
  ) -> None:
    self.is_v2 = is_v2
    self.doc_count = max(1, doc_count)
    self.base_doc_count = base_doc_count
    self.avg_dl = avg_dl
    self.vendor_spans: dict[str, tuple[int, int]] = {
        str(k): (int(v[0]), int(v[1]))
        for k, v in vendor_spans.items()
        if isinstance(v, (list, tuple)) and len(v) == 2 and int(v[0]) >= 0
    }
    self.dl_bytes = dl_bytes
    self.postings_map = postings_map
    self.postings_tsv = postings_tsv
    self.decoded_v2: dict[str, tuple[array.array[int], bytes]] = {}
    self.decoded_v1: dict[str, array.array[int]] = {}
    self.missing_terms: set[str] = set()
    self.delta_postings = delta_postings
    self.delta_dl = delta_dl
    self.row_ids = row_ids
    self.row_meta = row_meta
    self.cards = cards
    self.families = families
    self.lexicon = lexicon
    raw_cc = lexicon.get("compound_concepts")
    if isinstance(raw_cc, Mapping) and raw_cc:
      if dict(raw_cc) == dict(DEFAULT_COMPOUND_CONCEPTS):
        self.compiled_concepts = dict(_get_default_compiled_concepts())
      else:
        self.compiled_concepts = compile_compound_concepts(raw_cc)
    else:
      self.compiled_concepts = dict(_get_default_compiled_concepts())
    raw_sw = lexicon.get("stopwords")
    self.stopwords: frozenset[str] = (
        frozenset(raw_sw)
        if isinstance(raw_sw, (list, tuple, set, frozenset))
        else _STOPWORD_SET
    )
    raw_cs = lexicon.get("compound_splits")
    self.compound_splits: Mapping[str, Sequence[str]] = (
        raw_cs if isinstance(raw_cs, Mapping) else DEFAULT_COMPOUND_SPLITS
    )
    raw_syn = lexicon.get("synonyms")
    self.synonyms: Mapping[str, Sequence[str]] = (
        raw_syn if isinstance(raw_syn, Mapping) else DEFAULT_SYNONYMS
    )
    raw_int = lexicon.get("intents")
    if isinstance(raw_int, Mapping):
      self.intent_vendors: Mapping[str, str] = raw_int.get(
          "vendor", DEFAULT_INTENT_VENDORS
      )
      self.intent_solvers: Mapping[str, str] = raw_int.get(
          "solver", DEFAULT_INTENT_SOLVERS
      )
      self.intent_layers: Mapping[str, str] = raw_int.get(
          "layer", DEFAULT_INTENT_LAYERS
      )
    else:
      self.intent_vendors = DEFAULT_INTENT_VENDORS
      self.intent_solvers = DEFAULT_INTENT_SOLVERS
      self.intent_layers = DEFAULT_INTENT_LAYERS
    self.scope_stats: dict[str, tuple[int, tuple[float, ...]]] = {}
    self.ident_cache: dict[str, _IdentIndex] = {}
    self.edit1_cache: dict[tuple[str, str], str] = {}
    self.vocab_set: set[str] | None = None
    self.tsv_vocab_checked = False

  def has_term(self, term: str) -> bool:
    if term in self.missing_terms:
      return False
    if term in self.postings_map or term in self.delta_postings:
      return True
    if self.postings_tsv:
      return f"\n{term}\t" in self.postings_tsv or self.postings_tsv.startswith(
          f"{term}\t"
      )
    return False

  def get_postings_v2(self, term: str) -> tuple[array.array[int], bytes] | None:
    cached = self.decoded_v2.get(term)
    if cached is not None:
      return cached
    if term in self.missing_terms:
      return None
    raw_val = self.postings_map.get(term)
    delta = self.delta_postings.get(term)
    if raw_val is None and delta is None:
      self.missing_terms.add(term)
      return None
    if isinstance(raw_val, str):
      doc_ids, tfs = _decode_hex_postings_compact(raw_val)
    elif isinstance(raw_val, tuple) and len(raw_val) == 2:
      doc_ids, tfs = raw_val
    else:
      doc_ids, tfs = array.array("I"), b""
    if delta:
      d_copy = array.array("I", doc_ids)
      t_copy = bytearray(tfs)
      for d_id, p_tf in delta:
        d_copy.append(d_id)
        t_copy.append(p_tf)
      res = (d_copy, bytes(t_copy))
    else:
      res = (doc_ids, tfs)
    self.decoded_v2[term] = res
    return res

  def get_postings_v1(self, term: str) -> array.array[int] | None:
    cached = self.decoded_v1.get(term)
    if cached is not None:
      return cached
    if term in self.missing_terms:
      return None
    raw_val = self.postings_map.get(term)
    if raw_val is None and self.postings_tsv:
      needle = f"\n{term}\t"
      pos = self.postings_tsv.find(needle)
      if pos >= 0:
        v_start = pos + len(needle)
        v_end = self.postings_tsv.find("\n", v_start)
        raw_val = (
            self.postings_tsv[v_start:v_end]
            if v_end >= 0
            else self.postings_tsv[v_start:]
        )
      elif self.postings_tsv.startswith(f"{term}\t"):
        v_start = len(term) + 1
        v_end = self.postings_tsv.find("\n", v_start)
        raw_val = (
            self.postings_tsv[v_start:v_end]
            if v_end >= 0
            else self.postings_tsv[v_start:]
        )
    delta = self.delta_postings.get(term)
    if raw_val is None and delta is None:
      self.missing_terms.add(term)
      return None
    arr = array.array("I")
    if isinstance(raw_val, array.array):
      arr.extend(raw_val)
    elif isinstance(raw_val, str) and raw_val:
      arr.frombytes(binascii.a2b_base64(raw_val))
      if _IS_BIG_ENDIAN:
        arr.byteswap()
    elif isinstance(raw_val, list):
      arr.extend(int(x) for x in raw_val)
    if delta:
      for d_id, p_tf in delta:
        cn, cs, cm, cp = unpack_field_tf(p_tf)
        sig_c = min(7, cn + cs)
        arr.append((d_id << 9) | (sig_c << 6) | (min(7, cm) << 3) | min(7, cp))
    self.decoded_v1[term] = arr
    return arr

  def resolve_spans(
      self, vendor_norm: str, total_entries: int
  ) -> tuple[tuple[int, int], ...]:
    """Returns sorted contiguous `(lo, hi)` spans covering `vendor_norm`."""
    if not vendor_norm or not self.vendor_spans:
      return ((0, total_entries),)
    if vendor_norm == "ansys":
      raw = [
          self.vendor_spans[v]
          for v in ("aedt", "pyedb")
          if v in self.vendor_spans
      ]
    elif vendor_norm in self.vendor_spans:
      raw = [self.vendor_spans[vendor_norm]]
    else:
      return ((0, total_entries),)
    if not raw:
      return ()
    if total_entries > self.base_doc_count:
      raw.append((self.base_doc_count, total_entries))
    raw.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in raw:
      if merged and lo <= merged[-1][1]:
        merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
      else:
        merged.append((lo, hi))
    return tuple(merged)

  def get_scope_stats(
      self,
      scope_key: str,
      spans: Sequence[tuple[int, int]],
      total_entries: int,
  ) -> tuple[int, tuple[float, ...]]:
    """Computes vendor-scoped `(N, avg_dl)` for 100% router-vs-vendor parity."""
    cached = self.scope_stats.get(scope_key)
    if cached is not None:
      return cached
    if (
        len(spans) == 1
        and spans[0] == (0, total_entries)
        and total_entries == self.base_doc_count
    ):
      res = (self.doc_count, self.avg_dl)
      self.scope_stats[scope_key] = res
      return res
    n_fields = 4 if self.is_v2 else 3
    dl = self.dl_bytes
    max_base = len(dl) // n_fields
    n_docs = 0
    sums = [0] * n_fields
    for lo, hi in spans:
      b_hi = min(hi, max_base)
      if lo < b_hi:
        n_docs += b_hi - lo
        for k in range(n_fields):
          sums[k] += sum(dl[lo * n_fields + k : b_hi * n_fields : n_fields])
      if hi > self.base_doc_count and self.delta_dl:
        d_lo = max(0, lo - self.base_doc_count)
        d_hi = min(len(self.delta_dl) // 4, hi - self.base_doc_count)
        if d_lo < d_hi:
          n_docs += d_hi - d_lo
          if self.is_v2:
            for k in range(4):
              sums[k] += sum(self.delta_dl[d_lo * 4 + k : d_hi * 4 : 4])
          else:
            for j in range(d_lo, d_hi):
              base = j * 4
              sums[0] += self.delta_dl[base] + self.delta_dl[base + 1]
              sums[1] += self.delta_dl[base + 2]
              sums[2] += self.delta_dl[base + 3]
    denom = max(1, n_docs)
    avgs = tuple(max(1.0, s / denom) for s in sums)
    res = (denom, avgs)
    self.scope_stats[scope_key] = res
    return res

  def term_df_in_spans(
      self, term: str, spans: Sequence[tuple[int, int]], total_entries: int
  ) -> int:
    """Returns document frequency of `term` within `spans` in O(log P)."""
    full = len(spans) == 1 and spans[0] == (0, total_entries)
    if self.is_v2:
      pair = self.get_postings_v2(term)
      if pair is None:
        return 0
      doc_ids = pair[0]
      if full:
        return len(doc_ids)
      df = 0
      for lo, hi in spans:
        df += bisect.bisect_left(doc_ids, hi) - bisect.bisect_left(doc_ids, lo)
      return df
    arr = self.get_postings_v1(term)
    if arr is None:
      return 0
    if full:
      return len(arr)
    df = 0
    for lo, hi in spans:
      df += bisect.bisect_left(arr, hi << 9) - bisect.bisect_left(arr, lo << 9)
    return df

  def get_ident_index(
      self,
      scope_key: str,
      entries: Sequence[Sequence[str]],
      spans: Sequence[tuple[int, int]],
  ) -> _IdentIndex:
    cached = self.ident_cache.get(scope_key)
    if cached is not None:
      return cached
    ident = _IdentIndex(entries, spans)
    self.ident_cache[scope_key] = ident
    return ident

  def repair_edit1(
      self,
      word: str,
      scope_key: str,
      spans: Sequence[tuple[int, int]],
      total_entries: int,
  ) -> str:
    """Finds highest-DF vocab word within Damerau-Levenshtein distance 1."""
    if len(word) < 5 or not word.isalpha():
      return ""
    ck = (scope_key, word)
    if ck in self.edit1_cache:
      return self.edit1_cache[ck]
    candidates: set[str] = set()
    w_len = len(word)
    # Transpositions (most common 1-char typo) + deletions.
    for i in range(w_len - 1):
      if word[i] != word[i + 1]:
        candidates.add(word[:i] + word[i + 1] + word[i] + word[i + 2 :])
    for i in range(w_len):
      candidates.add(word[:i] + word[i + 1 :])
    # Substitutions + insertions.
    for i in range(w_len):
      left, right = word[:i], word[i + 1 :]
      for ch in _ASCII_LOWER:
        if ch != word[i]:
          candidates.add(left + ch + right)
    for i in range(w_len + 1):
      left, right = word[:i], word[i:]
      for ch in _ASCII_LOWER:
        candidates.add(left + ch + right)

    best_term = ""
    best_df = 0
    for cand in candidates:
      if len(cand) < 4:
        continue
      if not self.has_term(cand):
        # Also allow synonym-table headwords (e.g. `healdess` -> `headless`).
        if cand in self.synonyms or cand in _GENERAL_QUERY_SYNONYMS:
          if best_df == 0 and (not best_term or cand < best_term):
            best_term = cand
        continue
      df = self.term_df_in_spans(cand, spans, total_entries)
      if df > best_df or (df == best_df and df > 0 and cand < best_term):
        best_df = df
        best_term = cand
    # Prefer direct catalog hit (df >= 2) or known lexicon headword.
    if best_df == 1 and best_term not in self.synonyms:
      best_term = ""
    self.edit1_cache[ck] = best_term
    return best_term

  def row_kind(self, idx: int, vendor: str, mod: str, sig: str) -> str:
    if idx < len(self.row_meta):
      meta = self.row_meta[idx]
      if isinstance(meta, list) and meta:
        return str(meta[0])
    return "doc" if is_prose_heading(vendor, mod, sig) else "api"

  def row_id(self, idx: int, vendor: str, layer: str, sig: str) -> str:
    if idx < len(self.row_ids):
      return str(self.row_ids[idx])
    return compute_row_id(vendor, layer, sig)

  def row_card_id(
      self, idx: int, vendor: str, mod: str, sig: str, purp: str
  ) -> tuple[str, int]:
    """Returns `(card_id_for_dedup, member_count)`."""
    if idx < len(self.row_meta):
      meta = self.row_meta[idx]
      if isinstance(meta, list) and len(meta) > 1 and meta[1]:
        cid = str(meta[1])
        members = self.cards.get(cid)
        return cid, (len(members) if members else 1)
    return compute_virtual_card_id(vendor, mod, sig, purp), 1

  def row_family_id(self, idx: int, vendor: str, sig: str, layer: str) -> str:
    if idx < len(self.row_meta):
      meta = self.row_meta[idx]
      if isinstance(meta, list) and len(meta) > 2:
        return str(meta[2] or "")
    return compute_virtual_family_id(vendor, sig, layer)


_RUNTIME_INDEX_CACHE: dict[
    int, tuple[Mapping[str, Any], int, _RuntimeIndex]
] = {}


def _index_rows_v2(
    entries: Sequence[Sequence[str]],
    start_idx: int,
    lexicon: Mapping[str, Any],
    compiled_concepts: Mapping[str, re.Pattern[str]],
) -> tuple[dict[str, list[tuple[int, int]]], bytes, list[int]]:
  """Indexes `entries[start_idx:]` into V2 postings + 4-byte dl buffer."""
  postings: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
  n_new = len(entries) - start_idx
  dl_buf = bytearray(max(0, n_new) * 4)
  sums = [0, 0, 0, 0]
  for offset in range(max(0, n_new)):
    idx = start_idx + offset
    v, mod, sig, purp, lyr, slv, _ = _default_row_7(entries[idx])
    name_t, sig_t = split_name_and_sig(v, mod, sig)
    cn, dln = tokenize_field(
        name_t,
        lexicon=lexicon,
        include_ident_chunks=True,
        include_concepts=True,
        compiled_concepts=compiled_concepts,
    )
    cs, dls = tokenize_field(
        sig_t,
        lexicon=lexicon,
        include_ident_chunks=True,
        include_concepts=True,
        compiled_concepts=compiled_concepts,
    )
    mod_extra = f"{v} {lyr} {slv}".strip()
    cm, dlm = tokenize_field(
        f"{mod} {mod_extra}",
        lexicon=lexicon,
        include_ident_chunks=False,
        include_concepts=True,
        compiled_concepts=compiled_concepts,
    )
    cp, dlp = tokenize_field(
        purp,
        lexicon=lexicon,
        include_ident_chunks=False,
        include_concepts=True,
        compiled_concepts=compiled_concepts,
    )
    vals = (
        min(255, max(1, dln)),
        min(255, max(1, dls)),
        min(255, max(1, dlm)),
        min(255, max(1, dlp)),
    )
    base = offset * 4
    for k in range(4):
      dl_buf[base + k] = vals[k]
      sums[k] += vals[k]
    for term in set(cn) | set(cs) | set(cm) | set(cp):
      postings[term].append((
          idx,
          pack_field_tf(
              cn.get(term, 0),
              cs.get(term, 0),
              cm.get(term, 0),
              cp.get(term, 0),
          ),
      ))
  return dict(postings), bytes(dl_buf), sums


def ensure_runtime_index(
    data: Mapping[str, Any], entries: Sequence[Sequence[str]]
) -> _RuntimeIndex:
  """Returns a cached `_RuntimeIndex` without mutating `data` in place."""
  cache_key = id(data)
  n_entries = len(entries)
  cached = _RUNTIME_INDEX_CACHE.get(cache_key)
  if cached is not None and cached[0] is data and cached[1] == n_entries:
    return cached[2]

  raw_lex = data.get("lexicon")
  lexicon: Mapping[str, Any] = raw_lex if isinstance(raw_lex, Mapping) else {}
  raw_ids = data.get("row_ids")
  row_ids: Sequence[str] = raw_ids if isinstance(raw_ids, list) else ()
  raw_meta = data.get("row_meta")
  row_meta: Sequence[Any] = raw_meta if isinstance(raw_meta, list) else ()
  raw_cards = data.get("cards")
  cards: Mapping[str, Sequence[int]] = (
      raw_cards if isinstance(raw_cards, Mapping) else {}
  )
  raw_fams = data.get("families")
  families: Mapping[str, Any] = (
      raw_fams if isinstance(raw_fams, Mapping) else {}
  )

  raw_idx = data.get("index")
  idx_doc_count = (
      int(raw_idx.get("doc_count", -1)) if isinstance(raw_idx, Mapping) else -1
  )
  can_use_prebuilt = (
      isinstance(raw_idx, Mapping)
      and 0 < idx_doc_count <= n_entries
      and (n_entries - idx_doc_count) <= 2000
  )

  if can_use_prebuilt:
    assert isinstance(raw_idx, Mapping)
    is_v2 = (
        raw_idx.get("encoding") == INDEX_ENCODING_V2
        or int(raw_idx.get("version", 1)) == INDEX_VERSION_V2
    )
    delta_postings: dict[str, list[tuple[int, int]]] = {}
    delta_dl = b""
    if n_entries > idx_doc_count:
      cc = (
          compile_compound_concepts(lexicon["compound_concepts"])
          if "compound_concepts" in lexicon
          else dict(_get_default_compiled_concepts())
      )
      delta_postings, delta_dl, _ = _index_rows_v2(
          entries, idx_doc_count, lexicon, cc
      )
    if is_v2:
      dl_val = raw_idx.get("dl", "")
      dl_bytes = decode_dl_hex(dl_val) if isinstance(dl_val, str) else b""
      raw_avg = raw_idx.get("avg_dl", (2.0, 4.0, 6.0, 10.0))
      avg_dl = tuple(max(1.0, float(raw_avg[k])) for k in range(4))
      rt = _RuntimeIndex(
          is_v2=True,
          doc_count=n_entries,
          base_doc_count=idx_doc_count,
          avg_dl=avg_dl,
          vendor_spans=raw_idx.get("vendor_spans", {}),
          dl_bytes=dl_bytes,
          postings_map=raw_idx.get("postings") or {},
          postings_tsv="",
          delta_postings=delta_postings,
          delta_dl=delta_dl,
          row_ids=row_ids,
          row_meta=row_meta,
          cards=cards,
          families=families,
          lexicon=lexicon,
      )
    else:
      dl_val = raw_idx.get("dl", "")
      if isinstance(dl_val, str) and dl_val:
        dl_bytes = binascii.a2b_base64(dl_val)
      elif isinstance(dl_val, list):
        flat = bytearray(idx_doc_count * 3)
        if dl_val and isinstance(dl_val[0], list):
          for i, trip in enumerate(dl_val[:idx_doc_count]):
            flat[i * 3] = min(255, int(trip[0]))
            flat[i * 3 + 1] = min(255, int(trip[1]))
            flat[i * 3 + 2] = min(255, int(trip[2]))
        else:
          for i, val in enumerate(dl_val[: len(flat)]):
            flat[i] = min(255, int(val))
        dl_bytes = bytes(flat)
      else:
        dl_bytes = bytes([1]) * (idx_doc_count * 3)
      raw_avg = raw_idx.get("avg_dl", (3.0, 3.0, 10.0))
      avg_dl = tuple(max(1.0, float(raw_avg[k])) for k in range(3))
      raw_tsv = raw_idx.get("postings_tsv", "")
      rt = _RuntimeIndex(
          is_v2=False,
          doc_count=n_entries,
          base_doc_count=idx_doc_count,
          avg_dl=avg_dl,
          vendor_spans=raw_idx.get("vendor_spans", {}),
          dl_bytes=dl_bytes,
          postings_map=raw_idx.get("postings") or raw_idx.get("terms") or {},
          postings_tsv=raw_tsv if isinstance(raw_tsv, str) else "",
          delta_postings=delta_postings,
          delta_dl=delta_dl,
          row_ids=row_ids,
          row_meta=row_meta,
          cards=cards,
          families=families,
          lexicon=lexicon,
      )
  else:
    cc = (
        compile_compound_concepts(lexicon["compound_concepts"])
        if "compound_concepts" in lexicon
        else dict(_get_default_compiled_concepts())
    )
    raw_post, dl_bytes, sums = _index_rows_v2(entries, 0, lexicon, cc)
    compact_map: dict[str, tuple[array.array[int], bytes]] = {}
    for term, pairs in raw_post.items():
      d_arr = array.array("I", (p[0] for p in pairs))
      t_bytes = bytes(p[1] for p in pairs)
      compact_map[term] = (d_arr, t_bytes)
    denom = max(1, n_entries)
    avg_dl = tuple(max(1.0, sums[k] / denom) for k in range(4))
    rt = _RuntimeIndex(
        is_v2=True,
        doc_count=n_entries,
        base_doc_count=n_entries,
        avg_dl=avg_dl,
        vendor_spans={},
        dl_bytes=dl_bytes,
        postings_map=compact_map,
        postings_tsv="",
        delta_postings={},
        delta_dl=b"",
        row_ids=row_ids,
        row_meta=row_meta,
        cards=cards,
        families=families,
        lexicon=lexicon,
    )

  if len(_RUNTIME_INDEX_CACHE) >= 16:
    _RUNTIME_INDEX_CACHE.pop(next(iter(_RUNTIME_INDEX_CACHE)))
  _RUNTIME_INDEX_CACHE[cache_key] = (data, n_entries, rt)
  return rt


# ---------------------------------------------------------------------------
# Stage 0: Query cleaning, classification, regex/glob helpers, intent priors
# ---------------------------------------------------------------------------
def _clean_query(query: str) -> str:
  q_clean = (query or "").strip()
  if _TRAILING_QUESTION_RE.match(q_clean):
    q_clean = q_clean.rstrip("?").strip() or q_clean
  return q_clean


def _is_literal_bracket_query(q_str: str) -> bool:
  if "[" not in q_str or "]" not in q_str:
    return False
  spans = _BRACKET_SPAN_RE.findall(q_str)
  if not spans:
    return False
  outside = _BRACKET_SPAN_RE.sub("", q_str)
  if re.search(r"[|\\^$+?\[\]]", outside):
    return False
  for inner in spans:
    if (
        not inner
        or inner.startswith("^")
        or "\\" in inner
        or _CHAR_RANGE_RE.search(inner)
        or (inner.isdigit() and len(inner) >= 2)
    ):
      return False
  return True


def _compile_glob_query(q_str: str) -> re.Pattern[str] | None:
  if "*" not in q_str or " " in q_str:
    return None
  if re.search(r"[|\\^$+?\[\]()]", q_str) or ".*" in q_str:
    return None
  if q_str.startswith("*") and len(q_str) > 1 and "*" not in q_str[1:]:
    return None
  escaped = re.escape(q_str).replace(r"\*", ".*")
  return re.compile(escaped, re.IGNORECASE)


def _is_regex_query(q_str: str) -> bool:
  if _is_literal_bracket_query(q_str):
    return False
  stripped = re.sub(r"\(\s*\)$", "", q_str).strip()
  if _REGEX_META_RE.search(stripped):
    return True
  if ("(" in stripped or ")" in stripped) and "|" in stripped:
    return True
  if re.search(r"\(\?[P<!:=]", stripped):
    return True
  return False


def _parse_ns_cmd_flag(q_norm: str) -> tuple[str, tuple[str, ...]] | None:
  """Parses `<ns>::<verb> [noun...] -<flag> [...]` into `(cmd_head, flags)`."""
  parts = q_norm.split()
  if not (2 <= len(parts) <= 5) or "::" not in parts[0]:
    return None
  first_fl = next(
      (
          i
          for i, p in enumerate(parts)
          if i >= 1 and p.startswith("-") and len(p) >= 2
      ),
      -1,
  )
  if first_fl < 1:
    return None
  if not all(re.match(r"^[a-z0-9_.:/{}-]+$", p) for p in parts[:first_fl]):
    return None
  if not all(re.match(r"^[a-z0-9_.:/{}<>-]+$", p) for p in parts[first_fl:]):
    return None
  flags = tuple(
      p for p in parts[first_fl:] if p.startswith("-") and len(p) >= 2
  )
  if not flags:
    return None
  return " ".join(parts[:first_fl]), flags


def _flag_in_sig(fl: str, sig_l: str) -> bool:
  """Returns True when `-flag` matches as a whole token (not a prefix)."""
  return bool(
      re.search(
          r"(?:^|[\s/\[])" + re.escape(fl) + r"(?:$|[\s/={<\[,\]])", sig_l
      )
  )


def _match_cmd_flag_bonus(
    q_norm: str, cmd_head: str, flags: tuple[str, ...], sig_l: str
) -> tuple[float, str]:
  """Scores a namespaced command+flag candidate with exact/prefix priority."""
  if not (
      sig_l == cmd_head
      or sig_l.startswith(cmd_head + " ")
      or sig_l.startswith(cmd_head + "/")
  ):
    return 0.0, ""
  if sig_l == q_norm:
    return 145.0, "exact_cmd_flag"
  if sig_l.startswith(q_norm):
    nxt = sig_l[len(q_norm)]
    if nxt in "/({[<=":
      return 141.0, "exact_cmd_flag"
    if nxt == " ":
      tail = sig_l[len(q_norm) + 1 :].lstrip()
      if tail.startswith("-"):
        return 135.0, "exact_cmd_flag"
      if re.search(r"\s-[a-z0-9]", " " + tail):
        return 136.0, "exact_cmd_flag"
      return 140.0, "exact_cmd_flag"
  if all(_flag_in_sig(fl, sig_l) for fl in flags):
    return 132.0, "exact_cmd_flag"
  return 112.0, "exact_cmd_head"


def _is_ident_shaped(q_str: str) -> bool:
  """Returns True when `q_str` looks like an exact API identifier."""
  s = re.sub(r"\(\s*\)$", "", q_str).strip()
  if not s or _is_regex_query(q_str) or _is_literal_bracket_query(q_str):
    return False
  parts = s.split()
  if len(parts) == 1:
    tok = parts[0]
    if tok.startswith("-"):
      return False
    if "." in tok or "::" in tok or "_" in tok:
      return bool(re.match(r"^[A-Za-z_][A-Za-z0-9_.:-]*$", tok))
    # Internal CamelCase like `HurrayRoughnessModel` or `ProjectFile`.
    if re.search(r"[a-z][A-Z]", tok) and re.match(
        r"^[A-Za-z][A-Za-z0-9]*$", tok
    ):
      return True
    return False
  if _parse_ns_cmd_flag(s.lower()) is not None:
    return True
  if len(parts) == 2:
    # `<ns>::<verb> <noun>` (e.g. `sigrity::add pdcResist`).
    if "::" in parts[0] and not parts[1].startswith("-"):
      return bool(re.match(r"^[A-Za-z0-9_.:-]+$", parts[1]))
    # `<Obj> Object` (CST header).
    if parts[1].lower() == "object" and parts[0][0].isupper():
      return True
  return False


def _is_flag_query(q_str: str) -> bool:
  parts = q_str.split()
  if not parts:
    return False
  if parts[0].startswith("-") and len(parts) <= 2:
    return True
  if (
      len(parts) == 2
      and parts[1].startswith("-")
      and len(parts[1]) >= 2
      and re.match(r"^[A-Za-z0-9_.\"-]+$", parts[0])
  ):
    return True
  if q_str.startswith('"') and " -" in q_str:
    return True
  return False


def _suggest_regex(q_str: str) -> str:
  toks = [
      re.escape(w)
      for w in _WORD_RE.findall(q_str)
      if len(w) >= 3 and w.lower() not in _STOPWORD_SET
  ]
  if not toks:
    return ""
  return "|".join(dict.fromkeys(toks[:5]))


@dataclasses.dataclass(frozen=True)
class _IntentPriors:
  vendors: frozenset[str]
  solvers: frozenset[str]
  layers: frozenset[str]
  doc_seeking: bool
  has_action_verb: bool
  mentions_non_core_ansys: bool


def _cue_matches(cue: str, ql: str, word_set: set[str]) -> bool:
  """Matches a lexicon intent cue cleanly on token boundaries."""
  if cue.isalnum():
    return cue in word_set
  if cue not in ql:
    return False
  return bool(
      re.search(r"(?<![a-z0-9])" + re.escape(cue) + r"(?![a-z0-9])", ql)
  )


def _extract_intent_priors(
    q_clean: str,
    rt: _RuntimeIndex,
    filters: ResolvedFilters,
    eff_vendor: str = "",
) -> _IntentPriors:
  """Extracts soft vendor/solver/layer intent priors solely from `lexicon.intents`."""
  ql = q_clean.lower()
  words = [w.lower() for w in _WORD_RE.findall(q_clean)]
  word_set = set(words)
  vendors: set[str] = set()
  solvers: set[str] = set()
  layers: set[str] = set()

  if not eff_vendor:
    for cue, val in rt.intent_vendors.items():
      if _cue_matches(cue, ql, word_set):
        vendors.update(val.split("|"))
  elif eff_vendor == "ansys":
    # Preserve `aedt` vs `pyedb` sub-vendor intent identically across router
    # (`--vendor ansys`) and standalone `query_ansys_api.py`.
    for cue, val in rt.intent_vendors.items():
      if _cue_matches(cue, ql, word_set):
        targets = val.split("|")
        if len(targets) == 1 and targets[0] in ANSYS_VENDORS:
          vendors.add(targets[0])

  if not filters.solver_norm:
    for cue, val in rt.intent_solvers.items():
      if _cue_matches(cue, ql, word_set):
        solvers.update(val.split("|"))

  if not filters.layer_norm:
    for cue, val in rt.intent_layers.items():
      if _cue_matches(cue, ql, word_set):
        for target in val.split("|"):
          if target == "python":
            layers.update(ALL_PYTHON_LAYERS)
          else:
            layers.add(target)

  doc_seeking = bool(word_set & _DOC_SEEKING_WORDS)
  has_action_verb = bool(
      words and (words[0] in _ACTION_VERBS or bool(word_set & _ACTION_VERBS))
  )
  if word_set & {"class", "constructor", "init", "object"}:
    has_action_verb = False
  mentions_non_core = bool(word_set & NON_CORE_SOLVER_TOKENS)

  return _IntentPriors(
      vendors=frozenset(vendors),
      solvers=frozenset(solvers),
      layers=frozenset(layers),
      doc_seeking=doc_seeking,
      has_action_verb=has_action_verb,
      mentions_non_core_ansys=mentions_non_core,
  )


# ---------------------------------------------------------------------------
# Row filtering helper
# ---------------------------------------------------------------------------
def _row_matches_filters(
    v: str,
    mod: str,
    lyr: str,
    slv: str,
    ver: str,
    kind: str,
    filters: ResolvedFilters,
    *,
    strict: bool,
) -> tuple[bool, bool]:
  """Returns `(passes, is_exact_primary_match)`."""
  if filters.vendor_norm:
    if filters.vendor_norm == "ansys":
      if v not in ANSYS_VENDORS:
        return False, False
    elif v != filters.vendor_norm:
      return False, False
  if filters.kind_norm in ("api", "doc") and kind != filters.kind_norm:
    return False, False
  exact = True
  if filters.layer_set:
    if lyr in filters.layer_set:
      pass
    elif not strict and lyr in filters.layer_fallback_set:
      exact = False
    else:
      return False, False
  if filters.solver_norm:
    if slv == filters.solver_norm:
      pass
    elif not strict and slv in filters.solver_fallback_set:
      exact = False
    else:
      return False, False
  if filters.verified_norm and ver != filters.verified_norm:
    return False, False
  if filters.mod_norm and filters.mod_norm not in mod.lower():
    return False, False
  return True, exact


# ---------------------------------------------------------------------------
# Query concept construction (atomic compound concepts + synonyms + morph)
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class _QueryConcept:
  weight: float
  idf: float
  label: str
  is_oov: bool
  was_repaired: bool
  is_redundant_vendor: bool
  # `(term, weight, is_primary_or_morph)`
  variants: tuple[tuple[str, float, bool], ...]
  is_additive_bonus: bool = False


def _build_query_concepts(
    q_clean: str,
    rt: _RuntimeIndex,
    eff_vendor: str,
    spans: Sequence[tuple[int, int]],
    total_entries: int,
    scope_key: str,
    scope_n: int,
    *,
    allow_edit1: bool,
) -> tuple[list[_QueryConcept], list[str], list[str]]:
  """Builds weighted query concepts, stopword-stripped ordered words, and joins."""
  max_idf = math.log(1.0 + scope_n)
  redundant_v = _VENDOR_REDUNDANT_TOKENS.get(eff_vendor, frozenset())
  all_stop = rt.stopwords | _EXTRA_QUERY_STOPWORDS

  def calc_idf(df: int) -> float:
    if df <= 0:
      return max_idf
    return max(0.05, math.log(1.0 + (scope_n - df + 0.5) / (df + 0.5)))

  # Multi-word compound concepts (e.g. `wave port` -> `__wave_port__`) receive
  # full concept weight while downweighting their raw constituent words so a
  # generic single token does not overwhelm the bound phrase; single-word
  # concepts keep a soft additive bonus.
  concepts: list[_QueryConcept] = []
  bound_multiword_toks: set[str] = set()
  if rt.is_v2 and _W_CONCEPT_BONUS > 0.0:
    for c_tok, rx in rt.compiled_concepts.items():
      m_c = rx.search(q_clean)
      if m_c:
        df = rt.term_df_in_spans(c_tok, spans, total_entries)
        if df > 0:
          m_words = [
              singularize_token(w)
              for w in _WORD_RE.findall(m_c.group(0).lower())
              if len(w) >= 2
          ]
          is_multiword = len(m_words) >= 2
          if is_multiword:
            bound_multiword_toks.update(m_words)
          concepts.append(
              _QueryConcept(
                  weight=(
                      _W_BOUND_MULTIWORD_CONCEPT
                      if is_multiword
                      else _W_CONCEPT_BONUS
                  ),
                  idf=calc_idf(df),
                  label=c_tok,
                  is_oov=False,
                  was_repaired=False,
                  is_redundant_vendor=False,
                  variants=((c_tok, 1.0, True),),
                  is_additive_bonus=not is_multiword,
              )
          )

  # Extract stopword-stripped ordered content words for proximity and joins.
  all_raw_words = _WORD_RE.findall(q_clean)
  ordered_content: list[str] = []
  content_words: list[str] = []
  for w in all_raw_words:
    wl = w.lower()
    if len(wl) < 2 or wl in all_stop:
      continue
    content_words.append(w)
    ordered_content.append(singularize_token(wl))
  if not content_words and not concepts:
    # Preserve stopwords if the entire query consisted of stopwords.
    content_words = [w for w in all_raw_words if len(w) >= 2]

  # Check universal IEEE/EDA phrase-to-acronym matches on both raw and
  # stopword-stripped sequences (e.g. `quality factor` -> `qfactor`).
  q_words_low = [w.lower() for w in all_raw_words]
  q_words_sing = [singularize_token(w) for w in q_words_low]
  phrase_acronyms: list[str] = []
  for phrase, acr in _UNIVERSAL_PHRASE_ACRONYMS:
    plen = len(phrase)
    matched_acr = False
    for seq in (ordered_content, q_words_low, q_words_sing):
      if len(seq) < plen:
        continue
      for i in range(len(seq) - plen + 1):
        if tuple(seq[i : i + plen]) == phrase:
          matched_acr = True
          break
      if matched_acr:
        break
    if matched_acr and acr not in phrase_acronyms:
      phrase_acronyms.append(acr)

  # Adjacent-word joins (`create` + `airbox` -> `createairbox`, `pin` + `group`
  # -> `pingroup`, `tree` + `path` -> `treepath`).
  adj_joins: list[str] = []
  for i in range(len(ordered_content) - 1):
    a, b = ordered_content[i], ordered_content[i + 1]
    if len(a) >= 2 and len(b) >= 2:
      joined = a + b
      if joined not in adj_joins:
        adj_joins.append(joined)

  # Expand CamelCase identifiers in query ONLY when the whole token is OOV
  # (prevents splitting `IdEM` -> `id`+`em` or `PowerDC` -> `power`+`dc`).
  expanded_items: list[tuple[str, str]] = []
  seen_labels: set[str] = set()
  for w in content_words:
    wl = w.lower()
    sing = singularize_token(wl)
    if sing not in seen_labels:
      seen_labels.add(sing)
      expanded_items.append((w, sing))
    subs = split_camel_token(w)
    if len(subs) > 1 and rt.term_df_in_spans(sing, spans, total_entries) == 0:
      for sub in subs:
        sub_s = singularize_token(sub)
        if sub_s not in all_stop and sub_s not in seen_labels:
          seen_labels.add(sub_s)
          expanded_items.append((sub, sub_s))

  syn_df_cap = min(1200, max(50, int(scope_n * 0.15)))
  syn_sources = (
      (rt.synonyms, _W_LEGACY_SYNONYM),
      (_GENERAL_QUERY_SYNONYMS, _W_SYNONYM),
  )

  for orig_w, sing in expanded_items:
    wl = orig_w.lower()
    is_red = sing in redundant_v or wl in redundant_v
    cw = (
        0.25
        if is_red
        else (_W_BOUND_COMPONENT_SCALE if sing in bound_multiword_toks else 1.0)
    )

    var_map: dict[str, tuple[float, bool]] = {}

    def add_var(term: str, wt: float, is_prim: bool) -> None:
      prev = var_map.get(term)
      if prev is None or wt > prev[0]:
        var_map[term] = (wt, is_prim or (prev[1] if prev else False))

    df_sing = rt.term_df_in_spans(sing, spans, total_entries)
    # Schema 1.4 indexes `sing` on every doc containing `wl`, so decoding the
    # plural `wl` posting list as well is redundant when `df_sing > 0`.
    df_raw = (
        df_sing
        if (wl == sing or (rt.is_v2 and df_sing > 0))
        else rt.term_df_in_spans(wl, spans, total_entries)
    )
    primary_df = 0
    if df_sing > 0:
      add_var(sing, 1.0, True)
      primary_df = df_sing
    if wl != sing and df_raw > 0 and not (rt.is_v2 and df_sing > 0):
      add_var(wl, 1.0, True)
      primary_df = min(primary_df, df_raw) if primary_df else df_raw

    was_repaired = False
    if primary_df == 0:
      # Check morphological variants first (e.g. `sanitizing` -> `sanitize`,
      # `healing` -> `heal`, `parameterized` -> `parameterize`).
      for mv in _morph_variants(wl) + (
          _morph_variants(sing) if sing != wl else ()
      ):
        df_m = rt.term_df_in_spans(mv, spans, total_entries)
        if df_m > 0:
          add_var(mv, _W_MORPH, True)
          primary_df = min(primary_df, df_m) if primary_df else df_m
      # O(1) Damerau-Levenshtein distance-1 typo repair (e.g. `exoprt`->`export`).
      if primary_df == 0 and allow_edit1 and len(wl) >= 5:
        repaired = rt.repair_edit1(wl, scope_key, spans, total_entries)
        if not repaired and sing != wl and len(sing) >= 5:
          repaired = rt.repair_edit1(sing, scope_key, spans, total_entries)
        if repaired:
          was_repaired = True
          df_r = rt.term_df_in_spans(repaired, spans, total_entries)
          if df_r > 0:
            add_var(repaired, _W_EDIT1, True)
            primary_df = df_r
          # Expand synonyms of repaired word too (e.g. `healdess`->`headless`).
          for syn_src, syn_w in syn_sources:
            if syn_w <= 0.0:
              continue
            for syn in syn_src.get(repaired, ()):
              df_s = rt.term_df_in_spans(syn, spans, total_entries)
              if 0 < df_s <= syn_df_cap:
                add_var(syn, syn_w, False)
    else:
      for mv in _morph_variants(wl) + (
          _morph_variants(sing) if sing != wl else ()
      ):
        if mv not in var_map and rt.has_term(mv):
          df_m = rt.term_df_in_spans(mv, spans, total_entries)
          if df_m > 0:
            add_var(mv, _W_MORPH, True)

    # Compound splits & query-time synonyms (capped DF).
    if _W_SYNONYM > 0.0:
      for comp in rt.compound_splits.get(sing, ()):
        if comp not in var_map and rt.has_term(comp):
          df_s = rt.term_df_in_spans(comp, spans, total_entries)
          if 0 < df_s <= syn_df_cap:
            add_var(comp, _W_SYNONYM, False)
    for syn_src, syn_w in syn_sources:
      if syn_w <= 0.0:
        continue
      for key_s in (sing, wl):
        for syn in syn_src.get(key_s, ()):
          if syn not in var_map and rt.has_term(syn):
            df_s = rt.term_df_in_spans(syn, spans, total_entries)
            if 0 < df_s <= syn_df_cap:
              add_var(syn, syn_w, False)

    is_oov = primary_df == 0 and not was_repaired
    c_idf = calc_idf(primary_df)
    variants_tuple = tuple((t, wt, ip) for t, (wt, ip) in var_map.items())
    concepts.append(
        _QueryConcept(
            weight=cw,
            idf=c_idf,
            label=sing,
            is_oov=is_oov,
            was_repaired=was_repaired,
            is_redundant_vendor=is_red,
            variants=variants_tuple,
        )
    )

  # Add matched universal IEEE/EDA phrase acronyms as gentle additive concepts
  # (only when they have postings in scope; never inflate OOV denominator).
  for acr in phrase_acronyms:
    if acr in seen_labels:
      continue
    df_a = rt.term_df_in_spans(acr, spans, total_entries)
    if df_a > 0:
      concepts.append(
          _QueryConcept(
              weight=_W_ACRONYM,
              idf=calc_idf(df_a),
              label=acr,
              is_oov=False,
              was_repaired=False,
              is_redundant_vendor=False,
              variants=((acr, 1.0, True),),
          )
      )

  return concepts, ordered_content, adj_joins


# ---------------------------------------------------------------------------
# Stage 1b: Field-weighted BM25F scoring over vendor spans
# ---------------------------------------------------------------------------
def _score_bm25f(
    concepts: Sequence[_QueryConcept],
    rt: _RuntimeIndex,
    entries: Sequence[Sequence[str]],
    spans: Sequence[tuple[int, int]],
    total_entries: int,
    scope_n: int,
    scope_avg_dl: tuple[float, ...],
    filters: ResolvedFilters,
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
    *,
    strict: bool,
) -> tuple[
    dict[int, float], dict[int, float], dict[int, float], dict[int, bool]
]:
  """Returns `(bm25, cov_idf, prim_idf, exact_filter_map)` keyed by `doc_id`."""
  has_row_filter = bool(
      filters.vendor_norm
      or filters.layer_set
      or filters.solver_norm
      or filters.verified_norm
      or filters.mod_norm
      or filters.kind_norm in ("api", "doc")
  )
  # When vendor_spans already isolated the vendor and no other filters exist,
  # skip per-doc row filter checks completely for maximum speed.
  span_isolated_vendor = (
      bool(filters.vendor_norm)
      and bool(rt.vendor_spans)
      and total_entries == rt.base_doc_count
      and (
          filters.vendor_norm in rt.vendor_spans
          or (
              filters.vendor_norm == "ansys"
              and ("aedt" in rt.vendor_spans or "pyedb" in rt.vendor_spans)
          )
      )
  )
  need_filter_check = has_row_filter and not (
      span_isolated_vendor
      and not filters.layer_set
      and not filters.solver_norm
      and not filters.verified_norm
      and not filters.mod_norm
      and filters.kind_norm not in ("api", "doc")
  )

  doc_bm25: dict[int, float] = {}
  doc_cov: dict[int, float] = {}
  doc_prim: dict[int, float] = {}
  doc_exact: dict[int, bool] = {}
  filter_cache: dict[int, int] = {}  # 0=fail, 1=fallback, 2=exact

  k1 = _BM25_K1
  k1_p1 = k1 + 1.0
  dl = rt.dl_bytes
  delta_dl = rt.delta_dl
  base_n = rt.base_doc_count
  full_span = len(spans) == 1 and spans[0] == (0, total_entries)

  def check_doc(d: int) -> bool:
    st = filter_cache.get(d)
    if st is not None:
      return st > 0
    v, mod, sig, _, lyr, slv, ver = row_fn(entries[d])
    rk = (
        rt.row_kind(d, v, mod, sig)
        if filters.kind_norm in ("api", "doc")
        else ""
    )
    ok_f, ex_f = _row_matches_filters(
        v, mod, lyr, slv, ver, rk, filters, strict=strict
    )
    if ok_f:
      filter_cache[d] = 2 if ex_f else 1
      doc_exact[d] = ex_f
      return True
    filter_cache[d] = 0
    return False

  if rt.is_v2:
    wn, ws, wm, wp = _V2_FIELD_WEIGHTS
    bn, bs, bm, bp = _V2_FIELD_B
    an, as_, am, ap = scope_avg_dl
    inv_an, inv_as, inv_am, inv_ap = 1.0 / an, 1.0 / as_, 1.0 / am, 1.0 / ap
    om_bn, om_bs, om_bm, om_bp = 1.0 - bn, 1.0 - bs, 1.0 - bm, 1.0 - bp
    lut_n = tuple(wn / (om_bn + bn * (i or 1) * inv_an) for i in range(256))
    lut_s = tuple(ws / (om_bs + bs * (i or 1) * inv_as) for i in range(256))
    lut_m = tuple(wm / (om_bm + bm * (i or 1) * inv_am) for i in range(256))
    lut_p = tuple(wp / (om_bp + bp * (i or 1) * inv_ap) for i in range(256))
    bm_get = doc_bm25.get
    cov_get = doc_cov.get
    prim_get = doc_prim.get

    for c in concepts:
      variants = c.variants
      if not variants:
        continue
      cw = c.weight
      c_idf = c.idf
      cw_idf = cw * c_idf
      if len(variants) == 1:
        term, vw, is_prim = variants[0]
        pair = rt.get_postings_v2(term)
        if pair is None:
          continue
        doc_ids, tfs = pair
        if full_span:
          slices: Sequence[tuple[int, int]] = ((0, len(doc_ids)),)
          df = len(doc_ids)
        else:
          slices_list = []
          df = 0
          for lo, hi in spans:
            i0 = bisect.bisect_left(doc_ids, lo)
            i1 = bisect.bisect_left(doc_ids, hi)
            if i1 > i0:
              slices_list.append((i0, i1))
              df += i1 - i0
          if df == 0:
            continue
          slices = slices_list
        t_idf = max(0.05, math.log(1.0 + (scope_n - df + 0.5) / (df + 0.5)))
        if not is_prim and t_idf > c_idf * _W_SYN_IDF_CAP:
          t_idf = c_idf * _W_SYN_IDF_CAP
        scale = cw * t_idf * vw * k1_p1
        cov_inc = (
            0.0
            if c.is_additive_bonus
            else cw_idf * (vw if is_prim else _W_SYN_COV)
        )
        prim_inc = (
            0.0 if c.is_additive_bonus else (cw_idf * vw if is_prim else 0.0)
        )
        for i0, i1 in slices:
          for pos in range(i0, i1):
            d = doc_ids[pos]
            if need_filter_check and not check_doc(d):
              continue
            p_tf = tfs[pos]
            if d < base_n:
              b_off = d << 2
              tf_norm = (
                  ((p_tf >> 6) & 3) * lut_n[dl[b_off]]
                  + ((p_tf >> 4) & 3) * lut_s[dl[b_off + 1]]
                  + ((p_tf >> 2) & 3) * lut_m[dl[b_off + 2]]
                  + (p_tf & 3) * lut_p[dl[b_off + 3]]
              )
            else:
              b_off = (d - base_n) << 2
              tf_norm = (
                  ((p_tf >> 6) & 3) * lut_n[delta_dl[b_off]]
                  + ((p_tf >> 4) & 3) * lut_s[delta_dl[b_off + 1]]
                  + ((p_tf >> 2) & 3) * lut_m[delta_dl[b_off + 2]]
                  + (p_tf & 3) * lut_p[delta_dl[b_off + 3]]
              )
            doc_bm25[d] = bm_get(d, 0.0) + scale * tf_norm / (tf_norm + k1)
            if cov_inc:
              doc_cov[d] = cov_get(d, 0.0) + cov_inc
            if prim_inc:
              doc_prim[d] = prim_get(d, 0.0) + prim_inc
        continue

      c_best_score: dict[int, float] = {}
      c_best_cov: dict[int, float] = {}
      c_best_prim: dict[int, float] = {}
      bs_get = c_best_score.get
      bc_get = c_best_cov.get
      bp_get = c_best_prim.get
      c_idf_cap = c_idf * _W_SYN_IDF_CAP
      for term, vw, is_prim in variants:
        pair = rt.get_postings_v2(term)
        if pair is None:
          continue
        doc_ids, tfs = pair
        if full_span:
          slices = ((0, len(doc_ids)),)
          df = len(doc_ids)
        else:
          slices_list = []
          df = 0
          for lo, hi in spans:
            i0 = bisect.bisect_left(doc_ids, lo)
            i1 = bisect.bisect_left(doc_ids, hi)
            if i1 > i0:
              slices_list.append((i0, i1))
              df += i1 - i0
          if df == 0:
            continue
          slices = slices_list
        t_idf = max(0.05, math.log(1.0 + (scope_n - df + 0.5) / (df + 0.5)))
        if not is_prim and t_idf > c_idf_cap:
          t_idf = c_idf_cap
        elif vw < 1.0 and t_idf > c_idf:
          t_idf = c_idf
        scale = t_idf * vw * k1_p1
        cov_val = vw if is_prim else _W_SYN_COV

        for i0, i1 in slices:
          for pos in range(i0, i1):
            d = doc_ids[pos]
            if need_filter_check and not check_doc(d):
              continue
            p_tf = tfs[pos]
            if d < base_n:
              b_off = d << 2
              tf_norm = (
                  ((p_tf >> 6) & 3) * lut_n[dl[b_off]]
                  + ((p_tf >> 4) & 3) * lut_s[dl[b_off + 1]]
                  + ((p_tf >> 2) & 3) * lut_m[dl[b_off + 2]]
                  + (p_tf & 3) * lut_p[dl[b_off + 3]]
              )
            else:
              b_off = (d - base_n) << 2
              tf_norm = (
                  ((p_tf >> 6) & 3) * lut_n[delta_dl[b_off]]
                  + ((p_tf >> 4) & 3) * lut_s[delta_dl[b_off + 1]]
                  + ((p_tf >> 2) & 3) * lut_m[delta_dl[b_off + 2]]
                  + (p_tf & 3) * lut_p[delta_dl[b_off + 3]]
              )
            sc = scale * tf_norm / (tf_norm + k1)
            prev_s = bs_get(d)
            if prev_s is None or sc > prev_s:
              c_best_score[d] = sc
            prev_c = bc_get(d)
            if prev_c is None or cov_val > prev_c:
              c_best_cov[d] = cov_val
            if is_prim:
              prev_p = bp_get(d)
              if prev_p is None or vw > prev_p:
                c_best_prim[d] = vw

      for d, sc in c_best_score.items():
        doc_bm25[d] = bm_get(d, 0.0) + cw * sc
        if not c.is_additive_bonus:
          doc_cov[d] = cov_get(d, 0.0) + cw_idf * c_best_cov[d]
      if not c.is_additive_bonus:
        for d, pv in c_best_prim.items():
          doc_prim[d] = prim_get(d, 0.0) + cw_idf * pv
  else:
    ws, wm, wp = _V1_FIELD_WEIGHTS
    bs, bm, bp = _V1_FIELD_B
    as_, am, ap = scope_avg_dl
    inv_as, inv_am, inv_ap = 1.0 / as_, 1.0 / am, 1.0 / ap
    om_bs, om_bm, om_bp = 1.0 - bs, 1.0 - bm, 1.0 - bp
    lut_s = tuple(ws / (om_bs + bs * (i or 1) * inv_as) for i in range(256))
    lut_m = tuple(wm / (om_bm + bm * (i or 1) * inv_am) for i in range(256))
    lut_p = tuple(wp / (om_bp + bp * (i or 1) * inv_ap) for i in range(256))
    bm_get = doc_bm25.get
    cov_get = doc_cov.get
    prim_get = doc_prim.get

    for c in concepts:
      variants = c.variants
      if not variants:
        continue
      cw = c.weight
      c_idf = c.idf
      cw_idf = cw * c_idf
      if len(variants) == 1:
        term, vw, is_prim = variants[0]
        arr = rt.get_postings_v1(term)
        if arr is None:
          continue
        if full_span:
          slices = ((0, len(arr)),)
          df = len(arr)
        else:
          slices_list = []
          df = 0
          for lo, hi in spans:
            i0 = bisect.bisect_left(arr, lo << 9)
            i1 = bisect.bisect_left(arr, hi << 9)
            if i1 > i0:
              slices_list.append((i0, i1))
              df += i1 - i0
          if df == 0:
            continue
          slices = slices_list
        t_idf = max(0.05, math.log(1.0 + (scope_n - df + 0.5) / (df + 0.5)))
        if not is_prim and t_idf > c_idf * _W_SYN_IDF_CAP:
          t_idf = c_idf * _W_SYN_IDF_CAP
        scale = cw * t_idf * vw * k1_p1
        cov_inc = (
            0.0
            if c.is_additive_bonus
            else cw_idf * (vw if is_prim else _W_SYN_COV)
        )
        prim_inc = (
            0.0 if c.is_additive_bonus else (cw_idf * vw if is_prim else 0.0)
        )
        for i0, i1 in slices:
          for pos in range(i0, i1):
            packed = arr[pos]
            d = packed >> 9
            if need_filter_check and not check_doc(d):
              continue
            if d < base_n:
              b_off = d * 3
              tf_norm = (
                  ((packed >> 6) & 7) * lut_s[dl[b_off]]
                  + ((packed >> 3) & 7) * lut_m[dl[b_off + 1]]
                  + (packed & 7) * lut_p[dl[b_off + 2]]
              )
            else:
              b_off = (d - base_n) << 2
              ds_idx = min(255, delta_dl[b_off] + delta_dl[b_off + 1])
              tf_norm = (
                  ((packed >> 6) & 7) * lut_s[ds_idx]
                  + ((packed >> 3) & 7) * lut_m[delta_dl[b_off + 2]]
                  + (packed & 7) * lut_p[delta_dl[b_off + 3]]
              )
            doc_bm25[d] = bm_get(d, 0.0) + scale * tf_norm / (tf_norm + k1)
            if cov_inc:
              doc_cov[d] = cov_get(d, 0.0) + cov_inc
            if prim_inc:
              doc_prim[d] = prim_get(d, 0.0) + prim_inc
        continue

      c_best_score = {}
      c_best_cov = {}
      c_best_prim = {}
      bs_get = c_best_score.get
      bc_get = c_best_cov.get
      bp_get = c_best_prim.get
      c_idf_cap = c_idf * _W_SYN_IDF_CAP
      for term, vw, is_prim in variants:
        arr = rt.get_postings_v1(term)
        if arr is None:
          continue
        if full_span:
          slices = ((0, len(arr)),)
          df = len(arr)
        else:
          slices_list = []
          df = 0
          for lo, hi in spans:
            i0 = bisect.bisect_left(arr, lo << 9)
            i1 = bisect.bisect_left(arr, hi << 9)
            if i1 > i0:
              slices_list.append((i0, i1))
              df += i1 - i0
          if df == 0:
            continue
          slices = slices_list
        t_idf = max(0.05, math.log(1.0 + (scope_n - df + 0.5) / (df + 0.5)))
        if not is_prim and t_idf > c_idf_cap:
          t_idf = c_idf_cap
        elif vw < 1.0 and t_idf > c_idf:
          t_idf = c_idf
        scale = t_idf * vw * k1_p1
        cov_val = vw if is_prim else _W_SYN_COV

        for i0, i1 in slices:
          for pos in range(i0, i1):
            packed = arr[pos]
            d = packed >> 9
            if need_filter_check and not check_doc(d):
              continue
            if d < base_n:
              b_off = d * 3
              tf_norm = (
                  ((packed >> 6) & 7) * lut_s[dl[b_off]]
                  + ((packed >> 3) & 7) * lut_m[dl[b_off + 1]]
                  + (packed & 7) * lut_p[dl[b_off + 2]]
              )
            else:
              b_off = (d - base_n) << 2
              ds_idx = min(255, delta_dl[b_off] + delta_dl[b_off + 1])
              tf_norm = (
                  ((packed >> 6) & 7) * lut_s[ds_idx]
                  + ((packed >> 3) & 7) * lut_m[delta_dl[b_off + 2]]
                  + (packed & 7) * lut_p[delta_dl[b_off + 3]]
              )
            sc = scale * tf_norm / (tf_norm + k1)
            prev_s = bs_get(d)
            if prev_s is None or sc > prev_s:
              c_best_score[d] = sc
            prev_c = bc_get(d)
            if prev_c is None or cov_val > prev_c:
              c_best_cov[d] = cov_val
            if is_prim:
              prev_p = bp_get(d)
              if prev_p is None or vw > prev_p:
                c_best_prim[d] = vw

      for d, sc in c_best_score.items():
        doc_bm25[d] = bm_get(d, 0.0) + cw * sc
        if not c.is_additive_bonus:
          doc_cov[d] = cov_get(d, 0.0) + cw_idf * c_best_cov[d]
      if not c.is_additive_bonus:
        for d, pv in c_best_prim.items():
          doc_prim[d] = prim_get(d, 0.0) + cw_idf * pv

  return doc_bm25, doc_cov, doc_prim, doc_exact


# ---------------------------------------------------------------------------
# Stage 1a: Exact & prefix identifier candidate lookup
# ---------------------------------------------------------------------------
def _damerau_levenshtein_le1(a: str, b: str) -> bool:
  """Returns True if Damerau-Levenshtein distance between `a` and `b` <= 1."""
  la, lb = len(a), len(b)
  if abs(la - lb) > 1:
    return False
  if a == b:
    return True
  if la == lb:
    diffs = [i for i in range(la) if a[i] != b[i]]
    if len(diffs) == 1:
      return True
    if (
        len(diffs) == 2
        and diffs[1] == diffs[0] + 1
        and a[diffs[0]] == b[diffs[1]]
        and a[diffs[1]] == b[diffs[0]]
    ):
      return True
    return False
  short, long_ = (a, b) if la < lb else (b, a)
  i = j = 0
  skipped = False
  while i < len(short) and j < len(long_):
    if short[i] == long_[j]:
      i += 1
      j += 1
    elif not skipped:
      skipped = True
      j += 1
    else:
      return False
  return True


def _lookup_ident_candidates(
    q_clean: str,
    ident: _IdentIndex,
    entries: Sequence[Sequence[str]],
    rt: _RuntimeIndex,
    filters: ResolvedFilters,
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
    *,
    is_flag: bool,
    is_ident: bool,
    strict: bool,
) -> tuple[dict[int, tuple[float, str]], bool]:
  """Returns `({doc_id: (bonus, why_tag)}, has_verified_symbol_match)`."""
  q_norm = re.sub(r"\(\s*\)$", "", q_clean).strip().lower()
  if q_norm.startswith('"') and q_norm.endswith('"') and len(q_norm) > 2:
    q_norm = q_norm[1:-1].strip()
  hits: dict[int, tuple[float, str]] = {}
  verified_match = False

  def record(docs: Sequence[int], bonus: float, tag: str, ver: bool) -> None:
    nonlocal verified_match
    for d in docs:
      v, mod, sig, _, lyr, slv, verf = row_fn(entries[d])
      rk = (
          rt.row_kind(d, v, mod, sig)
          if filters.kind_norm in ("api", "doc")
          else ""
      )
      ok_f, ex_f = _row_matches_filters(
          v, mod, lyr, slv, verf, rk, filters, strict=strict
      )
      if not ok_f:
        continue
      adj = bonus + (_W_EXACT_FILTER if ex_f else 0.0)
      prev = hits.get(d)
      if prev is None or adj > prev[0]:
        hits[d] = (adj, tag)
      if ver:
        verified_match = True

  def record_flag_ranked(
      docs: Sequence[int], base_bonus: float, tag: str
  ) -> None:
    for d in docs:
      sig_l = str(entries[d][2]).strip().lower()
      b = base_bonus
      if sig_l == q_norm:
        b = max(b, 145.0)
      elif sig_l.startswith(q_norm) and (
          len(sig_l) == len(q_norm) or sig_l[len(q_norm)] in " /({[<=;"
      ):
        tail = sig_l[len(q_norm) :].lstrip()
        has_extra = bool(re.search(r"(?:^|\s)-[a-z0-9]", tail))
        b = max(b, 133.0 if has_extra else 138.0)
      record((d,), b, tag, True)

  if is_flag:
    bin_name, flags = _extract_cli_bin_and_flags(q_clean)
    if bin_name and flags:
      key = f"{bin_name} {flags[0]}"
      record_flag_ranked(
          ident.cli_flag_map.get(key, ()), 125.0, "exact_cli_flag"
      )
      if bin_name.endswith(".exe"):
        record_flag_ranked(
            ident.cli_flag_map.get(f"{bin_name[:-4]} {flags[0]}", ()),
            125.0,
            "exact_cli_flag",
        )
    elif q_norm.startswith("-"):
      first_fl = q_norm.split(None, 1)[0]
      record_flag_ranked(ident.flag_map.get(first_fl, ()), 95.0, "exact_flag")
      record_flag_ranked(ident.full_map.get(first_fl, ()), 110.0, "exact_flag")
    return hits, verified_match

  # Handle 2..5-token `<ns>::<verb> [noun...] -<flag> [...]`.
  parts = q_norm.split()
  parsed_cf = _parse_ns_cmd_flag(q_norm)
  if parsed_cf is not None:
    cmd_head, cmd_flags = parsed_cf
    cand_cf: list[int] = []
    seen_cf: set[int] = set()
    for src in (
        ident.full_map.get(cmd_head, ()),
        ident.sig_head_map.get(cmd_head, ()),
        ident.cli_flag_map.get(f"{parts[0]} {cmd_flags[0]}", ()),
    ):
      for d in src:
        if d not in seen_cf:
          seen_cf.add(d)
          cand_cf.append(d)
    flag_scored: list[tuple[int, float, str]] = []
    head_docs: list[int] = []
    for d in cand_cf:
      b_cf, t_cf = _match_cmd_flag_bonus(
          q_norm, cmd_head, cmd_flags, str(entries[d][2]).strip().lower()
      )
      if t_cf == "exact_cmd_flag":
        flag_scored.append((d, b_cf, t_cf))
      elif t_cf == "exact_cmd_head":
        head_docs.append(d)
    if flag_scored:
      for d, b_cf, t_cf in flag_scored:
        record((d,), b_cf, t_cf, True)
      return hits, verified_match
    if head_docs:
      record(head_docs, 112.0, "exact_cmd_head", True)
      return hits, verified_match

  # Exact lookups in priority order.
  record(ident.full_map.get(q_norm, ()), 120.0, "exact_full", True)
  record(ident.sig_head_map.get(q_norm, ()), 108.0, "exact_sig_head", True)
  record(ident.class_leaf_map.get(q_norm, ()), 102.0, "exact_class_leaf", True)
  record(ident.leaf_map.get(q_norm, ()), 92.0, "exact_leaf", True)
  record(ident.module_map.get(q_norm, ()), 75.0, "exact_module", True)

  # Dotted query like `pkg.Class.method`: also check `Class.method` exact match,
  # but NEVER credit a missing leaf just because `Class` exists!
  if "." in q_norm and " " not in q_norm and not verified_match:
    segs = q_norm.split(".")
    if len(segs) >= 3:
      tail2 = f"{segs[-2]}.{segs[-1]}"
      record(
          ident.class_leaf_map.get(tail2, ()), 100.0, "exact_class_leaf", True
      )
    leaf_q = segs[-1]
    if not verified_match and leaf_q and len(leaf_q) >= 3:
      # Check if the exact class + leaf appears verbatim in module + signature.
      leaf_docs = ident.leaf_map.get(leaf_q, ())
      if leaf_docs:
        class_q = segs[-2]
        same_cls = [
            d
            for d in leaf_docs
            if class_q in str(entries[d][1]).lower()
            or class_q in str(entries[d][2]).lower()
        ]
        if same_cls:
          record(same_cls, 96.0, "exact_leaf_in_class", True)
        elif not is_ident:
          record(leaf_docs, 65.0, "exact_leaf", True)

  # Prefix lookup (apply filters BEFORE truncating!).
  if len(q_norm) >= 3 and (is_ident or len(parts) == 1):
    pref_docs = ident.prefix_matches(q_norm, max_keys=600)
    if pref_docs:
      # Avoid rewarding accidental huge prefixes on single common words.
      is_real_prefix = is_ident or len(parts) == 1
      record(pref_docs, 48.0, "prefix_ident", is_real_prefix)

  # Single-char typo check on identifier leaf when nothing matched yet.
  if is_ident and not verified_match and len(q_norm) >= 5:
    if "::" in q_norm and len(parts) == 2:
      leaf_q = parts[1]
    elif "." in q_norm and " " not in q_norm:
      leaf_q = q_norm.rsplit(".", 1)[-1]
    else:
      leaf_q = q_norm
    if len(leaf_q) >= 5:
      for _, cand_key, c_docs in ident.trigram_candidates(leaf_q, top_k=15):
        if _damerau_levenshtein_le1(leaf_q, cand_key):
          record(c_docs, 55.0, "fuzzy_edit1_ident", True)

  return hits, verified_match


# ---------------------------------------------------------------------------
# Stage 2: Top-200 rerank (minimal global weights, rerank-time phrase proximity)
# ---------------------------------------------------------------------------
def _phrase_proximity(
    ordered_q: Sequence[str], text_low: str
) -> tuple[int, int]:
  """Returns `(unordered_close_pairs, ordered_adjacent_pairs)` on top-200."""
  if len(ordered_q) < 2:
    return 0, 0
  q_set = set(ordered_q)
  pos_by_tok: dict[str, list[int]] = {}
  for idx, w in enumerate(_WORD_RE.findall(text_low)):
    if len(w) < 2:
      continue
    s = singularize_token(w)
    if s in q_set:
      lst = pos_by_tok.get(s)
      if lst is None:
        pos_by_tok[s] = [idx]
      elif len(lst) < 6:
        lst.append(idx)
  if len(pos_by_tok) < 2:
    return 0, 0
  unord = 0
  ord_adj = 0
  for i in range(len(ordered_q) - 1):
    pa = pos_by_tok.get(ordered_q[i])
    pb = pos_by_tok.get(ordered_q[i + 1])
    if not pa or not pb:
      continue
    found_u = False
    found_o = False
    for x in pa:
      for y in pb:
        diff = y - x
        if 0 < diff <= 2:
          found_o = True
          found_u = True
          break
        if 0 < abs(diff) <= 3:
          found_u = True
      if found_o:
        break
    if found_u:
      unord += 1
    if found_o:
      ord_adj += 1
  return unord, ord_adj


def _rerank_candidates(
    cand_ids: Sequence[int],
    entries: Sequence[Sequence[str]],
    rt: _RuntimeIndex,
    concepts: Sequence[_QueryConcept],
    ordered_q: Sequence[str],
    adj_joins: Sequence[str],
    doc_bm25: Mapping[int, float],
    doc_cov: Mapping[int, float],
    doc_exact_f: Mapping[int, bool],
    ident_hits: Mapping[int, tuple[float, str]],
    priors: _IntentPriors,
    filters: ResolvedFilters,
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
) -> list[tuple[float, str, int, tuple[str, ...]]]:
  """Reranks top candidates and returns `[(score, kind, doc_id, why)]`."""
  core_concepts = [
      c
      for c in concepts
      if not c.is_redundant_vendor and not c.is_additive_bonus
  ]
  total_q_idf = sum(c.weight * c.idf for c in core_concepts)
  avg_q_idf = (total_q_idf / len(core_concepts)) if core_concepts else 1.0
  if total_q_idf <= 0.0:
    total_q_idf = (
        sum(c.weight * c.idf for c in concepts if not c.is_additive_bonus)
        or 1.0
    )

  q_has_mcp = "mcp" in ordered_q
  q_has_init = "init" in ordered_q
  q_ord_phrase = " ".join(ordered_q)
  hdr_check_terms = tuple({
      t
      for c in concepts
      if not c.is_redundant_vendor
      for t, _, _ in c.variants
      if not t.startswith("__")
  })
  is_api_default = filters.kind_norm == "" and not priors.doc_seeking
  ranked: list[tuple[float, str, int, tuple[str, ...]]] = []

  for d in cand_ids:
    v, mod, sig, purp, lyr, slv, ver = row_fn(entries[d])
    rk = rt.row_kind(d, v, mod, sig)
    bm25 = doc_bm25.get(d, 0.0)
    cov_ratio = min(1.0, doc_cov.get(d, 0.0) / total_q_idf)
    why: list[str] = []

    score = bm25
    if cov_ratio > 0.0:
      score += _W_COV * cov_ratio * avg_q_idf
      if cov_ratio >= 0.7:
        why.append("high_cov")

    id_hit = ident_hits.get(d)
    if id_hit is not None:
      score += id_hit[0]
      why.append(id_hit[1])

    name_txt, _ = split_name_and_sig(v, mod, sig)
    name_low = name_txt.lower()

    # Schema 1.3 indexes 3 fields (`sig, mod, purp`) with no separate `name`
    # field; give a small callable-name token compensation when `not rt.is_v2`.
    if not rt.is_v2 and id_hit is None and ordered_q:
      short_name = (
          ".".join(name_txt.split(".")[-2:]) if "." in name_txt else name_txt
      )
      ntoks: set[str] = set()
      for nw in _WORD_RE.findall(short_name):
        nwl = nw.lower()
        if len(nwl) >= 2:
          ntoks.add(singularize_token(nwl))
          for ns in split_camel_token(nw):
            ntoks.add(singularize_token(ns))
      nhits = sum(1 for qw in dict.fromkeys(ordered_q) if qw in ntoks)
      if nhits:
        score += 1.5 * min(3, nhits)

    # Adjacent-word concatenation / snake_case join in callable name, scaled by
    # overall coverage so a 2-word join cannot override missing rare terms.
    has_name_join = False
    if _W_JOIN > 0.0 and adj_joins and cov_ratio >= 0.35:
      name_alnum = re.sub(r"[^a-z0-9]+", "", name_low)
      if name_alnum:
        j_hits = sum(1 for jw in adj_joins if len(jw) >= 5 and jw in name_alnum)
        if j_hits:
          has_name_join = True
          score += _W_JOIN * cov_ratio * min(2, j_hits)
          why.append("name_join")

    # Rerank-time phrase proximity on stopword-stripped tokens over
    # `name + purpose` (no positional index).
    if len(ordered_q) >= 2 and (_W_PROX_UNORD > 0.0 or _W_PROX_ORD > 0.0):
      unord_p, ord_p = _phrase_proximity(
          ordered_q, f"{name_low} {purp.lower()}"
      )
      if unord_p or ord_p:
        score += _W_PROX_UNORD * min(4, unord_p) + _W_PROX_ORD * min(3, ord_p)
        if unord_p >= 2:
          why.append("phrase_prox")

    # Soft lexicon-driven intent priors (priors only, never hard filters).
    if priors.vendors and v in priors.vendors:
      score += _W_INTENT_VENDOR
      why.append("vendor_prior")
    if priors.solvers and slv in priors.solvers:
      score += _W_INTENT_SOLVER
      why.append("solver_prior")
    if priors.layers and lyr in priors.layers:
      score += _W_INTENT_LAYER
      why.append("layer_prior")
    if q_has_mcp and (lyr in ("mcp", "vendor_mcp") or mod.startswith("MCP (")):
      score += 5.0
    if doc_exact_f.get(d, False) and (filters.solver_norm or filters.layer_set):
      score += _W_EXACT_FILTER

    # Canonical-surface tie-break: gently prefer primary Python surfaces in
    # Ansys and core surfaces in CST/ADS when no layer filter or cue specifies
    # a secondary/add-on surface (penalizing secondary surfaces keeps Ansys
    # neutral against other vendors on cross-vendor queries).
    if id_hit is None and not filters.layer_norm:
      if (
          _W_CANONICAL_SURFACE > 0.0
          and v in ANSYS_VENDORS
          and not priors.layers
          and lyr in _SECONDARY_ANSYS_LAYERS
      ):
        score -= _W_CANONICAL_SURFACE
      niche_layers = _NICHE_ADDON_LAYERS.get(v)
      if (
          _W_NON_CORE > 0.0
          and not has_name_join
          and niche_layers
          and lyr in niche_layers
          and lyr not in priors.layers
      ):
        score -= _W_NON_CORE

    # Callable shape, concrete solver & verified tiebreaks.
    sig_s = sig.strip()
    sig_l = sig_s.lower()
    if priors.has_action_verb and id_hit is None:
      if (
          sig_s.startswith("class ")
          or (".__init__(" in sig_l and not q_has_init)
          or purp.startswith("Constructor for ")
      ):
        score -= _W_CLASS_CTOR_PENALTY
    elif ".__init__(" in sig_l and not q_has_init and id_hit is None:
      score -= 0.8

    if slv and slv != "common":
      score += _W_CONCRETE_SOLVER
    if ver == "live-verified":
      score += _W_VERIFIED_LIVE
    elif ver == "NOT verified":
      score += _W_VERIFIED_NOT

    if (
        v in ANSYS_VENDORS
        and slv
        and slv not in CORE_EM_SOLVERS
        and not filters.solver_norm
        and not priors.mentions_non_core_ansys
        and (id_hit is None or id_hit[1] != "exact_full")
    ):
      score -= _W_NON_CORE

    if is_api_default and rk == "doc" and id_hit is None:
      score *= 0.25

    if id_hit is None and hdr_check_terms and rt.is_v2:
      hdr_low = f"{sig_l} {mod.lower()}"
      if not any(term in hdr_low for term in hdr_check_terms):
        score -= _W_PURPOSE_ONLY_PENALTY

    if not why:
      why.append("bm25f")
    # Small exact-phrase tie-break on stopword-stripped tokens.
    if len(q_ord_phrase) >= 3 and q_ord_phrase in sig_l and id_hit is None:
      score += 0.35

    ranked.append((score, rk, d, tuple(why[:3])))

  # Deterministic tie-break independent of unified-vs-slice doc_id offset.
  ranked.sort(
      key=lambda item: (
          -round(item[0], 6),
          str(entries[item[2]][0]),
          str(entries[item[2]][1]),
          str(entries[item[2]][2]),
          str(entries[item[2]][3]),
      )
  )
  return ranked


# ---------------------------------------------------------------------------
# Stage 3: Field collapse (`card_id`) + family diversity cap (`<= 2` in top-5)
# ---------------------------------------------------------------------------
def _is_deferred_prose(vendor: str, mod: str, sig: str, rk: str) -> bool:
  """Returns True for `kind=doc` rows and non-namespaced user-guide stubs."""
  if rk == "doc":
    return True
  sig_s = sig.strip()
  if (
      vendor == "sigrity"
      and mod.startswith(("Cadence Sigrity (", ".spd Format"))
      and " " in sig_s
      and "::" not in sig_s
      and not sig_s.startswith(("-", "."))
  ):
    return True
  if vendor == "cst":
    if sig_s.endswith(" Object") and len(sig_s.split()) <= 4:
      return False
    if sig_s.startswith("With ") and sig_s.endswith("End With"):
      return False
    if (
        mod.startswith("CST PCB Studio")
        and not sig_s.startswith(("-", "."))
        and "::" not in sig_s
        and not re.match(r"^[A-Za-z_]\w*\.[A-Za-z_]\w*", sig_s)
    ):
      return True
    if (
        not mod.startswith((
            "Python (",
            "VBA (",
            "Sax Basic",
            "IdEM CLI",
            "Batch CLI",
            "Opera (",
            "Antenna Magus",
        ))
        and "(" not in sig_s
        and not sig_s.startswith(("-", "."))
        and "." not in sig_s
    ):
      return True
  return False


def _overload_key(vendor: str, sig: str) -> str:
  """Normalizes `(vendor_group, class, singular_leaf)` to prevent stub floods."""
  _, full_c, _ = extract_callable_names(sig)
  if "." not in full_c:
    return ""
  cls_p, leaf_p = full_c.rsplit(".", 1)
  cls_tail = cls_p.rsplit(".", 1)[-1]
  norm_leaf = "".join(
      singularize_token(t) for t in re.split(r"_+", leaf_p) if t
  )
  if not cls_tail or not norm_leaf:
    return ""
  v_grp = "ansys" if vendor in ANSYS_VENDORS else vendor
  return f"{v_grp}|{cls_tail}|{norm_leaf}"


def _collapse_and_diversify(
    ranked: Sequence[tuple[float, str, int, tuple[str, ...]]],
    entries: Sequence[Sequence[str]],
    rt: _RuntimeIndex,
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
    *,
    limit: int,
    defer_docs: bool,
    dedup_overloads: bool = False,
) -> list[tuple[float, str, int, tuple[str, ...], str, str, int]]:
  """Returns deduped, family-capped tuples `(score, kind, doc_id, why, cid, fid, mem_cnt)`."""
  seen_cards: dict[
      str,
      tuple[list[tuple[float, str, int, tuple[str, ...], str, str, int]], int],
  ] = {}
  api_cards: list[tuple[float, str, int, tuple[str, ...], str, str, int]] = []
  doc_cards: list[tuple[float, str, int, tuple[str, ...], str, str, int]] = []

  for sc, rk, d, why in ranked:
    v, mod, sig, purp, lyr, _, _ = row_fn(entries[d])
    cid, mem_cnt = rt.row_card_id(d, v, mod, sig, purp)
    prev_slot = seen_cards.get(cid)
    if prev_slot is not None:
      # On exact score tie within one collapsed card, prefer a concrete subclass
      # over an abstract base prefix (e.g. `Maxwell3d.foo` over `Maxwell.foo`).
      target_list, pos = prev_slot
      prev_item = target_list[pos]
      if abs(sc - prev_item[0]) <= 1e-6:
        old_sig = str(entries[prev_item[2]][2]).strip()
        new_sig = sig.strip()
        if "." in old_sig and "." in new_sig:
          old_cls, old_rest = old_sig.split(".", 1)
          new_cls, new_rest = new_sig.split(".", 1)
          if (
              old_rest.split("(", 1)[0] == new_rest.split("(", 1)[0]
              and new_cls.startswith(old_cls)
              and len(new_cls) > len(old_cls)
          ):
            fid = rt.row_family_id(d, v, sig, lyr)
            target_list[pos] = (sc, rk, d, why, cid, fid, mem_cnt)
      continue
    fid = rt.row_family_id(d, v, sig, lyr)
    item = (sc, rk, d, why, cid, fid, mem_cnt)
    if defer_docs and _is_deferred_prose(v, mod, sig, rk):
      seen_cards[cid] = (doc_cards, len(doc_cards))
      doc_cards.append(item)
    else:
      seen_cards[cid] = (api_cards, len(api_cards))
      api_cards.append(item)

  # Keep API-intent top-k completely free of prose headings whenever API
  # matches exist; fall back to doc cards only when 0 API matches were found.
  pool = api_cards if (api_cards or not defer_docs) else doc_cards
  if not pool:
    return []

  selected: list[tuple[float, str, int, tuple[str, ...], str, str, int]] = []
  deferred_fam: list[tuple[float, str, int, tuple[str, ...], str, str, int]] = (
      []
  )
  fam_counts_top5: dict[str, int] = {}
  seen_overloads_top5: set[str] = set()

  for item in pool:
    if len(selected) >= limit:
      break
    if len(selected) < 5:
      fid = item[5]
      if fid:
        cap = (
            _CST_CLASS_TOP5_CAP
            if fid.startswith("fam:cst:")
            else _FAMILY_TOP5_CAP
        )
        cnt = fam_counts_top5.get(fid, 0)
        if cnt >= cap:
          deferred_fam.append(item)
          continue
      ov_key = ""
      if dedup_overloads:
        row_d = entries[item[2]]
        ov_key = _overload_key(str(row_d[0]), str(row_d[2]))
        if ov_key and ov_key in seen_overloads_top5:
          deferred_fam.append(item)
          continue
      if fid:
        fam_counts_top5[fid] = fam_counts_top5.get(fid, 0) + 1
      if ov_key:
        seen_overloads_top5.add(ov_key)
    selected.append(item)

  if len(selected) < limit and deferred_fam:
    for item in deferred_fam:
      if len(selected) >= limit:
        break
      selected.append(item)
  return selected


# ---------------------------------------------------------------------------
# Stage 4: Calibrated confidence & flagged abstention (never hide results)
# ---------------------------------------------------------------------------
def _calibrate_confidence(
    *,
    query_mode: str,
    q_clean: str,
    selected: Sequence[tuple[float, str, int, tuple[str, ...], str, str, int]],
    concepts: Sequence[_QueryConcept],
    doc_bm25: Mapping[int, float],
    doc_cov: Mapping[int, float],
    doc_prim: Mapping[int, float],
    has_verified_ident: bool,
    filters: ResolvedFilters,
    entries: Sequence[Sequence[str]],
    ident: _IdentIndex | None,
) -> tuple[str, bool, list[str]]:
  """Returns `(confidence, no_confident_match, suggestions)`."""
  if not selected:
    sugg: list[str] = []
    if (
        filters.layer_norm
        or filters.solver_norm
        or filters.verified_norm
        or filters.mod_norm
    ):
      sugg.append(
          "Drop one or more active filters (layer, solver, verified, module)."
      )
    sr = _suggest_regex(q_clean)
    if sr:
      sugg.append(f"Try a broader regex query: {sr}")
    return "low", True, sugg

  if query_mode in ("empty", "regex", "glob", "literal_bracket"):
    return "high", False, []

  if query_mode == "flag":
    if has_verified_ident:
      return "high", False, []
    return (
        "low",
        True,
        [
            f"Flag query {q_clean!r} was not found verbatim in the catalog.",
            "Try searching with natural-language keywords or dropping filters.",
        ],
    )

  if query_mode == "exact_id":
    if has_verified_ident:
      top_why = selected[0][3]
      conf = "medium" if "fuzzy_edit1_ident" in top_why else "high"
      return conf, False, []
    # Check verbatim appearance in top match signature or module (handles
    # partial dotted symbols and custom identifiers).
    q_low = re.sub(r"\(\s*\)$", "", q_clean).strip().lower()
    top_row = entries[selected[0][2]]
    if q_low in str(top_row[2]).lower() or q_low in str(top_row[1]).lower():
      return "high", False, []
    sugg = [
        f"Identifier {q_clean!r} does not match any exact symbol in this"
        " catalog."
    ]
    if ident is not None:
      prefix_hint = ""
      if "::" in q_low:
        prefix_hint = q_low.split()[0]
      elif "." in q_low:
        prefix_hint = q_low.rsplit(".", 1)[0] + "."
      if prefix_hint:
        sibs = ident.prefix_matches(prefix_hint, max_keys=20)[:3]
        if sibs:
          names = ", ".join(
              extract_callable_names(str(entries[d][2]))[0] for d in sibs
          )
          sugg.append(f"Existing symbols under {prefix_hint!r}: {names}")
    sugg.append(
        "Retry with natural-language task keywords (e.g. verb + physics"
        " object)."
    )
    return "low", True, sugg

  # Natural-language calibration using OOV-penalized IDF coverage.
  substantive = [
      c
      for c in concepts
      if not c.is_redundant_vendor and not c.is_additive_bonus
  ]
  if not substantive:
    return "medium", False, []
  total_idf = sum(c.weight * c.idf for c in substantive)
  if total_idf <= 0.0:
    return "medium", False, []

  top_d = selected[0][2]
  cov_ratio = doc_cov.get(top_d, 0.0) / total_idf
  prim_ratio = doc_prim.get(top_d, 0.0) / total_idf
  oov_count = sum(1 for c in substantive if c.is_oov)
  oov_idf = sum(c.weight * c.idf for c in substantive if c.is_oov)
  oov_idf_frac = oov_idf / total_idf
  oov_frac = oov_count / len(substantive)
  top_bm25 = doc_bm25.get(top_d, 0.0)

  # Strong lexical evidence on single-word/short queries.
  if len(substantive) == 1:
    if substantive[0].is_oov and cov_ratio < 0.35:
      return (
          "low",
          True,
          [
              f"Term {q_clean!r} is absent from this catalog; try synonyms or a"
              " broader query."
          ],
      )
    return ("high" if prim_ratio >= 0.75 else "medium"), False, []

  is_low = (
      cov_ratio < 0.34
      or (oov_idf_frac >= 0.48 and prim_ratio < 0.42)
      or (oov_frac >= 0.45 and cov_ratio < 0.45)
      or top_bm25 < 2.2
  )
  if is_low:
    sugg = []
    missing = [c.label for c in substantive if c.is_oov][:4]
    if missing:
      sugg.append(f"No catalog entries matched term(s): {', '.join(missing)}.")
    matched_hint = [c.label for c in substantive if not c.is_oov][:4]
    if matched_hint:
      sugg.append(f"Related catalog terms present: {', '.join(matched_hint)}.")
    if filters.vendor_norm or filters.layer_norm or filters.solver_norm:
      sugg.append("Consider relaxing vendor, layer, or solver filters.")
    else:
      sugg.append(
          "Use EDA API or physics terms, or pass a symbol prefix/regex."
      )
    return "low", True, sugg

  margin_ok = (
      len(selected) == 1 or selected[0][0] >= selected[1][0] * _HIGH_CONF_MARGIN
  )
  if cov_ratio >= 0.68 and prim_ratio >= 0.55 and margin_ok:
    return "high", False, []
  return "medium", False, []


# ---------------------------------------------------------------------------
# Regex, glob, literal-bracket, and markdown helpers
# ---------------------------------------------------------------------------
def _scan_pattern(
    entries: Sequence[Sequence[str]],
    spans: Sequence[tuple[int, int]],
    rt: _RuntimeIndex,
    filters: ResolvedFilters,
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
    *,
    rx: re.Pattern[str] | None,
    literal_low: str,
    strict: bool,
) -> list[tuple[float, str, int, tuple[str, ...]]]:
  hits: list[tuple[float, str, int, tuple[str, ...]]] = []
  is_api_default = filters.kind_norm == ""
  for lo, hi in spans:
    for d in range(lo, hi):
      v, mod, sig, purp, lyr, slv, ver = row_fn(entries[d])
      rk = rt.row_kind(d, v, mod, sig)
      ok_f, ex_f = _row_matches_filters(
          v, mod, lyr, slv, ver, rk, filters, strict=strict
      )
      if not ok_f:
        continue
      sig_l = sig.lower()
      mod_l = mod.lower()
      purp_l = purp.lower()
      tier = 0.0
      if rx is not None:
        if rx.search(sig):
          tier = 10.0
        elif rx.search(mod):
          tier = 6.0
        elif rx.search(purp):
          tier = 3.0
      else:
        if sig_l.startswith(literal_low):
          tier = 12.0
        elif literal_low in sig_l:
          tier = 10.0
        elif literal_low in mod_l:
          tier = 6.0
        elif literal_low in purp_l:
          tier = 3.0
      if tier <= 0.0:
        continue
      sc = tier + (_W_EXACT_FILTER if ex_f else 0.0)
      if ver == "live-verified":
        sc += _W_VERIFIED_LIVE
      elif ver == "NOT verified":
        sc += _W_VERIFIED_NOT
      if is_api_default and rk == "doc":
        sc *= 0.25
      hits.append((sc, rk, d, ("regex" if rx is not None else "literal",)))
  hits.sort(
      key=lambda item: (
          -round(item[0], 6),
          str(entries[item[2]][0]),
          str(entries[item[2]][1]),
          str(entries[item[2]][2]),
          str(entries[item[2]][3]),
      )
  )
  return hits


def format_markdown_table(
    result: Mapping[str, Any], *, include_verified: bool = True
) -> str:
  """Renders a search result dictionary as a compact GitHub Markdown table."""
  if not result.get("ok"):
    err = result.get("error", {})
    msg = err.get("message", str(err)) if isinstance(err, Mapping) else str(err)
    return f"Error: {msg}"
  matches = result.get("matches", ())
  if not matches:
    hint = result.get("suggested_regex", "")
    extra = f" Try regex `{hint}`." if hint else ""
    return f"No matching API entries found.{extra}"
  has_ver = include_verified and any("verified" in m for m in matches)
  lines: list[str] = []
  if result.get("no_confident_match"):
    lines.append(
        "> Low confidence (`no_confident_match=true`): showing top flagged"
        " candidate(s)."
    )
    lines.append("")
  if has_ver:
    lines.append(
        "| Vendor | Layer | Solver | Verified | Module | Signature | Purpose |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
  else:
    lines.append("| Vendor | Layer | Solver | Module | Signature | Purpose |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
  for m in matches:

    def esc(val: Any) -> str:
      return str(val or "").replace("|", r"\|").replace("\n", " ")

    cols = [
        esc(m.get("vendor", "")),
        esc(m.get("layer", "")),
        esc(m.get("solver", "")),
    ]
    if has_ver:
      cols.append(esc(m.get("verified", "")))
    cols.extend([
        f"`{esc(m.get('module', ''))}`",
        f"`{esc(m.get('signature', ''))}`",
        esc(m.get("purpose", "")),
    ])
    lines.append("| " + " | ".join(cols) + " |")
  return "\n".join(lines)


def _compute_missing_counts(
    data: Mapping[str, Any],
    entries: Sequence[Sequence[str]],
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
  by_v = dict(data.get("counts_by_vendor") or {})
  by_l = dict(data.get("counts_by_layer") or {})
  by_s = dict(data.get("counts_by_solver") or {})
  by_ver = dict(data.get("counts_by_verified") or {})
  if by_v and (by_l or not entries):
    return by_v, by_l, by_s, by_ver
  need_v, need_l, need_s, need_ver = not by_v, not by_l, not by_s, not by_ver
  for row in entries:
    if len(row) < 4:
      continue
    v, _, _, _, lyr, slv, ver = row_fn(row)
    if need_v and v:
      by_v[v] = by_v.get(v, 0) + 1
    if need_l and lyr:
      by_l[lyr] = by_l.get(lyr, 0) + 1
    if need_s and slv:
      by_s[slv] = by_s.get(slv, 0) + 1
    if need_ver and ver:
      by_ver[ver] = by_ver.get(ver, 0) + 1
  return by_v, by_l, by_s, by_ver


def _format_match_item(
    sc: float,
    rk: str,
    d: int,
    why: Sequence[str],
    cid: str,
    fid: str,
    mem_cnt: int,
    entries: Sequence[Sequence[str]],
    rt: _RuntimeIndex,
    row_fn: Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]],
    *,
    include_verified_field: bool,
    include_members: bool,
) -> dict[str, Any]:
  v, mod, sig, purp, lyr, slv, ver = row_fn(entries[d])
  item: dict[str, Any] = {
      "vendor": v,
      "module": mod,
      "signature": sig,
      "purpose": purp,
      "layer": lyr,
      "solver": slv,
  }
  if include_verified_field:
    item["verified"] = ver
  item["id"] = rt.row_id(d, v, lyr, sig)
  item["card_id"] = cid
  item["family_id"] = fid
  item["kind"] = rk
  item["score"] = round(sc, 2)
  item["why"] = list(why)
  item["member_count"] = mem_cnt
  if include_members and mem_cnt > 1 and cid in rt.cards:
    preview = [
        str(entries[m_idx][2])
        for m_idx in rt.cards[cid][:6]
        if m_idx != d and m_idx < len(entries)
    ][:5]
    if preview:
      item["members_preview"] = preview
  return item


# ---------------------------------------------------------------------------
# Public unified search entrypoint
# ---------------------------------------------------------------------------
def search(
    query: str,
    data: Mapping[str, Any],
    *,
    vendor: str = "",
    scope_vendor: str = "",
    layer: str | None = "",
    solver: str | None = "",
    verified: str | None = "",
    module: str | None = "",
    kind: str | None = "",
    limit: int = 25,
    max_limit: int = 500,
    clamp_limit: bool = False,
    include_members: bool = False,
    include_markdown: bool = False,
    include_verified_field: bool = True,
    flag_prefix: str = "",
    row_normalizer: (
        Callable[[Sequence[str]], tuple[str, str, str, str, str, str, str]]
        | None
    ) = None,
) -> dict[str, Any]:
  """Runs the deterministic 5-stage EDA API search pipeline on Schema 1.3/1.4."""
  if isinstance(limit, bool) or not isinstance(limit, int):
    try:
      limit = int(limit)
    except (TypeError, ValueError):
      return _err_payload(
          "INVALID_ARGUMENT",
          f"{flag_prefix}limit must be a positive integer (got {limit!r}).",
      )
  if limit <= 0 or (not clamp_limit and limit > max_limit):
    return _err_payload(
        "INVALID_ARGUMENT",
        f"{flag_prefix}limit must be between 1 and {max_limit} (got"
        f" {limit!r}).",
    )
  limit = min(limit, max_limit)

  entries: Sequence[Sequence[str]] = data.get("entries", ())
  total_entries = len(entries)
  row_fn = row_normalizer or _default_row_7
  by_v, by_l, by_s, by_ver = _compute_missing_counts(data, entries, row_fn)

  filters = resolve_filters(
      vendor=vendor,
      scope_vendor=scope_vendor,
      layer=layer,
      solver=solver,
      verified=verified,
      module=module,
      kind=kind,
      counts_by_vendor=by_v,
      counts_by_layer=by_l,
      counts_by_solver=by_s,
      flag_prefix=flag_prefix,
  )
  if filters.error is not None:
    return filters.error

  rt = ensure_runtime_index(data, entries)
  eff_vendor = scope_vendor or filters.vendor_norm
  spans = rt.resolve_spans(eff_vendor, total_entries)
  scope_key = eff_vendor or "__all__"
  scope_n, scope_avg_dl = rt.get_scope_stats(scope_key, spans, total_entries)
  q_clean = _clean_query(query)
  q_low = q_clean.lower()

  def finish(
      selected: Sequence[
          tuple[float, str, int, tuple[str, ...], str, str, int]
      ],
      match_count: int,
      confidence: str,
      no_conf: bool,
      suggestions: list[str],
  ) -> dict[str, Any]:
    out_sel = selected[:_LOW_CONF_MAX_RESULTS] if no_conf else selected
    matches = [
        _format_match_item(
            sc,
            rk,
            d,
            why,
            cid,
            fid,
            mem_cnt,
            entries,
            rt,
            row_fn,
            include_verified_field=include_verified_field,
            include_members=include_members,
        )
        for sc, rk, d, why, cid, fid, mem_cnt in out_sel
    ]
    total_cat = int(data.get("total_entries", total_entries))
    res: dict[str, Any] = {
        "ok": True,
        "query": q_clean,
        "vendor": filters.vendor_norm,
        "layer": filters.layer_norm,
        "solver": filters.solver_norm,
        "verified": filters.verified_norm,
        "module": filters.module_raw,
        "kind": filters.kind_norm,
        "total_catalog_entries": total_cat,
        "total_entries": total_cat,
        "match_count": match_count,
        "returned_count": len(matches),
        "confidence": confidence,
        "no_confident_match": no_conf,
        "suggestions": suggestions,
        "warnings": list(filters.warnings),
        "suggested_regex": _suggest_regex(q_clean) if match_count == 0 else "",
        "counts_by_vendor": by_v,
        "counts_by_layer": by_l,
        "counts_by_solver": by_s,
        "counts_by_verified": by_ver,
        "matches": matches,
    }
    if include_markdown:
      res["markdown_table"] = format_markdown_table(
          res, include_verified=include_verified_field
      )
    return res

  # Mode 0: Empty-query deterministic filter browsing (strict filters).
  if not q_clean:
    browsed: list[tuple[float, str, int, tuple[str, ...]]] = []
    for lo, hi in spans:
      for d in range(lo, hi):
        row = entries[d]
        if len(row) < 4:
          continue
        v, mod, sig, _, lyr, slv, ver = row_fn(row)
        rk = rt.row_kind(d, v, mod, sig)
        ok_f, _ = _row_matches_filters(
            v, mod, lyr, slv, ver, rk, filters, strict=True
        )
        if ok_f:
          browsed.append((1.0, rk, d, ("browse",)))
    browsed.sort(
        key=lambda item: (
            str(entries[item[2]][0]),
            str(entries[item[2]][1]),
            str(entries[item[2]][2]),
        )
    )
    sel = _collapse_and_diversify(
        browsed[: max(limit * 4, 200)],
        entries,
        rt,
        row_fn,
        limit=limit,
        defer_docs=(filters.kind_norm == ""),
    )
    return finish(sel, len(browsed), "high" if sel else "low", not sel, [])

  can_relax = filters.layer_fallback_set != filters.layer_set or (
      bool(filters.solver_norm)
      and filters.solver_fallback_set != frozenset({filters.solver_norm})
  )

  # Mode 1: Literal-bracket syntax (`list[str]`, `tuple[float]`, `fn([arg])`).
  if _is_literal_bracket_query(q_clean):
    hits = _scan_pattern(
        entries,
        spans,
        rt,
        filters,
        row_fn,
        rx=None,
        literal_low=q_low,
        strict=True,
    )
    if not hits and can_relax:
      hits = _scan_pattern(
          entries,
          spans,
          rt,
          filters,
          row_fn,
          rx=None,
          literal_low=q_low,
          strict=False,
      )
    # Handle generic typing prefix like `tuple[float]` matching `tuple[float, float]`.
    if not hits and q_low.endswith("]") and "[" in q_low:
      prefix_low = q_low[:-1]
      hits = _scan_pattern(
          entries,
          spans,
          rt,
          filters,
          row_fn,
          rx=None,
          literal_low=prefix_low,
          strict=True,
      )
      if not hits and can_relax:
        hits = _scan_pattern(
            entries,
            spans,
            rt,
            filters,
            row_fn,
            rx=None,
            literal_low=prefix_low,
            strict=False,
        )
    if hits or not _BRACKET_SPAN_RE.sub("", q_clean).strip():
      sel = _collapse_and_diversify(
          hits,
          entries,
          rt,
          row_fn,
          limit=limit,
          defer_docs=(filters.kind_norm == ""),
      )
      conf, no_c, sugg = _calibrate_confidence(
          query_mode="literal_bracket",
          q_clean=q_clean,
          selected=sel,
          concepts=(),
          doc_bm25={},
          doc_cov={},
          doc_prim={},
          has_verified_ident=bool(sel),
          filters=filters,
          entries=entries,
          ident=None,
      )
      return finish(sel, len(hits), conf, no_c, sugg)

  # Mode 2: Shell glob (`idemmp_*.exe`, `de_*`).
  glob_rx = _compile_glob_query(q_clean)
  if glob_rx is not None:
    hits = _scan_pattern(
        entries,
        spans,
        rt,
        filters,
        row_fn,
        rx=glob_rx,
        literal_low="",
        strict=True,
    )
    if not hits and can_relax:
      hits = _scan_pattern(
          entries,
          spans,
          rt,
          filters,
          row_fn,
          rx=glob_rx,
          literal_low="",
          strict=False,
      )
    sel = _collapse_and_diversify(
        hits,
        entries,
        rt,
        row_fn,
        limit=limit,
        defer_docs=(filters.kind_norm == ""),
    )
    conf, no_c, sugg = _calibrate_confidence(
        query_mode="glob",
        q_clean=q_clean,
        selected=sel,
        concepts=(),
        doc_bm25={},
        doc_cov={},
        doc_prim={},
        has_verified_ident=bool(sel),
        filters=filters,
        entries=entries,
        ident=None,
    )
    return finish(sel, len(hits), conf, no_c, sugg)

  # Mode 3: Explicit regex / alternation (with literal fallback on re.error or 0 hits).
  if _is_regex_query(q_clean):
    try:
      compiled_rx: re.Pattern[str] | None = re.compile(q_clean, re.IGNORECASE)
    except re.error:
      compiled_rx = None
    hits = _scan_pattern(
        entries,
        spans,
        rt,
        filters,
        row_fn,
        rx=compiled_rx,
        literal_low=q_low,
        strict=True,
    )
    if not hits and compiled_rx is not None:
      hits = _scan_pattern(
          entries,
          spans,
          rt,
          filters,
          row_fn,
          rx=None,
          literal_low=q_low,
          strict=True,
      )
    if not hits and can_relax:
      hits = _scan_pattern(
          entries,
          spans,
          rt,
          filters,
          row_fn,
          rx=compiled_rx,
          literal_low=q_low,
          strict=False,
      )
      if not hits and compiled_rx is not None:
        hits = _scan_pattern(
            entries,
            spans,
            rt,
            filters,
            row_fn,
            rx=None,
            literal_low=q_low,
            strict=False,
        )
    should_fall_through = not hits and (
        compiled_rx is None
        or (
            " " in q_clean
            and "|" not in q_clean
            and not q_clean.startswith("^")
            and not q_clean.endswith("$")
        )
    )
    if not should_fall_through:
      sel = _collapse_and_diversify(
          hits,
          entries,
          rt,
          row_fn,
          limit=limit,
          defer_docs=(filters.kind_norm == ""),
      )
      conf, no_c, sugg = _calibrate_confidence(
          query_mode="regex",
          q_clean=q_clean,
          selected=sel,
          concepts=(),
          doc_bm25={},
          doc_cov={},
          doc_prim={},
          has_verified_ident=bool(sel),
          filters=filters,
          entries=entries,
          ident=None,
      )
      return finish(sel, len(hits), conf, no_c, sugg)

  # Mode 4: Identifier / Flag / Natural Language deterministic pipeline.
  is_flag = _is_flag_query(q_clean)
  is_ident = (not is_flag) and _is_ident_shaped(q_clean)
  n_words = len(q_clean.split())

  def fast_postings_ident(
      strict_mode: bool,
      *,
      allow_leaf: bool,
  ) -> tuple[dict[int, tuple[float, str]], bool]:
    """O(min_df) exact identifier lookup using inverted postings (no full scan)."""
    q_norm = re.sub(r"\(\s*\)$", "", q_clean).strip().lower()
    if q_norm.startswith('"') and q_norm.endswith('"') and len(q_norm) > 2:
      q_norm = q_norm[1:-1].strip()
    if not q_norm:
      return {}, False
    probe_toks: list[str] = []
    if "." not in q_norm and "::" not in q_norm and " " not in q_norm:
      q_alnum = re.sub(r"[^a-z0-9]", "", q_norm)
      if len(q_alnum) >= 2:
        probe_toks.append(q_alnum)
    for w in _WORD_RE.findall(q_norm):
      if len(w) >= 2:
        probe_toks.append(w)
        sw = singularize_token(w)
        if sw != w:
          probe_toks.append(sw)
    ranked_toks: list[tuple[int, str]] = []
    for tok in dict.fromkeys(probe_toks):
      if not rt.has_term(tok):
        continue
      df = rt.term_df_in_spans(tok, spans, total_entries)
      if 0 < df <= 4000:
        ranked_toks.append((df, tok))
    if not ranked_toks:
      return {}, False
    ranked_toks.sort()

    def _span_docs(term_s: str) -> list[int]:
      out_d: list[int] = []
      if rt.is_v2:
        pair = rt.get_postings_v2(term_s)
        if pair is None:
          return out_d
        doc_ids = pair[0]
        for lo, hi in spans:
          i0 = bisect.bisect_left(doc_ids, lo)
          i1 = bisect.bisect_left(doc_ids, hi)
          out_d.extend(doc_ids[i0:i1])
      else:
        arr = rt.get_postings_v1(term_s)
        if arr is None:
          return out_d
        for lo, hi in spans:
          i0 = bisect.bisect_left(arr, lo << 9)
          i1 = bisect.bisect_left(arr, hi << 9)
          out_d.extend(p >> 9 for p in arr[i0:i1])
      return out_d

    if ranked_toks[0][0] <= 600:
      cand_docs = _span_docs(ranked_toks[0][1])
    elif len(ranked_toks) >= 2:
      s0 = set(_span_docs(ranked_toks[0][1]))
      cand_docs = [d for d in _span_docs(ranked_toks[1][1]) if d in s0]
      if len(cand_docs) > 600:
        return {}, False
    else:
      return {}, False
    parsed_cf = _parse_ns_cmd_flag(q_norm)
    cmd_head = parsed_cf[0] if parsed_cf is not None else ""
    cmd_flags = parsed_cf[1] if parsed_cf is not None else ()
    tail2 = ""
    if "." in q_norm and " " not in q_norm:
      segs = q_norm.split(".")
      if len(segs) >= 3:
        tail2 = f"{segs[-2]}.{segs[-1]}"
    hits_f: dict[int, tuple[float, str]] = {}
    ver_f = False
    for d in cand_docs:
      if d < 0 or d >= total_entries:
        continue
      v, mod, sig, _, lyr, slv, verf = row_fn(entries[d])
      rk = (
          rt.row_kind(d, v, mod, sig)
          if filters.kind_norm in ("api", "doc")
          else ""
      )
      ok_f, ex_f = _row_matches_filters(
          v, mod, lyr, slv, verf, rk, filters, strict=strict_mode
      )
      if not ok_f:
        continue
      _, full_c, leaf_c = extract_callable_names(sig)
      sig_l = sig.strip().lower()
      sig_head = sig_l.split("(", 1)[0].strip()
      bonus = 0.0
      tag = ""
      if parsed_cf is not None:
        bonus, tag = _match_cmd_flag_bonus(q_norm, cmd_head, cmd_flags, sig_l)
      elif full_c == q_norm or (
          full_c.endswith(".exe") and full_c[:-4] == q_norm
      ):
        bonus, tag = 120.0, "exact_full"
      elif sig_head == q_norm or (
          sig_head.endswith(".exe") and sig_head[:-4] == q_norm
      ):
        bonus, tag = 108.0, "exact_sig_head"
      elif (
          "." in full_c
          and full_c.rsplit(".", 2)[-2:] == q_norm.split(".")[-2:]
          and "." in q_norm
      ):
        if ".".join(full_c.split(".")[-2:]) == (tail2 or q_norm):
          bonus, tag = 102.0, "exact_class_leaf"
      elif (
          "." in q_norm
          and " " not in q_norm
          and len(segs := q_norm.split(".")) >= 2
          and len(segs[-1]) >= 3
          and leaf_c == segs[-1]
          and (segs[-2] in mod.lower() or segs[-2] in sig.lower())
      ):
        bonus, tag = 96.0, "exact_leaf_in_class"
      elif allow_leaf and (
          leaf_c == q_norm
          or (leaf_c.endswith(".exe") and leaf_c[:-4] == q_norm)
      ):
        bonus, tag = 92.0, "exact_leaf"
      if bonus > 0.0:
        adj = bonus + (_W_EXACT_FILTER if ex_f else 0.0)
        prev = hits_f.get(d)
        if prev is None or adj > prev[0]:
          hits_f[d] = (adj, tag)
        ver_f = True
    return hits_f, ver_f

  ident_idx: _IdentIndex | None = None
  fast_single_hits: dict[int, tuple[float, str]] = {}
  fast_single_ver = False
  if not is_flag and not is_ident and n_words == 1:
    # Promote rare standalone single-word commands/binaries via inverted index
    # without scanning the whole catalog or hijacking broad nouns (e.g. `port`).
    fast_single_hits, fast_single_ver = fast_postings_ident(
        True, allow_leaf=False
    )
    if fast_single_ver and len(fast_single_hits) <= 25:
      is_ident = True

  query_mode = "flag" if is_flag else ("exact_id" if is_ident else "nl")
  priors = _extract_intent_priors(
      q_clean, rt, filters, eff_vendor=(filters.vendor_norm or scope_vendor)
  )
  concepts, ordered_q, adj_joins = _build_query_concepts(
      q_clean,
      rt,
      eff_vendor,
      spans,
      total_entries,
      scope_key,
      scope_n,
      allow_edit1=(query_mode == "nl"),
  )

  def run_stage1(
      strict_mode: bool,
  ) -> tuple[
      dict[int, tuple[float, str]],
      bool,
      dict[int, float],
      dict[int, float],
      dict[int, float],
      dict[int, bool],
  ]:
    nonlocal ident_idx
    id_hits: dict[int, tuple[float, str]] = {}
    ver_id = False
    if is_flag:
      if ident_idx is None:
        ident_idx = rt.get_ident_index(scope_key, entries, spans)
      id_hits, ver_id = _lookup_ident_candidates(
          q_clean,
          ident_idx,
          entries,
          rt,
          filters,
          row_fn,
          is_flag=True,
          is_ident=False,
          strict=strict_mode,
      )
    elif is_ident:
      if strict_mode and fast_single_ver:
        id_hits, ver_id = dict(fast_single_hits), True
      else:
        id_hits, ver_id = fast_postings_ident(strict_mode, allow_leaf=True)
      if not ver_id or (
          _parse_ns_cmd_flag(q_low) is not None
          and not any(t == "exact_cmd_flag" for _, t in id_hits.values())
      ):
        is_snake_concept = (
            "_" in q_low
            and "." not in q_low
            and "::" not in q_low
            and " " not in q_low
            and bool(extract_compound_concepts(q_clean))
        )
        if not is_snake_concept:
          if ident_idx is None:
            ident_idx = rt.get_ident_index(scope_key, entries, spans)
          id_hits, ver_id = _lookup_ident_candidates(
              q_clean,
              ident_idx,
              entries,
              rt,
              filters,
              row_fn,
              is_flag=False,
              is_ident=True,
              strict=strict_mode,
          )
    bm25, cov, prim, ex_map = _score_bm25f(
        concepts,
        rt,
        entries,
        spans,
        total_entries,
        scope_n,
        scope_avg_dl,
        filters,
        row_fn,
        strict=strict_mode,
    )
    return id_hits, ver_id, bm25, cov, prim, ex_map

  def _has_live_api(
      id_map: Mapping[int, Any], bm_map: Mapping[int, Any]
  ) -> bool:
    for d in (*id_map.keys(), *bm_map.keys()):
      v, mod, sig, _, _, _, _ = row_fn(entries[d])
      rk = rt.row_kind(d, v, mod, sig)
      if not _is_deferred_prose(v, mod, sig, rk):
        return True
    return False

  ident_hits, has_ver_id, doc_bm25, doc_cov, doc_prim, doc_exact_f = run_stage1(
      True
  )
  # Relax umbrella/common solver when strict search yields 0 hits, 0 API hits
  # under default API mode, or an unverified exact_id/flag match.
  strict_has_api = filters.kind_norm in ("doc", "all") or _has_live_api(
      ident_hits, doc_bm25
  )
  if can_relax and (
      (not ident_hits and not doc_bm25)
      or (not strict_has_api)
      or (query_mode in ("exact_id", "flag") and not has_ver_id)
  ):
    r_id, r_ver, r_bm, r_cov, r_prim, r_ex = run_stage1(False)
    if (
        r_ver
        or (not strict_has_api and _has_live_api(r_id, r_bm))
        or (not ident_hits and not doc_bm25 and (r_id or r_bm))
    ):
      ident_hits, has_ver_id, doc_bm25, doc_cov, doc_prim, doc_exact_f = (
          r_id,
          r_ver,
          r_bm,
          r_cov,
          r_prim,
          r_ex,
      )

  # Stage 1b.5: For rare single-word prefix queries (e.g. `axldb`), expand via
  # `_IdentIndex` prefix scan so vendor/module filtering never misses prefixed APIs.
  if (
      not is_flag
      and not is_ident
      and n_words == 1
      and len(q_low) >= 4
      and len(doc_bm25) < 25
      and not fast_single_ver
  ):
    if ident_idx is None:
      ident_idx = rt.get_ident_index(scope_key, entries, spans)
    pref_hits, pref_ver = _lookup_ident_candidates(
        q_clean,
        ident_idx,
        entries,
        rt,
        filters,
        row_fn,
        is_flag=False,
        is_ident=False,
        strict=True,
    )
    if pref_hits:
      ident_hits.update(pref_hits)
      has_ver_id = has_ver_id or pref_ver

  # Stage 1c: Lazy char-trigram fallback on `name` when (a)+(b) are weak.
  total_cand_set = set(ident_hits) | set(doc_bm25)
  if len(total_cand_set) < 5:
    if ident_idx is None:
      ident_idx = rt.get_ident_index(scope_key, entries, spans)
    probe_tok = re.sub(r"\(\s*\)$", "", q_low).strip()
    if "." in probe_tok and " " not in probe_tok:
      probe_tok = probe_tok.rsplit(".", 1)[-1]
    elif " " in probe_tok:
      long_toks = sorted(
          (w for w in ordered_q if len(w) >= 4), key=len, reverse=True
      )
      probe_tok = long_toks[0] if long_toks else ""
    if len(probe_tok) >= 4:
      for jacc, _, c_docs in ident_idx.trigram_candidates(probe_tok, top_k=20):
        for d in c_docs:
          if d in total_cand_set:
            continue
          v, mod, sig, _, lyr, slv, ver = row_fn(entries[d])
          rk = (
              rt.row_kind(d, v, mod, sig)
              if filters.kind_norm in ("api", "doc")
              else ""
          )
          ok_f, _ = _row_matches_filters(
              v, mod, lyr, slv, ver, rk, filters, strict=(not can_relax)
          )
          if ok_f:
            doc_bm25[d] = jacc * 1.5
            total_cand_set.add(d)

  # Literal substring safety net for punctuation-heavy queries (e.g. `foo(bar)`).
  if not total_cand_set:
    lit_hits = _scan_pattern(
        entries,
        spans,
        rt,
        filters,
        row_fn,
        rx=None,
        literal_low=q_low,
        strict=(not can_relax),
    )
    if lit_hits:
      sel = _collapse_and_diversify(
          lit_hits,
          entries,
          rt,
          row_fn,
          limit=limit,
          defer_docs=(filters.kind_norm == "" and not priors.doc_seeking),
      )
      return finish(sel, len(lit_hits), "high", False, [])

  # Cap Stage 1 -> Stage 2 cleanly (<= 500 -> top 200).
  total_q_idf = (
      sum(
          c.weight * c.idf
          for c in concepts
          if not c.is_redundant_vendor and not c.is_additive_bonus
      )
      or 1.0
  )
  if len(total_cand_set) > _STAGE2_CAP:
    # Always retain all top ident hits up to _STAGE1_CAP, plus top BM25F+cov.
    prelim: list[tuple[float, int]] = []
    for d in total_cand_set:
      id_b = ident_hits[d][0] if d in ident_hits else 0.0
      p_sc = (
          id_b
          + doc_bm25.get(d, 0.0)
          + 2.0 * (doc_cov.get(d, 0.0) / total_q_idf)
      )
      prelim.append((p_sc, d))
    prelim.sort(key=lambda item: (-item[0], item[1]))
    top_stage1 = [d for _, d in prelim[:_STAGE1_CAP]]
    stage2_ids = top_stage1[: max(_STAGE2_CAP, min(len(top_stage1), limit * 3))]
  else:
    stage2_ids = list(total_cand_set)

  # Stage 2: Top-200 rerank.
  ranked = _rerank_candidates(
      stage2_ids,
      entries,
      rt,
      concepts,
      ordered_q,
      adj_joins,
      doc_bm25,
      doc_cov,
      doc_exact_f,
      ident_hits,
      priors,
      filters,
      row_fn,
  )

  # Stage 3: Card collapse, overload dedup (NL), & family diversity in top-5.
  defer_docs = filters.kind_norm == "" and not priors.doc_seeking
  selected = _collapse_and_diversify(
      ranked,
      entries,
      rt,
      row_fn,
      limit=limit,
      defer_docs=defer_docs,
      dedup_overloads=(query_mode == "nl"),
  )

  # Stage 4: Calibrated confidence & flagged abstention.
  confidence, no_conf, suggestions = _calibrate_confidence(
      query_mode=query_mode,
      q_clean=q_clean,
      selected=selected,
      concepts=concepts,
      doc_bm25=doc_bm25,
      doc_cov=doc_cov,
      doc_prim=doc_prim,
      has_verified_ident=has_ver_id,
      filters=filters,
      entries=entries,
      ident=ident_idx,
  )

  # For exact prefix/flag queries, report filtered exact/prefix match count
  # accurately (matches `test_lowercase_prefix_no_truncation_before_vendor_module_filter`).
  if query_mode in ("exact_id", "flag") and has_ver_id and ident_hits:
    match_count = len(ident_hits)
  else:
    match_count = len(total_cand_set)

  return finish(selected, match_count, confidence, no_conf, suggestions)


# ---------------------------------------------------------------------------
# Two-stage API detail hydration (`get_api_detail`)
# ---------------------------------------------------------------------------
DETAIL_MAX_IDS = 20
DETAIL_DEFAULT_MAX_MEMBERS = 200
DETAIL_MAX_MEMBERS = 500
_DETAIL_MAX_REF_FILES = 5

_DETAIL_CATALOG_CACHE: dict[str, dict[str, Any]] = {}
_DETAIL_ROW_ID_CACHE: dict[
    int, tuple[Mapping[str, Any], int, dict[str, int]]
] = {}
_DETAIL_REFS_CACHE: dict[str, tuple[tuple[str, str], ...]] = {}


def _detail_err_payload(code: str, message: str) -> dict[str, Any]:
  return {
      "ok": False,
      "error": {"code": code, "message": message},
      "items": [],
      "count": 0,
      "not_found_ids": [],
  }


def _coerce_detail_ids(ids: Any) -> tuple[list[str] | None, str]:
  """Validates and coerces a single ID string or sequence of 1..20 IDs."""
  if isinstance(ids, str):
    cleaned = ids.strip()
    if not cleaned:
      return None, (
          f"ids must contain between 1 and {DETAIL_MAX_IDS} non-empty ID"
          " strings."
      )
    return [cleaned], ""
  if not isinstance(ids, Sequence) or isinstance(ids, (bytes, bytearray)):
    return None, (
        "ids must be a non-empty ID string or a list of 1.."
        f"{DETAIL_MAX_IDS} non-empty ID strings."
    )
  if not 1 <= len(ids) <= DETAIL_MAX_IDS:
    return None, (
        f"ids must contain between 1 and {DETAIL_MAX_IDS} entries (got"
        f" {len(ids)})."
    )
  out: list[str] = []
  for idx, raw_id in enumerate(ids):
    if not isinstance(raw_id, str) or not raw_id.strip():
      return None, f"ids[{idx}] must be a non-empty string (got {raw_id!r})."
    out.append(raw_id.strip())
  return list(dict.fromkeys(out)), ""


def _load_detail_catalog(
    catalog: Mapping[str, Any] | None,
    catalog_path: str | os.PathLike[str] | None,
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None]:
  """Resolves the active catalog without re-reading gzipped files when warm."""
  if catalog is not None:
    if not isinstance(catalog, Mapping):
      return None, _detail_err_payload(
          "INVALID_ARGUMENT", "catalog must be a mapping."
      )
    return catalog, None
  if catalog_path is None:
    return None, _detail_err_payload(
        "INVALID_ARGUMENT", "Either catalog or catalog_path must be provided."
    )
  path_str = os.fspath(catalog_path)
  cache_key = os.path.realpath(path_str)
  cached = _DETAIL_CATALOG_CACHE.get(cache_key)
  if cached is not None:
    return cached, None
  try:
    loaded = load_gzip_json(path_str)
  except OSError as exc:
    return None, _detail_err_payload(
        "NOT_FOUND", f"Catalog file was not found or unreadable: {exc}"
    )
  if len(_DETAIL_CATALOG_CACHE) >= 8:
    _DETAIL_CATALOG_CACHE.pop(next(iter(_DETAIL_CATALOG_CACHE)))
  _DETAIL_CATALOG_CACHE[cache_key] = loaded
  return loaded, None


def _get_row_id_map(
    data: Mapping[str, Any], entries: Sequence[Sequence[str]]
) -> dict[str, int]:
  """Returns a cached O(1) `row_id -> entry_index` lookup table."""
  cache_key = id(data)
  n_entries = len(entries)
  cached = _DETAIL_ROW_ID_CACHE.get(cache_key)
  if cached is not None and cached[0] is data and cached[1] == n_entries:
    return cached[2]

  raw_ids = data.get("row_ids")
  if isinstance(raw_ids, list) and len(raw_ids) == n_entries:
    id_map = {str(rid): idx for idx, rid in enumerate(raw_ids)}
  else:
    id_map = {}
    seen: dict[str, int] = {}
    for idx, row in enumerate(entries):
      if len(row) < 4:
        continue
      v, _, sig, _, lyr, _, _ = _default_row_7(row)
      base_id = compute_row_id(v, lyr, sig)
      cnt = seen.get(base_id, 0) + 1
      seen[base_id] = cnt
      rid = base_id if cnt == 1 else f"{base_id}-{cnt}"
      id_map[rid] = idx

  if len(_DETAIL_ROW_ID_CACHE) >= 16:
    _DETAIL_ROW_ID_CACHE.pop(next(iter(_DETAIL_ROW_ID_CACHE)))
  _DETAIL_ROW_ID_CACHE[cache_key] = (data, n_entries, id_map)
  return id_map


def _load_refs_texts(
    refs_dir: str | os.PathLike[str] | None,
) -> tuple[tuple[str, str], ...]:
  """Lazily caches sorted `(basename, lower_text)` for `refs_dir/*.md`."""
  if refs_dir is None:
    return ()
  raw_dir = os.fspath(refs_dir).strip()
  if not raw_dir:
    return ()
  key = os.path.realpath(raw_dir)
  cached = _DETAIL_REFS_CACHE.get(key)
  if cached is not None:
    return cached
  if not os.path.isdir(raw_dir):
    return ()
  docs: list[tuple[str, str]] = []
  try:
    names = sorted(os.listdir(raw_dir))
  except OSError:
    return ()
  for name in names:
    if not name.endswith(".md"):
      continue
    fpath = os.path.join(raw_dir, name)
    if not os.path.isfile(fpath):
      continue
    try:
      with open(fpath, "r", encoding="utf-8", errors="ignore") as fp:
        docs.append((name, fp.read().lower()))
    except OSError:
      continue
  bundle = tuple(docs)
  if len(_DETAIL_REFS_CACHE) >= 16:
    _DETAIL_REFS_CACHE.pop(next(iter(_DETAIL_REFS_CACHE)))
  _DETAIL_REFS_CACHE[key] = bundle
  return bundle


def match_reference_files(
    refs_dir: str | os.PathLike[str] | None,
    signature: str,
) -> list[str]:
  """Returns sorted `references/*.md` basenames mentioning `signature`."""
  docs = _load_refs_texts(refs_dir)
  if not docs:
    return []
  sig_clean = signature.strip()
  if sig_clean.endswith("..."):
    sig_clean = sig_clean[:-3].strip()
  sig_low = sig_clean.lower()
  if not sig_low:
    return []

  tiers: list[tuple[str, ...]] = []
  sig_head = sig_low.split("(", 1)[0].strip()
  parsed_cf = _parse_ns_cmd_flag(sig_low)
  if parsed_cf is not None:
    cmd_head, cmd_flags = parsed_cf
    if cmd_flags:
      tiers.append((f"{cmd_head} {cmd_flags[0]}",))
      tiers.append((cmd_head, cmd_flags[0]))
    if cmd_head:
      tiers.append((cmd_head,))
  else:
    if len(sig_head) >= 3:
      tiers.append((sig_head,))
    _, full_c, leaf_c = extract_callable_names(sig_clean)
    if full_c and len(full_c) >= 3 and full_c != sig_head:
      tiers.append((full_c,))
    if leaf_c and len(leaf_c) >= 6 and leaf_c not in (sig_head, full_c):
      tiers.append((leaf_c,))

  for needles in tiers:
    hits = [
        name for name, text in docs if all(needle in text for needle in needles)
    ]
    if hits:
      non_index = [name for name in hits if name != "index.md"]
      chosen = non_index or hits
      return chosen[:_DETAIL_MAX_REF_FILES]
  return []


def _format_detail_record(
    idx: int,
    entries: Sequence[Sequence[str]],
    raw_ids: Sequence[str],
    raw_meta: Sequence[Any],
) -> tuple[dict[str, Any], str, str]:
  """Formats one full untruncated catalog row plus its `(card_id, family_id)`."""
  v, mod, sig, purp, lyr, slv, ver = _default_row_7(entries[idx])
  rid = str(raw_ids[idx]) if idx < len(raw_ids) else compute_row_id(v, lyr, sig)
  card_id = ""
  family_id = ""
  alt_modules: list[str] = []
  truncated = sig.endswith("...")
  kind = "doc" if is_prose_heading(v, mod, sig) else "api"
  if idx < len(raw_meta):
    meta = raw_meta[idx]
    if isinstance(meta, Sequence) and not isinstance(meta, (str, bytes)):
      if meta:
        kind = str(meta[0])
      if len(meta) > 1 and meta[1]:
        card_id = str(meta[1])
      if len(meta) > 2 and meta[2]:
        family_id = str(meta[2])
      if (
          len(meta) > 3
          and isinstance(meta[3], Sequence)
          and not isinstance(meta[3], (str, bytes))
      ):
        alt_modules = [str(m) for m in meta[3]]
      if len(meta) > 4:
        truncated = bool(meta[4])
  record: dict[str, Any] = {
      "id": rid,
      "vendor": v,
      "module": mod,
      "signature": sig,
      "purpose": purp,
      "layer": lyr,
      "solver": slv,
      "verified": ver,
      "kind": kind,
      "truncated": truncated,
      "alt_modules": alt_modules,
  }
  return record, card_id, family_id


def _extract_family_spec(
    raw_spec: Any, n_entries: int
) -> tuple[str, list[int]]:
  """Normalizes a Schema 1.4 family entry into `(title, valid_member_indices)`."""
  title = ""
  members_raw: Any = ()
  if isinstance(raw_spec, Mapping):
    title = str(raw_spec.get("title") or "")
    members_raw = raw_spec.get("members") or ()
  elif isinstance(raw_spec, Sequence) and not isinstance(
      raw_spec, (str, bytes)
  ):
    members_raw = raw_spec
  idxs = [
      int(m)
      for m in members_raw
      if isinstance(m, int) and not isinstance(m, bool) and 0 <= m < n_entries
  ]
  return title, idxs


def get_api_detail(
    ids: str | Sequence[str],
    *,
    catalog: Mapping[str, Any] | None = None,
    catalog_path: str | os.PathLike[str] | None = None,
    vendor: str = "",
    refs_dir: str | os.PathLike[str] | None = None,
    max_members: int = DETAIL_DEFAULT_MAX_MEMBERS,
) -> dict[str, Any]:
  """Hydrates full untruncated catalog records, card members, and family rows.

  Supports O(1) lookup by `row_id` (e.g. `sigrity:a1b2c3d4e5`), `card_id`, or
  `family_id` across Schema 1.3 and Schema 1.4 catalogs without mutating caller
  dictionaries.

  Args:
    ids: Single ID string or sequence of 1..20 ID strings (`row_id`, `card_id`,
      or `family_id`).
    catalog: Optional in-memory catalog mapping (preferred when already loaded).
    catalog_path: Optional path to a `.json.gz` or `.json` catalog file; used
      when `catalog` is `None`.
    vendor: Optional vendor scope (`ansys`, `aedt`, `pyedb`, `sigrity`, `ads`,
      `cst`, `allegro`, `snps`, or empty/`"all"` for all vendors).
    refs_dir: Optional `references/` directory used to attach matching Markdown
      basenames in `reference_files`.
    max_members: Maximum number of `family_members` returned per item (`1..500`,
      default `200`).

  Returns:
    `{ok: True, items, count, not_found_ids, max_members}` on success, or
    `{ok: False, error: {code, message}, items: [], count: 0, not_found_ids:
    []}` on validation or catalog-loading failure.
  """
  id_list, id_err = _coerce_detail_ids(ids)
  if id_list is None:
    return _detail_err_payload("INVALID_ARGUMENT", id_err)

  if (
      isinstance(max_members, bool)
      or not isinstance(max_members, int)
      or not 1 <= max_members <= DETAIL_MAX_MEMBERS
  ):
    return _detail_err_payload(
        "INVALID_ARGUMENT",
        f"max_members must be an integer between 1 and {DETAIL_MAX_MEMBERS}"
        f" (got {max_members!r}).",
    )

  v_clean = (vendor or "").strip().lower()
  if v_clean == "all":
    v_clean = ""
  allowed_vendors: frozenset[str] | None = None
  if v_clean:
    if v_clean not in VALID_VENDORS:
      return _detail_err_payload(
          "INVALID_ARGUMENT",
          f"Unknown vendor {vendor!r}; choose from:"
          f" {', '.join(VALID_VENDORS)}.",
      )
    allowed_vendors = (
        ANSYS_VENDORS if v_clean == "ansys" else frozenset({v_clean})
    )

  data, load_err = _load_detail_catalog(catalog, catalog_path)
  if load_err is not None or data is None:
    return load_err or _detail_err_payload("NOT_FOUND", "Catalog unavailable.")

  entries: Sequence[Sequence[str]] = data.get("entries") or ()
  n_entries = len(entries)
  raw_ids_val = data.get("row_ids")
  raw_ids: Sequence[str] = (
      raw_ids_val
      if isinstance(raw_ids_val, list) and len(raw_ids_val) == n_entries
      else ()
  )
  raw_meta_val = data.get("row_meta")
  raw_meta: Sequence[Any] = (
      raw_meta_val if isinstance(raw_meta_val, list) else ()
  )
  cards_val = data.get("cards")
  cards: Mapping[str, Any] = cards_val if isinstance(cards_val, Mapping) else {}
  fams_val = data.get("families")
  families: Mapping[str, Any] = (
      fams_val if isinstance(fams_val, Mapping) else {}
  )

  row_id_map = _get_row_id_map(data, entries)
  items: list[dict[str, Any]] = []
  not_found_ids: list[str] = []

  def _in_vendor(doc_idx: int) -> bool:
    if allowed_vendors is None:
      return True
    row = entries[doc_idx]
    return bool(row) and str(row[0]) in allowed_vendors

  for qid in id_list:
    matched_by = ""
    primary_idx = -1
    resolved_card_id = ""
    resolved_family_id = ""

    if qid in row_id_map:
      cand = row_id_map[qid]
      if 0 <= cand < n_entries and _in_vendor(cand):
        matched_by = "row_id"
        primary_idx = cand
    elif qid in cards:
      c_raw = cards[qid]
      c_idxs = [
          int(m)
          for m in (c_raw if isinstance(c_raw, Sequence) else ())
          if isinstance(m, int)
          and not isinstance(m, bool)
          and 0 <= m < n_entries
          and _in_vendor(m)
      ]
      if c_idxs:
        matched_by = "card_id"
        primary_idx = c_idxs[0]
        resolved_card_id = qid
    elif qid in families:
      _, f_idxs_all = _extract_family_spec(families[qid], n_entries)
      f_idxs = [m for m in f_idxs_all if _in_vendor(m)]
      if f_idxs:
        matched_by = "family_id"
        primary_idx = f_idxs[0]
        resolved_family_id = qid

    if primary_idx < 0:
      not_found_ids.append(qid)
      continue

    primary_rec, meta_cid, meta_fid = _format_detail_record(
        primary_idx, entries, raw_ids, raw_meta
    )
    if not raw_ids and matched_by == "row_id":
      primary_rec["id"] = qid
    card_id = resolved_card_id or meta_cid
    family_id = resolved_family_id or meta_fid

    if card_id and card_id in cards:
      c_raw = cards[card_id]
      c_member_idxs = [
          int(m)
          for m in (c_raw if isinstance(c_raw, Sequence) else ())
          if isinstance(m, int)
          and not isinstance(m, bool)
          and 0 <= m < n_entries
          and _in_vendor(m)
      ]
      card_members = [
          _format_detail_record(m_idx, entries, raw_ids, raw_meta)[0]
          for m_idx in c_member_idxs
      ]
    else:
      card_members = [dict(primary_rec)]

    family_title = ""
    family_members: list[dict[str, Any]] = []
    family_total_count = 0
    if family_id and family_id in families:
      family_title, f_all = _extract_family_spec(families[family_id], n_entries)
      f_scoped = [m for m in f_all if _in_vendor(m)]
      family_total_count = len(f_scoped)
      family_members = [
          _format_detail_record(m_idx, entries, raw_ids, raw_meta)[0]
          for m_idx in f_scoped[:max_members]
      ]

    ref_files = match_reference_files(refs_dir, primary_rec["signature"])
    item: dict[str, Any] = {
        "requested_id": qid,
        "matched_by": matched_by,
        **primary_rec,
        "card_id": card_id,
        "family_id": family_id,
        "family_title": family_title,
        "card_members": card_members,
        "family_members": family_members,
        "family_total_count": family_total_count,
        "reference_files": ref_files,
    }
    items.append(item)

  return {
      "ok": True,
      "items": items,
      "count": len(items),
      "not_found_ids": not_found_ids,
      "max_members": max_members,
  }


def clear_runtime_index_cache() -> None:
  """Clears the in-process runtime catalog index cache."""
  _RUNTIME_INDEX_CACHE.clear()


coerce_detail_ids = _coerce_detail_ids
detail_err_payload = _detail_err_payload
suggest_regex = _suggest_regex
default_row_7 = _default_row_7
