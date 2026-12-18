# CATIA 本地批处理

在 Windows、CATIA V5 和 Python 3.10 或更新版本下，从项目根目录安装可选的批处理依赖。

```powershell
python -m pip install ".[batch]"
python -m catia_mcp --batch
```

`--batch` 只用于本机 stdio。原有 111 个工具中有 3 个可直接提交批处理作业，另有 6 个独立作业工具和 4 个任务管理工具，共 121 个。批处理需要 CATIA 已运行。创建工程图还需要 Drafting。

## 合并后的调用方式

| 工具 | 交互调用，立即返回 | 批处理调用，返回 `job_id` |
| --- | --- | --- |
| `catia_new_drawing` | `{}` 创建空图，后续用 `catia_drawing_add_view` 添加关联视图 | `{"catia_path":"D:/CAD/part.CATPart"}` 自动生成独立四视图 |
| `catia_export` | `{"file_path":"D:/CAD/part.stp"}` 指定当前文档的输出文件 | `{"catia_path":"D:/CAD/part.CATPart","format":"step"}` 指定输入零件，备份并在作业目录导出 STEP |
| `catia_list_documents` | `{}` 列出文档 | `{"running_only":true}` 只检查运行中的 CATIA，返回活动文档、保存和只读状态 |

导出的 `file_path` 和 `catia_path` 不可混用。旧脚本中的 `catia_create_drawing`、`catia_export_step` 和 `catia_get_state` 分别改用表中三行的批处理调用。原任务编号仍可查询，记录中的 `template` 沿用内部作业标识。

## 任务与结果

| 工具 | 用途 |
| --- | --- |
| `catia_inspect_part` | 检查指定路径已打开的 CATPart，读取实体、参数、轴系及材料 |
| `catia_export_tif` | 指定图页导出为单页黑白 Group 4 TIFF |
| `catia_create_plane_mirror` | 在新文档创建矩形反射面并导出 STEP |
| `catia_convert_step_to_stl` | 用 CATIA 将私有 STEP 副本转为 CATPart 和 STL |
| `catia_export_body_stl` | 将已打开的 CATPart 的指定名称实体复制并导出为 STL。会使用剪贴板 |
| `catia_show_all` | 备份后显示隐藏几何，可能保存源文件，默认禁止执行 |

工具返回 `job_id`。调用 `catia_get_job`，等 `status` 为 `succeeded` 时读取 `result` 和 `artifacts`。查询成功只代表读取到了作业记录。批量查看用 `catia_list_jobs`，查看日志用 `catia_read_job_log`，请求取消用 `catia_cancel_job`。取消或超时只停止服务创建的工作进程，复查 CATIA 中可能残留的文档后再决定是否重试。

## 从 CATPart 到 TIF

1. 向 `catia_new_drawing` 传入本机绝对路径。省略 `body_index` 可投影整件。实体编号按 `Part.Bodies.Item(i)` 从 1 开始。横向图幅 A0 至 A4，标题最多 40 字。

   ```json
   {"catia_path":"D:/CAD/part.CATPart","body_index":1,"paper_size":"A3","title":"散热器"}
   ```

2. 向 `catia_get_job` 传入上一步的 `job_id`，读取成功作业的 `result.drawing_file`。
3. 把该路径或其他已保存工程图的路径传给 `catia_export_tif`，再用 `catia_get_job` 获取 `result.tif_file`。图页从 1 开始，分辨率 72 至 600 dpi，默认 400 dpi。

   ```json
   {"catia_path":"D:/CAD/part.CATDrawing","sheet_index":1,"dpi":400}
   ```

自动排版的工程图使用通用图框和第一角法。主视、左视、俯视和轴测图均为解除模型关联的可编辑二维几何，模型更新后要重新生成。制造尺寸、剖面、公差和工艺说明需要另外编制与校核。已有带标注的工程图可以直接导出。

## 运行设置

- `CATIA_MCP_WORK_DIR` 指定独立的绝对工作目录，默认在用户目录下的 `.catia-mcp/work`。每个作业使用独立子目录。单个输入快照上限为 256 MiB。
- `CATIA_MCP_ALLOWED_ROOTS` 可用 JSON 绝对目录列表限制批处理输入，作业工作目录仍允许读取。此设置仅约束批处理工具。
- `--read-only` 仅开放原生只读工具、状态和零件检查及三项任务查询。创建、导出、取消与显示隐藏几何均禁用。
- `CATIA_MCP_ALLOW_SOURCE_WRITES=1` 才允许批处理的 `catia_show_all` 执行。即使 `save_as_source` 为假也可能保存原本干净的源文档。此开关不改变交互式 CATIA 保存工具的行为。
- 使用本地异步作业时，普通交互操作和工作进程会串行访问 CATIA。请避免在生成或导出中途手动切换文档。

