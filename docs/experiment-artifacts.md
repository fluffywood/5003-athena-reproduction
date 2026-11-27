# JOB 实验档案与恢复

代码仓库保存报告、代码、最终模型、汇总和逐查询 CSV。完整候选计划与运行原始记录以同一私有仓库的 Release 附件分享，避免在 Git 历史中重复提交上千份大型 JSON。

版本标签：`job256-progress-20261128`。附件清单、字节数及 SHA-256 见 [archives.json](../artifacts/archives.json)。只向具有小组仓库权限的成员分享这些附件。

## 文件用途

| 附件 | 包含什么 |
| --- | --- |
| athena-job256-candidates-20261128.zip | 训练与测试候选、audit 调用记录、运行目录使用的 SQL、训练及采集日志 |
| athena-job256-online-records-20261128.zip | 三轮全量在线记录、限额 5/10/20 与限额 2、六条 smoke 检查、分阶段执行记录 |
| athena-early-routing-records-20261128.zip | 早期全量、固定/学习 Top-2、BCE、路由训练/校准和诊断原始记录 |

## 恢复并复核已有结果

在拥有仓库访问权限的账号下，从该版本 Release 下载三个 ZIP 到一个本地目录。不要把仓库源码 ZIP 当成这些实验附件。打开仓库根目录，用 Python 3.10 或更高版本执行：

```powershell
python scripts/restore_experiment_archives.py --archive-dir C:\path\to\downloaded-assets --check-only
python scripts/restore_experiment_archives.py --archive-dir C:\path\to\downloaded-assets
python Athena-repro-job256/analyze_online.py --compare
python Athena-repro-job256/candidate_budget.py --budget 2 --out Athena-repro-job256/budget-2-online --summarize-only
```

前两条会校验每个附件的 SHA-256、ZIP CRC、文件数量、解压路径及已有文件冲突。已有文件内容相同则保留，内容不同时停止，避免覆盖你的新实验。附件中的目录以仓库根目录为起点；不要解压到 Athena 子目录。

后两条使用已保存的记录重算结果，不重新查询数据库或训练模型。候选限额摘要中的 `summarized_utc` 会更新。它们不能代替新一轮重复测量。

本轮最终模型在 `Athena-repro-job256/run/models/athena/JOB/athena/3407-batch256/models/199.pt`，SHA-256 为 `d1970d881308790f5e2b681c0f4c181e89e483d436dbc0b9bca6f8ff879f5705`。早期模型及加载所需状态分别在 `artifacts/models/early-weighted/` 和 `early-bce/`，使用早期 benchmark 时传入这些路径。

## 运行新实验前的环境区别

仓库根 `setup.cmd` / `setup.sh` 是已有跨平台入口。这里保存的本机在线对照使用另一套隔离配置 `Athena/local-job/compose.yaml`，包含 `baseline` 和 `athena-pg` 两个数据库。不要直接把两套 Compose 配置合并或将一套的容器名当成另一套。

本机环境还需要：

1. Windows + Docker Desktop / WSL 2 与可用 NVIDIA CUDA；或自行适配的 Linux NVIDIA 环境。
2. 复制 `Athena/local-job/.env.example` 为 `.env`，填写你自己的实验数据库密码。真实 `.env` 不提交。
3. 按 `source-versions.json` 与 `Athena-repro-job256/provenance.json` 准备锁定的 Athena_PG、pg_hint_plan 源码压缩包及 IMDb 归档。`Dockerfile.pg` 读取 `local-job/downloads/athena-pg.tar.gz` 和 `pg_hint_plan.tar.gz`。下载归档目录不随 Git 分享。
4. 使用 `Athena/local-job-smoke/Dockerfile` 构建 `athena-job-smoke:torch2.5`，使用 `Athena/local-job/Dockerfile.pg` 构建 `athena-job-pg:16.1`，然后启动本机双库配置并检查 21 张表、21 个索引、title 表行数。
5. 按 [实验记录](../Athena-repro-job256/实验记录.md) 选择训练、在线对照或重算入口。每个 Athena_PG 实例同一时间只运行一个候选导出任务。

本次分享没有重新训练或重新运行数据库查询，也尚未在全新机器上验证上述双库准备过程。原有默认 JOB 训练入口的 batch_size=512 和本机已完成的 batch_size=256 是两份配置，避免将默认入口误认为本轮完整复现命令。

## 数据解释

早期 Top-2 使用旧权重和每查询三次中位数协议；后期三轮全量及限额实验使用新权重和逐轮在线配对。不能跨阶段按绝对秒数给路由算法排名。共享仓库的 9 特征 RidgeRouter 与本地早期 15 特征线性排序也应分别命名。

当前已完成 JOB 主工作流和所列补测。论文的 1.75× 端到端收益未在本机复现，其余工作负载与同一新权重下的三种路由统一对照尚未完成。
