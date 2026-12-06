# COMP5003 Athena 查询优化复现

## 项目进度与交付

[正式英文报告（PDF）](reports/athena-project-report.pdf) · [LaTeX 源文件](reports/athena-project-report.tex) · [演示视频](https://youtu.be/BAeYZOMZlb0)

1. **复现原版 Athena。** 在 Windows 的 WSL 2／Docker 环境采集 JOB 训练标签、训练 Tree-Mamba，并完成三轮 983 条 JOB-sample 在线对照。RTX 3060 Ti 用于模型训练和在线计划打分。选中的计划执行更快，但完整请求仍慢于默认 PostgreSQL，主要开销是反复为候选连接顺序生成完整计划。
2. **探索如何减少在线候选。** 在 Windows 的复现环境测试固定候选数量上限。最多增加两条候选时，端到端总耗时与同轮 PostgreSQL 基本持平。早期学习型 Top-2 路由也做了独立对照，总耗时比固定 Top-2 略低，P95 略高。
3. **评估按模板复用显式 `JOIN`。** 在 Apple Silicon Mac 的 ARM64 Docker 容器中运行 PostgreSQL 16.1，用 CPU 离线选树并验证模板开关。先跑 983 条 JOB-sample 对照，再用 396 条新参数查询验证冻结策略。三组代表性查询的 `EXPLAIN ANALYZE` 执行计划诊断也在这套 Mac 环境完成，见英文报告第 6 节。

## 新增实验：按模板复用显式 JOIN 连接树

我们把 Athena 的候选连接树用于离线选树，再借鉴 BayesQO 的方式把选中的树写成带括号的 `CROSS JOIN`。每个模板从原始 JOB 的 113 条训练查询的归档计划中筛出最多两棵候选树，在 Mac 上实测候选并核对结果。候选耗时比同一训练查询的最快实测方案高出 20% 以上时，差值计入惩罚。根据训练结果为 33 个模板各固定一棵树。JOB-sample 模板 `28` 沿用了先前用 `29a`、`29b` 选出并在 `29c` 验证过的树。[BayesQO 论文 §5.1](https://www.speculative.tech/publications/sigmod25-bayesqo.pdf) · [选树记录](experiments/explicit-join-full-job/training.jsonl) · [冻结策略](experiments/explicit-join-full-job/policy.json)

在线根据模板改写 `FROM`，在显式组设置 `join_collapse_limit=1`，保留树的连接分组。两组都用 `geqo_threshold=12`。PostgreSQL 仍自行选择扫描和物理连接算子。在线每条查询只提交一次 `SELECT`，在 Apple Silicon Mac 上用 CPU 完成，无需加载 Tree-Mamba。

### 用训练集决定哪些模板开启显式 JOIN

第二轮只用原始 JOB 的 113 条查询决定模板开关。每个模板轮流留一条查询做验证，从其余变体的归档计划筛候选，并用其余变体的本机实测选树。所有留出查询均通过结果和连接分组检查、合计耗时至少下降 5%，且没有一条慢超过 20%，该模板才开启显式 `JOIN`。留一验证检验的是选树流程。测试用的固定树再用该模板的全部原始变体选定，随后冻结开关和连接树。33 个模板中开启了 12 个，覆盖 360 条 JOB-sample 查询，其余 623 条走默认 PostgreSQL。[实验代码](experiments/explicit-join-training-gate/training_gate.py) · [训练清单](experiments/explicit-join-training-gate/training_manifest.json) · [留一验证记录](experiments/explicit-join-training-gate/training.jsonl) · [冻结策略](experiments/explicit-join-training-gate/policy.json)

在同一台 Apple Silicon Mac 的 PostgreSQL 16.1 上交错执行三组，每组跑完 983 条。全开和按模板开启使用本轮选出的同一批树。每条 SQL 在每组执行一次，计时包含策略判断、需要时的改写、执行和读取完整结果。三组返回结果逐条一致，均无超时。[测试清单](experiments/explicit-join-training-gate/workload_manifest.json) · [983 条逐查询记录](experiments/explicit-join-training-gate/measurements.jsonl) · [汇总和分模板结果](experiments/explicit-join-training-gate/results.json)

| 本轮方案 | 显式 `JOIN` 条数 | 端到端总耗时 | 查询耗时 P95 | 比默认慢超过 20% | 耗时超过默认两倍 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 默认 PostgreSQL | 0 | 1,029.232 秒 | 2.261 秒 | — | — |
| 全开显式 `JOIN` | 983 | 818.330 秒 | 1.753 秒 | 171 | 64 |
| **只开训练验证通过的模板** | **360** | **765.830 秒** | **1.739 秒** | **57** | **12** |

按模板开启相比本轮默认组，总耗时下降 **25.59%**，P95 下降 **23.09%**。相比本轮全开，总耗时再减少 **52.50 秒**。

- **模板 `22` 未通过训练验证。** 留出的 `23c` 从 0.251 秒升到 10.328 秒。测试时，这个模板的 30 条查询在默认、全开和按模板开启三组分别用时 44.667、170.333 和 44.388 秒。`22_0021` 在全开组耗时 13.900 秒，按模板开启组用默认计划，耗时 0.246 秒。
- **模板 `26` 通过训练验证。** 这 30 条查询在默认、全开和按模板开启三组分别用时 239.212、17.120 和 17.013 秒。它贡献了按模板开启方案约 84% 的节省时间。去掉模板 `26` 后，其余 953 条的总耗时仍比本轮默认组低 5.22%。

本轮使用同一批此前已评估的 983 条 JOB-sample 查询。测试集中两条 SQL 与训练 SQL 的词法内容一致。排除 `01_0012` 和 `31_0003` 后，剩余 981 条的总耗时和 P95 分别比默认组下降 25.60% 和 23.84%，比默认慢超过 20% 的查询数仍从全开的 171 条降至 57 条。

<details>
<summary>在 Mac 上重跑三组对照</summary>

按下文的 Mac CPU 配置启动 IMDb 数据库并构建 `replay` 镜像。使用位于 Docker Desktop 可共享路径下的仓库，从根目录执行。新目录保存本次训练、策略和基准结果。中断后用原运行目录重新执行 `docker compose` 命令可以续跑。

```bash
repo_root="$PWD"
run_dir="$(mktemp -d "$repo_root/experiments/explicit-join-gated-rerun.XXXXXX")"
cd "$repo_root/Athena"
docker compose -f docker-compose.yml -f compose.mac.yml run -T --rm --no-deps --pull never \
  -v "$repo_root/experiments/par2qo-template28:/prior:ro" \
  -v "$repo_root/experiments/explicit-join-full-job:/full:ro" \
  -v "$repo_root/experiments/explicit-join-training-gate:/gate:ro" \
  -v "$run_dir:/experiment" replay \
  sh -c 'python -u /gate/training_gate.py train && exec python -u /gate/training_gate.py benchmark'
```

</details>

### 用 396 条新查询验证冻结策略

第三轮沿用上一轮的模板开关、连接树和 5%／20% 的验证门槛。先冻结策略，再为同样的 33 个模板各生成 12 条查询。生成脚本保留原 SQL 的投影和连接关系，从 IMDb 实际能匹配的记录取新参数，并与 113 条原始 JOB、983 条 JOB-sample 和此前自建的 56 条查询去重。计时开始前保存 396 条 SQL 及其来源、参数和取样记录。[冻结策略](experiments/explicit-join-training-gate/policy.json) · [396 条 SQL 和取样记录](experiments/explicit-join-fresh-imdb/workload.json) · [运行清单与哈希](experiments/explicit-join-fresh-imdb/workload_manifest.json) · [生成脚本](experiments/explicit-join-fresh-imdb/scripts/generate_fresh.py)

在同一台 Apple Silicon Mac 的 PostgreSQL 16.1 上，每条查询在默认组和冻结策略组各执行一次，每个模板的 12 条查询各有一半先跑默认组、一半先跑策略组。策略组改写 12 个模板的 144 条查询，其余 252 条执行默认 SQL。全部 396 条均返回至少一个非空值，两组逐条一致，均无超时。[计时代码](experiments/explicit-join-fresh-imdb/scripts/measure_fresh.py) · [逐条计时](experiments/explicit-join-fresh-imdb/measurements.jsonl) · [汇总和分模板结果](experiments/explicit-join-fresh-imdb/results.json)

| 指标 | 默认 PostgreSQL | 冻结策略 |
| --- | ---: | ---: |
| 端到端总耗时 | 598.117 秒 | 564.243 秒（**下降 5.66%**） |
| 单条查询耗时 P95 | 3.484 秒 | 2.089 秒（**下降 40.04%**） |
| 比默认慢超过 20% | — | 27 条 |
| 耗时超过默认两倍 | — | 1 条 |

- **实际改写的 144 条**合计从 136.036 秒降到 92.488 秒。其中 12 条慢超过 20%。另外 15 条明显变慢的查询在两组执行相同的默认 SQL，反映单次计时的波动。
- **模板 `26` 的 12 条全部变快。** 合计从 35.908 秒降到 5.695 秒，贡献整轮约 89% 的净节省。去掉它，其余 384 条的总耗时下降 0.65%。
- **模板 `22` 的 12 条均走默认计划。** 仍开启的模板 `16` 合计耗时从 7.941 秒升到 10.409 秒，12 条中有 7 条慢超过 20%。其中 `16_fresh_11` 从 0.425 秒升到 0.888 秒，是本轮相对退化最大的一条。

本轮测的是同一份 IMDb 数据上，已知模板换用新参数时的表现。样本来自能命中数据的条件组合，每条 SQL 每组只有一次计时。

<details>
<summary>在 Mac 上复测已发布的 396 条 SQL</summary>

按下文的 Mac CPU 配置启动 IMDb 数据库并构建 `replay` 镜像。使用位于 Docker Desktop 可共享路径下的完整仓库，从根目录执行。新运行目录保存本轮计时。若中断，用同一个 `run_dir` 再执行 `docker compose` 命令即可续跑。

```bash
repo_root="$PWD"
fresh="$repo_root/experiments/explicit-join-fresh-imdb"
run_dir="$(mktemp -d "$repo_root/experiments/explicit-join-fresh-rerun.XXXXXX")"
cp "$fresh/workload.json" "$run_dir/workload.json"
cd "$repo_root/Athena"
docker compose -f docker-compose.yml -f compose.mac.yml run -T --rm --no-deps --pull never \
  -v "$fresh/scripts:/scripts:ro" \
  -v "$repo_root/experiments/explicit-join-training-gate:/frozen:ro" \
  -v "$repo_root/experiments/explicit-join-full-job:/full:ro" \
  -v "$repo_root/experiments/par2qo-template28:/prior:ro" \
  -v "$repo_root/experiments/explicit-join-holdout:/old_holdout:ro" \
  -v "$run_dir:/experiment" replay \
  sh -c 'python -u /scripts/measure_fresh.py --check && exec python -u /scripts/measure_fresh.py'
```

</details>

### 完整 JOB-sample 结果

第一轮全开实验在同一个 PostgreSQL 16.1 实例上，对 983 条查询做了两组配对实测。每条在两组各执行一次，并在每个模板内平衡先后顺序。计时包含策略侧 SQL 改写、执行和读取完整结果。983 条均应用了改写，返回结果逐条一致，两组均无超时。[逐查询记录](experiments/explicit-join-full-job/measurements.jsonl) · [汇总和分模板结果](experiments/explicit-join-full-job/results.json)

| 指标 | 默认 PostgreSQL | 显式 `JOIN` | 变化 |
| --- | ---: | ---: | ---: |
| 端到端总耗时 | 905.325 秒 | 737.467 秒 | **下降 18.54%** |
| 端到端 P95 | 1.950 秒 | 1.580 秒 | **下降 18.99%** |

- **逐查询退化**共有 495 条变快、488 条变慢。276 条变慢超过 10%，178 条超过 20%，73 条耗时超过默认组的两倍。`22_0021` 从 0.273 秒升到 13.355 秒。
- **收益集中在部分模板。** 33 个模板中有 19 个总耗时下降。JOB-sample 模板 `26` 从 214.07 秒降到 15.13 秒，节省约 199 秒。模板 `22` 从 38.97 秒升到 156.76 秒。去掉模板 `26`，其余 953 条的总耗时上升 4.50%。这轮实测支持按模板验证收益。

### 模板 28 的前期对照

用固定 `Leading` 提示时，30 条样本的请求总耗时从 4.892 秒升到 10.998 秒，主要开销来自规划。随后固定同一连接树，在一轮三组对照中用显式 `JOIN` 将总耗时从默认组的 4.766 秒降到 3.160 秒，但 P95 从 246 毫秒升到 414 毫秒。这 30 条的聚合结果均为 `NULL`。[固定提示结果](experiments/par2qo-template28/results.json) · [三组对照](experiments/par2qo-template28/explicit_join.json)

为另测非空数据，按原始 `29b` 的 SQL 结构从 IMDb 取了 56 组匹配参数。它们均未参与选树或校准。交错跑四次取逐查询中位数后，普通 `SELECT` 总耗时从 45.335 秒降到 42.579 秒，P95 从 954 毫秒降到 778 毫秒。45 条更快，11 条更慢，最大退化为 7.2%。这组参数独立于 983 条 JOB-sample 汇总。[冻结的非空参数](experiments/explicit-join-holdout/holdout.json) · [留出集结果](experiments/explicit-join-holdout/results.json)

### 在 Mac 上重跑全量对照

按下文的 Mac CPU 配置启动 IMDb 数据库并构建 `replay` 镜像，再从仓库根目录执行。新建的运行目录会保存本次选树策略、逐查询记录和汇总。中断后使用原运行目录重跑同一命令，可从已保存的记录继续。[全量基准脚本](experiments/explicit-join-full-job/full_job.py) · [本次实验清单](experiments/explicit-join-full-job/workload_manifest.json)

```bash
repo_root="$PWD"
run_dir="$(mktemp -d "$repo_root/experiments/explicit-join-rerun.XXXXXX")"
cd "$repo_root/Athena"
docker compose -f docker-compose.yml -f compose.mac.yml run -T --rm --no-deps \
  -v "$repo_root/experiments/par2qo-template28:/prior:ro" \
  -v "$repo_root/experiments/explicit-join-full-job:/scripts:ro" \
  -v "$run_dir:/experiment" replay \
  sh -c 'python -u /scripts/full_job.py train && python -u /scripts/full_job.py benchmark'
```

## 本地 JOB 复现进展（2026-11-28）

在已有 Mac 环境准备、作者结果回放和 CPU 路由方案的基础上，小组已在 Windows + Docker / WSL 2 + RTX 3060 Ti 上完成以下工作：

1. 根据固定作者提交重新采集 113 条 JOB 训练查询的标签，并用 `batch_size=256`、seed=3407 训练 200 轮 Tree-Mamba，保留最终 `199.pt`。
2. 对 983 条 JOB-sample 查询完成三轮全量在线对照。SQL 执行阶段获得约 1.178–1.193× 加速，但包含候选生成和评分的端到端耗时为 PostgreSQL 的 3.086–3.181 倍。
3. 针对规划开销，测试最多 5、10、20 和 2 个额外候选。最新限额 2 为 906.815 秒，同轮 PostgreSQL 为 908.539 秒；P95 分别为 1.938 和 2.031 秒。端到端基本持平，单轮 0.19% 差值还需重复验证。
4. 已完成受 MoEPlan 思路启发的早期本地 Top-2 实测：学习组 874.719 秒、固定组 884.060 秒，学习组总耗时少约 1.06%，P95 略高。此处每条测三次取中位数，且使用旧权重，不能直接与后期限额 2 的绝对耗时排名。

同学提供 MoEPlan 仓库作为方案参考，小组将“先筛选、后生成计划”落实为本地提示库与路由实验。这套 15 特征线性排序实现位于 `Athena/local-job/routing.py`，与仓库原有 9 特征 RidgeRouter 分别保留。两者不是同一次端到端实验。

- [早期中文实验总结 v3](<reports/Athena 实验复现与优化总结 v3.pdf>)
- [作者流程复现实验记录](Athena-repro-job256/实验记录.md)
- [三轮在线结果](Athena-repro-job256/online/three-round-summary.json)
- [限额 2 结果](Athena-repro-job256/budget-2-online/summary.json)
- [早期路由结果](Athena/local-job/results/extensions.summary.json)
- [环境与固定版本](Athena-repro-job256/provenance.json)

最终权重 SHA-256：`d1970d881308790f5e2b681c0f4c181e89e483d436dbc0b9bca6f8ff879f5705`。论文 JOB 的 1.75× 端到端加速尚未复现，当前完成范围不覆盖论文全部数据集和消融。

原版 Athena 的直接截取、固定路由和学习路由仍待按同一新权重与候选预算做三轮对照。上方的显式 `JOIN` 是在 Mac 上运行的另一组 CPU 实验。

本目录提供报告、代码、权重、摘要和 CSV。完整原始候选与运行记录通过同一私有仓库的版本附件分享；下载精简版本后，请先按 [实验档案恢复说明](docs/experiment-artifacts.md) 恢复原始数据，再运行逐条重算脚本。本机双数据库流程尚未通过全新机器的安装验证。

## 一键配置与训练

项目复现 Athena 在 PostgreSQL 上的 JOB / IMDb 实验，并测试了受 MoEPlan 启发的岭回归路由和按模板复用显式 `JOIN` 的 CPU 方案。复现源码和 Docker 配置在 [Athena/](Athena)，新增显式 `JOIN` 实验保存在 [experiments/](experiments)。安装入口会下载并校验 IMDb 数据、构建镜像、启动 PostgreSQL，再检查数据库和选计划流程。

### 在 Windows 上一键配置

先打开 Docker Desktop，确认它运行的是 Linux 容器。用可以访问这个私有仓库的 GitHub 账号克隆项目。已经克隆过的电脑在仓库根目录运行 `git pull --ff-only` 即可更新。

```powershell
git clone https://github.com/fluffywood/5003-athena-reproduction.git
cd 5003-athena-reproduction
.\setup.cmd
```

克隆后，也可以双击项目根目录的 [setup.cmd](setup.cmd)。默认模式配置 PostgreSQL、IMDb、作者结果回放和岭回归的 CPU 环境。第一次会下载约 1.2 GB 的 IMDb 归档并导入数据库。看到 `Setup complete` 就表示环境检查通过。再次运行会复用已校验的归档和数据库卷。

要在 Windows 上配置 Tree-Mamba 的训练环境，使用带 NVIDIA GPU 的电脑、支持 WSL 2 的 Windows NVIDIA 驱动，以及 Docker Desktop 的 WSL 2 后端。以下命令先验证 CUDA，再用仓库自带的 JOB 数据启动训练。 [Docker Desktop GPU 配置](https://docs.docker.com/desktop/features/gpu/)

```powershell
.\setup.cmd -Gpu
cd Athena
docker compose run --rm athena
```

### 在 Linux 服务器上训练

默认训练镜像适用于 Linux amd64。服务器需提前装好 Docker、Docker Compose v2、NVIDIA 驱动和 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)。用具有该私有仓库访问权限的 GitHub 账号克隆并运行以下命令。

```bash
git clone https://github.com/fluffywood/5003-athena-reproduction.git
cd 5003-athena-reproduction
bash setup.sh --gpu
cd Athena
docker compose run --rm --user "$(id -u):$(id -g)" athena
```

训练检查点写入 `Athena/models/athena/JOB/athena/3407/models/`。如果服务器需要其他 PyTorch CUDA 镜像，可在配置和训练前设置 `ATHENA_PYTORCH_IMAGE`。

### 在 Mac 上配置与回放

```bash
bash setup.sh --cpu
cd Athena
docker compose -f docker-compose.yml -f compose.mac.yml run --rm replay
```

Mac 上已验证数据库初始化、候选计划生成和 983 条作者记录的回放，并完成上方显式 `JOIN` 性能对照及三组代表性查询的执行计划诊断。

### 项目材料和来源

| 内容 | 位置 |
| --- | --- |
| 配置脚本及复现改动 | [Windows](setup.cmd) · [Linux 和 Mac](setup.sh) · [Athena 源码与配置](Athena) |
| 论文解读与实验计划 | [Word 原稿](<essay/Athena 论文解读与复现实验计划.docx>) |
| Athena 上游代码 | [固定提交 d5d52e9](https://github.com/DBGroup-SUSTech/Athena/tree/d5d52e950a5d14c43c65227c82c1778acdb7454e) |
| MoEPlan 源码 | [Jason010122/MoEPlan](https://github.com/Jason010122/MoEPlan) |
| 原始论文和数据 | [Athena DOI](https://doi.org/10.1145/3725395) · [MoEPlan DOI](https://doi.org/10.1145/3800575) · [JOB IMDb 归档](https://event.cwi.nl/da/job/imdb.tgz) |

脚本会把 IMDb 原始归档下载到本地。新训练的模型也保存在本地，论文可通过上面的 DOI 链接访问。

## Athena 论文解读与复现实验计划

[Word 原稿](<essay/Athena 论文解读与复现实验计划.docx>)

Athena 用机器学习帮 PostgreSQL 给同一条 SQL 选更快的执行计划。下文保留项目早期的实验计划与上游默认配置。已完成的原版复现、在线候选探索和显式 `JOIN` 结果见上方项目进度，原版复现的具体流程见 [JOB 复现实验记录](Athena-repro-job256/实验记录.md)。

### 同一条 SQL 为什么有快有慢

假设你想找某位演员参演的法国电影。数据库可以先筛出这位演员的作品，再查这些电影的出品国。它也可以先找出所有法国电影，再查每部电影的演员。两条路返回同样的答案，但中途要读和拼接的数据量可能差很多。数据库把这些操作安排成一棵树，叫作执行计划。PostgreSQL 会在执行前估算每条路要处理多少行，再挑一个它认为最便宜的计划。估算偏差大时，就容易选错。

### Athena 怎样选计划

**先找不同走法**。Athena 重点改变最后一次连接把哪些表分到左右两边。它复用 PostgreSQL 在规划过程中已经算过的子计划，让不同的“最后一步”带出结构不同的完整候选。这样能扩大搜索范围，又省去把所有连接顺序逐个试一遍的成本。

**再给计划打分**。Tree-Mamba 读取计划树上的操作类型、估计行数等信息。它先看相邻节点怎么配合，再从子节点往上汇总两条分支的信息，让上层知道下层做了什么。模型给每个候选一个相对分数，选分数最低的一条。这个分数用来排顺序。

**让模型重视代价大的错误**。训练时，Athena 比较同一条 SQL 的两个计划，用实际耗时的差距给比较加权。把 100 毫秒和 110 毫秒排反，只多花 10 毫秒。把 100 毫秒和 10 秒排反，就会多花近 10 秒。作者用加权 TaiLr，让后面这类错误对训练的影响更大。

论文表 2 报告，JOB 的端到端总耗时从原生 PostgreSQL 的 1666 秒降到 Athena 的 954 秒，耗时约为原来的 57%。STATS-CEB、TPC-DS 和 DSB 也有改善。我们先以 JOB 为主，因为我们已经用 Docker 配好 IMDB，仓库也提供了这组实验的查询和候选计划。[1][2]

### 我们要复现哪些内容

#### 第一步核对本地环境

这一步已完成。我们在 Apple Silicon Mac 上跑通了 Athena_PG 16.1，核对了 IMDB 的 21 张表和 title 表的 2,528,312 行。JOB 的 1a.sql 成功执行，优化器还为它生成了 12 条候选连接顺序。README 第 3.3 步读到了作者的全部 983 条 JOB-sample 执行记录。其总计约 818.366 秒，统计的是作者记录中的执行时间。论文的 954 秒还包括规划和模型打分，两组数字的计时范围不同。

```bash
cd Athena
docker compose -f docker-compose.yml -f compose.mac.yml up -d --wait postgres
docker compose -f docker-compose.yml -f compose.mac.yml run --rm replay
```

#### 第二步准备训练和测试用的查询计划

使用 workloads/JOB 中的 113 条原始查询训练，用 workloads/JOB-sample 中的 983 条扩展查询测试。这两组来自同一批 33 个查询模板，对应论文的 JOB 主实验。先用仓库自带的候选计划和耗时跑训练流程，再按参与连接的表数分组，每组挑几条重新采集，核实我们能生成候选、把提示传回数据库并得到实际耗时。接着为 983 条测试查询生成新的候选，并保留默认计划作为第 0 个候选。 [1 §7.1][2]

```bash
python -u src/Athena/generate_dataset.py --database imdb --workload JOB
python -u src/Athena/generate_dataset.py --database imdb --workload JOB-sample \
  --generate_candidate_plans
```

上面第一条只有在我们要重采全部训练候选时才需要运行。生成脚本会写进 datasets。请在独立实验副本里运行，按查询名和计划指纹保存每个候选的对应关系。重新生成的候选编号可能变化，不能沿用旧的选中编号或耗时。候选生成脚本逐个拼接提示，重采前要确保每次都从原始 SQL 开始拼。仓库的 Docker Compose 配置通过 `ATHENA_PLANS_FILE` 指定候选计划文件 `/var/lib/athena-plans/Athena_join_order_plans.txt`，客户端和数据库通过共享卷访问。未设置该变量时，采集脚本回退到 `/tmp/Athena_join_order_plans.txt`。在自建环境中，请确保客户端能读取数据库写出的那个文件，并连接到对应的数据库实例。

#### 第三步重新训练并让模型选计划

原版训练和推理显式调用 CUDA。把这一步放到有 NVIDIA GPU 的 Linux 主机。若沿用上游 Compose，把训练命令里过时的 ours 改为 athena。上游 JOB 配置使用随机种子 3407、训练 200 轮、批大小 512、学习率 0.00001，加权损失的 α=1、γ=0.9。本仓库另外提供本地复现时用批大小 256 训练出的 [199.pt](Athena-repro-job256/run/models/athena/JOB/athena/3407-batch256/models/199.pt)。下面的命令在配好的 GPU 环境中运行。 [2]

```bash
export CUBLAS_WORKSPACE_CONFIG=:4096:8
python scripts/run_experiments.py --models athena --workloads JOB \
  --methods athena --seeds 3407
python src/Athena/test.py --dataset imdb/JOB-sample/Athena \
  --model models/athena/JOB/athena/3407/models/199.pt
```

### 怎样知道我们复现到了什么

#### 第四步在同一台机器上计时

对同一批 983 条测试 SQL，测原生 PostgreSQL 默认计划和完整 Athena。用相同数据、数据库参数、预热方式、超时限制和并发数。预热后交错运行各组，每条查询重复至少三次，取中位数。分别记录候选规划、模型打分和选中计划的执行时间，同时测从提交到完成的墙钟时间。端到端计时用当次生成的计划和当次打分。逐条记录执行计划、超时状态和每次耗时。

正式计时要走实时执行路径。当前 scripts/test_model.py 优先读缓存，且实时分支只识别 JOP，README 却传 Athena。先修通该分支或写一个独立计时脚本，确认候选 0 不附加提示，其余候选只附加对应的 Leading 提示，并用 EXPLAIN 核对执行树。脚本打印的 GMRL 写死为 1，本次用逐查询实测数据自行计算指标。 [2]

#### 需要交付的结果

| **实验** | **论文的 JOB 对照** | **我们要交付的结果** |
| --- | --- | --- |
| 整体效果 | 表 2<br>PostgreSQL 1666 秒<br>Athena 954 秒 | 两组端到端总时间及加速比 |
| 分项开销 | 表 9 至 11<br>规划、推理、训练 | 各阶段耗时及每条查询的候选数 |
| 单条查询有没有变慢 | 图 8<br>36 条变慢，161 条变快 | 逐查询快慢、超时数及 P95 延迟 |
| 加权损失有没有帮助 | 表 8<br>加权 TaiLr 954 秒<br>普通 BCE 1034 秒 | 用同一批候选和同一模型结构<br>重训对照组并实际计时 |

表中的秒数来自作者的实验机器。图 8 略去差距小于 1 秒的查询。 [1 §7]

P95 是 95% 的查询都能在其内完成的时间。先完成前三项。第四项专门检查训练时按耗时差加权有没有用。固定候选、训练设置和种子，只改训练损失。普通 BCE 对照用等权，仓库代码里可设 α=0、γ=0。最终报告给出环境配置、每次运行的原始记录和汇总表。主要看 Athena 在我们机器上能否复现改善趋势，以及改善来自执行时间还是规划时间。 [2]

当前范围是 JOB 主实验。论文还在另外三个数据集上做了对照，并让训练和测试使用不同模板来检验稳健性。扩展复现需要单独准备这些数据和划分。 [1 §7.1–7.2]

### 先选连接顺序再生成计划

#### 为什么借鉴 MoEPlan

论文表 9 中，JOB 的累计规划时间是 Athena 132 秒、原生 PostgreSQL 11 秒。仓库脚本先搜索连接顺序，再逐个生成计划。我们的目标是省下全量搜索时间，同时保留快计划。 [1][2]

MoEPlan 从默认计划提取特征，学会先挑出值得尝试的优化器，再让胜出的优化器生成计划。我们借用先筛后生成的办法，把筛选对象换成 Athena 找到的连接顺序。生成计划后，仍由 Athena 的 Tree-Mamba 做最后一轮比较。 [3 §3]

#### 怎样建库和挑选

**离线准备**。每个 JOB 模板保存 3–5 条连接顺序，用 Leading 提示表达“先连哪些表”。仓库每个模板只有 2–6 条原始训练查询。先划好训练、校准和测试，再用训练查询建库，补测各候选的耗时。用这些耗时教一个跨模板共享的小模型，根据默认计划的估计行数和提示的结构给候选排序。测试查询留到最后评估。

**在线挑选**。同一个模板换了演员或年份，先筛哪张表可能就要变。模型先看这次查询的默认计划，再挑两条提示。PostgreSQL 只为这两条提示生成新计划，Tree-Mamba 从它们和默认计划中选一条。遇到未见模板时，走完整 Athena。

#### 在 Mac 上跑岭回归小模型

[岭回归实验脚本](Athena/scripts/run_ridge_router.py) 从 JOB 训练查询收集 `Leading` 提示和实测耗时。它读取默认计划里的估计行数，用岭回归预测每条提示相对默认计划的耗时，再为分数最低的两条提示生成候选。先在已经配好 IMDb 的 Mac 上试模板 1。串行运行采集命令，因为数据库把候选顺序写到共享文件里。

```bash
cd Athena
docker compose -f docker-compose.yml -f compose.mac.yml build replay
docker compose -f docker-compose.yml -f compose.mac.yml up -d --wait postgres
ridge_dir=$(mktemp -d /tmp/athena-ridge.XXXXXX)

docker compose -f docker-compose.yml -f compose.mac.yml run -T --rm --no-deps replay \
  python scripts/run_ridge_router.py collect --template 1 > "$ridge_dir/samples.json"

docker compose -f docker-compose.yml -f compose.mac.yml run -T --rm --no-deps \
  -v "$ridge_dir:/ridge:ro" replay \
  python scripts/run_ridge_router.py train --samples /ridge/samples.json > "$ridge_dir/model.json"

docker compose -f docker-compose.yml -f compose.mac.yml run -T --rm --no-deps \
  -v "$ridge_dir:/ridge:ro" replay \
  python scripts/run_ridge_router.py route --model /ridge/model.json --query 00_0000 > "$ridge_dir/route.json"

printf '实验文件保存在 %s\n' "$ridge_dir"
```

`samples.json` 保存提示和实测耗时，`model.json` 保存岭回归权重和候选库，`route.json` 保存默认计划、生成的候选和规划次数。`fallback_required` 表示该查询应交给完整 Athena。这个 CPU 实验在生成候选后结束，完整实验再用 Tree-Mamba 选出要执行的计划。

#### 怎样验证挑得值不值

**Mac 上先做小样本**。先挑几个模板，两组都保留默认计划、额外生成两条候选。一组固定挑训练时平均最快的两条，另一组让模型按当前 SQL 挑。把小候选库里的计划都实测一遍，再记录两组的规划器调用次数、规划耗时，以及各自保留的最快计划离全库最快差多少。

**用 GPU 做完整对照**。锁定候选库和路由，用同一个 Tree-Mamba 检查点比较完整 Athena、固定两条和模型挑两条，另测原生 PostgreSQL。记录端到端总耗时、P95 和明显变慢的查询数，把读取默认计划和路由的耗时也算进去。第一轮结论只覆盖已见模板的新参数。

学习组要比固定组少漏快计划，并且比完整 Athena 的端到端总时间更短、P95 没有恶化，才值得保留。

#### 参考资料

- [1] Li 等，Athena，SIGMOD 2025。 [原文 DOI](https://doi.org/10.1145/3725395)

- [2] Athena 作者仓库，复现代码基于 d5d52e9。 [README 和源码](https://github.com/DBGroup-SUSTech/Athena/tree/d5d52e950a5d14c43c65227c82c1778acdb7454e)

- [3] Liu 等，MoEPlan，ACM TKDD，2026 年 4 月。 [论文 DOI](https://doi.org/10.1145/3800575)
