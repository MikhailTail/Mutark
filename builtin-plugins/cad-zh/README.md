# CAD 与仿真（中文汉化副本）

> 本副本基于 `D:\cad.zip`（v0.6.12）制作，已完成 **3D 视口界面 (`assets/viewer_inline.html`)**、**插件元数据 (`plugin.json`)**、**演示模型标题 (`demo_fixtures.py`)** 及本说明文档的中文汉化。所有底层工具名、API 字段、方法名与安全规则均保持原样英文，确保兼容性与稳定性。

**借助真实工程内核与离线实时 3D 视口，构建参数化 3D CAD 零件与装配体、2D DXF/DWG 图纸、PCB 与原理图、真实 FEA/CFD/SPICE 仿真及照片级渲染。**

* **零商业授权即可起步**：在 Windows / Linux / macOS 上直接体验内置演示，或按需安装本地开源 3D B-Rep CAD、3D 打印 DFM、PCB DRC、SPICE、FEA、接触物理与渲染工具。
* **对话内实时 3D/2D 检查**：内置离线交互式视口支持 `.step`/`.stp`、`.stl`、`.3mf`、`.glb`/`.gltf`、`.obj`、`.dxf`、`.kicad_pcb`、`.s2p`/`.s4p`、`.ifc`、`.3dm` —— 支持实时剖切面、分级爆炸图、运动学拖动与 3 向 B-Rep 差异对比。
* **自带专业软件授权 (BYOL)**：可无损连接本地桌面或云端 CAD/ECAD/CAE/BIM/PLM 套件（SolidWorks、Siemens NX、PTC Creo、Autodesk、CATIA、Allegro、Altium 等）。

---

## 新手可以直接尝试的中文指令

* “打开交互式 3D 机械执行器装配体演示，查看它的爆炸图和剖面图。”
* “打开 L 型支架力学仿真演示，用新手能听懂的中文解释应力云图。”
* “打开冷板散热 CFD 仿真演示。”
* “打开 12V 转 5V 降压电路板与 SPICE 波形演示。”
* “打开 2D DXF 平面图演示。”

---

## 已汉化内容清单

| 文件 | 汉化范围 |
| :--- | :--- |
| `assets/viewer_inline.html` | 顶部工具栏、视图标签页、零件/仿真/图层/爆炸图/剖面/差异对比/快照弹出面板、视角与显示样式下拉框、测量提示条、加载提示与底部状态栏 |
| `plugin.json` | `displayName`、`description`、`suggestedPrompts` |
| `runtime/cad_viewer/demo_fixtures.py` | 5 个内置演示模型的标题及常见物理场/载荷/约束标签 |
| `README.md` | 本中文说明文档 |

> **未改动部分**：所有 JS 核心渲染逻辑（Three.js 及视口通信协议）、MCP 工具名称、参数/字段名、演示 ID（如 `robotic_actuator_assembly`）、以及 `rules/AGENTS.md` 安全规则均保持英文原样，以防兼容性问题。
