# COMP5003 Athena Query Optimization Replication

## Project Progress and Deliverables

[Final report (PDF)](reports/athena-project-report.pdf) · [LaTeX source](reports/athena-project-report.tex) · [Video demonstration](https://youtu.be/BAeYZOMZlb0)

1. **Reproduce the original Athena workflow.** We collected JOB training labels, trained Tree-Mamba, and ran three online comparisons on 983 JOB-sample queries in Docker on Windows via WSL 2. An RTX 3060 Ti handled model training and online plan scoring. The selected plans executed faster, but end-to-end latency exceeded that of default PostgreSQL. The main overhead came from repeatedly building full plans for candidate join orders.
2. **Reduce the number of online candidates.** We tested fixed candidate budgets in the Windows reproduction environment. With at most two additional candidates, total end-to-end time was close to that of PostgreSQL in the same run. A separate, earlier comparison found that learned Top-2 routing had slightly lower total latency and slightly higher P95 latency than fixed Top-2 routing.
3. **Evaluate template-based reuse of explicit joins.** On an Apple Silicon Mac, we ran PostgreSQL 16.1 in an ARM64 Docker container and used the CPU to select join trees offline and validate which templates to enable. We compared strategies on 983 JOB-sample queries, then evaluated the frozen policy on 396 queries with new parameter values. We also ran `EXPLAIN ANALYZE` diagnostics for three representative query pairs in the same Mac environment. See Section 6 of the report.

## Explicit Join-Tree Reuse by Template

We select join trees offline from Athena's candidates, then encode the chosen trees as parenthesized `CROSS JOIN` expressions following BayesQO. For each template, we shortlist up to two trees from the archived plans for the 113 original JOB training queries, measure the candidates on the Mac, and verify their results. If a candidate takes more than 20% longer than the fastest measured alternative for the same training query, the time difference counts toward its penalty. We freeze one tree for each of the 33 templates. JOB-sample template `28` reused a tree previously chosen using `29a` and `29b` and validated on `29c`. [BayesQO paper, §5.1](https://www.speculative.tech/publications/sigmod25-bayesqo.pdf) · [Tree selection records](experiments/explicit-join-full-job/training.jsonl) · [Frozen policy](experiments/explicit-join-full-job/policy.json)

At query time, we rewrite the `FROM` clause according to the template and set `join_collapse_limit=1` in the explicit-join arm to preserve the tree's join grouping. Both arms use `geqo_threshold=12`. PostgreSQL still chooses scan and physical join operators. The Mac submits one `SELECT` per query using the CPU, without loading Tree-Mamba.

### Selecting Templates Using the Training Set

In the second round, we used only the 113 original JOB queries to decide which templates to enable. For each template, we held out one query at a time, shortlisted candidates from the archived plans for the remaining variants, and selected a tree using local measurements on those variants. A template qualified for explicit joins if every held-out query passed both the result and join-grouping checks, the combined latency fell by at least 5%, and no individual query became more than 20% slower. Leave-one-out validation evaluates the tree selection procedure. For testing, we selected the fixed tree using all original variants of that template, then froze both the enablement decision and the tree. We enabled 12 of 33 templates, covering 360 JOB-sample queries. The remaining 623 used default PostgreSQL. [Experiment code](experiments/explicit-join-training-gate/training_gate.py) · [Training manifest](experiments/explicit-join-training-gate/training_manifest.json) · [Leave-one-out records](experiments/explicit-join-training-gate/training.jsonl) · [Frozen policy](experiments/explicit-join-training-gate/policy.json)

We interleaved three benchmark arms on the same Apple Silicon Mac running PostgreSQL 16.1. Each arm ran all 983 queries. The all-explicit and training-gated arms used the same trees selected for this round. We timed each query once per arm, including policy lookup, rewriting when applicable, execution, and fetching the complete result. The three arms returned identical results for every query, with zero timeouts. [Workload manifest](experiments/explicit-join-training-gate/workload_manifest.json) · [Per-query records for 983 queries](experiments/explicit-join-training-gate/measurements.jsonl) · [Summary and per-template results](experiments/explicit-join-training-gate/results.json)

| Strategy | Queries with explicit `JOIN` | Total end-to-end time | P95 query latency | More than 20% slower than default | More than twice the default time |
| --- | ---: | ---: | ---: | ---: | ---: |
| Default PostgreSQL | 0 | 1,029.232 s | 2.261 s | — | — |
| All explicit `JOIN` | 983 | 818.330 s | 1.753 s | 171 | 64 |
| **Training-gated explicit `JOIN`** | **360** | **765.830 s** | **1.739 s** | **57** | **12** |

Compared with default PostgreSQL, enabling only the templates that passed training validation reduced total end-to-end time by **25.59%** and P95 latency by **23.09%**. Compared with applying explicit joins to every template, this policy saved another **52.50 seconds** and reduced the number of queries more than 20% slower than default PostgreSQL **from 171 to 57**.

This round used the same 983 JOB-sample queries evaluated previously. Two test queries had the same SQL tokens as training queries. After excluding `01_0012` and `31_0003`, the remaining 981 queries showed a 25.60% reduction in total time and a 23.84% reduction in P95 latency relative to default. The count of queries more than 20% slower than default still fell from 171 in the all-explicit arm to 57 in the training-gated arm.

<details>
<summary>Rerun the three-arm benchmark on a Mac</summary>

Use the Mac CPU setup below to start the IMDb database and build the `replay` image. Run these commands from the root of a checkout in a folder that Docker Desktop can share. The new directory saves the training output, policy, and benchmark results. To resume after an interruption, rerun the `docker compose` command with the original run directory.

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

### Validating the Frozen Policy on 396 New Queries

The third round used the same template switches, join trees, and 5% and 20% validation thresholds as the previous round. After freezing the policy, we generated 12 new queries for each of the same 33 templates. The generator preserves the original projections and join relationships, samples parameters from matching IMDb records, and removes duplicates of the 113 original JOB queries, the 983 JOB-sample queries, and 56 queries we had previously generated. Before timing, we saved all 396 SQL statements along with their sources, parameters, and sampling records. [Frozen policy](experiments/explicit-join-training-gate/policy.json) · [396 SQL statements and sampling records](experiments/explicit-join-fresh-imdb/workload.json) · [Run manifest and hashes](experiments/explicit-join-fresh-imdb/workload_manifest.json) · [Generation script](experiments/explicit-join-fresh-imdb/scripts/generate_fresh.py)

On the same Apple Silicon Mac running PostgreSQL 16.1, we executed each query once with default PostgreSQL and once with the frozen policy. For each template, half of the 12 queries ran in the default arm first, and half ran in the policy arm first. The policy rewrote 144 queries from 12 templates and ran the remaining 252 with the default SQL. All 396 queries returned at least one non-null value, with identical results in both arms and zero timeouts. [Timing code](experiments/explicit-join-fresh-imdb/scripts/measure_fresh.py) · [Per-query timings](experiments/explicit-join-fresh-imdb/measurements.jsonl) · [Summary and per-template results](experiments/explicit-join-fresh-imdb/results.json)

| Metric | Default PostgreSQL | Frozen policy |
| --- | ---: | ---: |
| Total end-to-end time | 598.117 s | 564.243 s (**down 5.66%**) |
| P95 query latency | 3.484 s | 2.089 s (**down 40.04%**) |
| Queries more than 20% slower than default | — | 27 |
| Queries taking more than twice the default time | — | 1 |

After freezing the template switches and join trees, we tested 396 queries with new parameter values on the same IMDb dataset. Compared with default PostgreSQL, the policy reduced total end-to-end time by **5.66%** and P95 latency by **40.04%**. The two arms returned identical results for every query, with zero timeouts.

- **The 144 rewritten queries** took 92.488 seconds in total, down from 136.036 seconds. Of these, 12 were more than 20% slower. The other 15 queries that exceeded the slowdown threshold ran identical default SQL in both arms, showing variation between individual timings.
- **All 12 queries in template `22` used default plans.** Template `16` remained enabled, and its total time rose from 7.941 to 10.409 seconds. Seven of its 12 queries were more than 20% slower. The largest relative slowdown was for `16_fresh_11`, which went from 0.425 to 0.888 seconds.

This round measures how known templates perform with new parameter values on the same IMDb dataset. We sampled combinations that match database records and timed each SQL statement once per arm.

<details>
<summary>Rerun the 396 published SQL statements on a Mac</summary>

Use the Mac CPU setup below to start the IMDb database and build the `replay` image. From the root of a complete checkout in a folder that Docker Desktop can share, run the following commands. The new directory saves the timings for this run. To resume after an interruption, rerun the `docker compose` command with the same `run_dir`.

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

### Full JOB-sample Results

In the first all-explicit experiment, we ran both arms of a paired comparison on the same PostgreSQL 16.1 instance. We ran each of the 983 queries once per arm and balanced which arm ran first within each template. Timing included any SQL rewriting, execution, and fetching the complete result. We rewrote all 983 queries in the explicit-join arm. Results matched for every query, with zero timeouts in both arms. [Per-query records](experiments/explicit-join-full-job/measurements.jsonl) · [Summary and per-template results](experiments/explicit-join-full-job/results.json)

| Metric | Default PostgreSQL | Explicit `JOIN` | Change |
| --- | ---: | ---: | ---: |
| Total end-to-end time | 905.325 s | 737.467 s | **down 18.54%** |
| End-to-end P95 latency | 1.950 s | 1.580 s | **down 18.99%** |

- **Per-query slowdowns.** 495 queries ran faster and 488 ran slower. Of these, 276 were more than 10% slower, 178 were more than 20% slower, and 73 took more than twice as long as in the default arm. Query `22_0021` went from 0.273 to 13.355 seconds.
- **The gains were concentrated in a few templates.** Total time fell for 19 of the 33 templates. JOB-sample template `26` went from 214.07 to 15.13 seconds, saving about 199 seconds. Template `22` went from 38.97 to 156.76 seconds. Excluding template `26`, the remaining 953 queries took 4.50% longer in total. These results motivated per-template validation.

### Early Comparisons for Template 28

With a fixed `Leading` hint, total request time for the 30-query sample rose from 4.892 to 10.998 seconds, mainly because of planning overhead. In a subsequent three-arm comparison with the same fixed join tree, explicit joins reduced total time from 4.766 seconds in the default arm to 3.160 seconds, while P95 latency rose from 246 to 414 milliseconds. The aggregate results were `NULL` for all 30 queries. [Fixed-hint results](experiments/par2qo-template28/results.json) · [Three-arm comparison](experiments/par2qo-template28/explicit_join.json)

To test non-null results separately, we sampled 56 matching parameter combinations from IMDb using the original `29b` SQL structure. We excluded these combinations from tree selection and calibration. We interleaved four runs and used the median timing for each query. The total time for ordinary `SELECT` statements went from 45.335 to 42.579 seconds, and P95 latency went from 954 to 778 milliseconds. Of the 56 queries, 45 ran faster and 11 ran slower, with a maximum slowdown of 7.2%. The 983-query JOB-sample results exclude this independent sample. [Frozen non-null parameter sets](experiments/explicit-join-holdout/holdout.json) · [Holdout results](experiments/explicit-join-holdout/results.json)

### Rerunning the Full Benchmark on a Mac

Use the Mac CPU setup below to start the IMDb database and build the `replay` image, then run the following commands from the repository root. The new directory saves the join-tree selection policy, per-query records, and summary. To resume after an interruption, rerun the same command with the original run directory. [Full benchmark script](experiments/explicit-join-full-job/full_job.py) · [Workload manifest](experiments/explicit-join-full-job/workload_manifest.json)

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

## Local JOB Reproduction Progress (2026-11-28)

After setting up the Mac environment, replaying the authors' results, and developing a CPU-based routing approach, we completed the following work on Windows with Docker, WSL 2, and an RTX 3060 Ti.

1. Using the pinned upstream commit, we collected new execution-time labels for 113 JOB training queries and trained Tree-Mamba for 200 epochs with `batch_size=256` and seed 3407. We retained the final checkpoint, `199.pt`.
2. We ran three full online trials on 983 JOB-sample queries. Athena's selected plans achieved approximately 1.178–1.193× SQL execution speedup. End-to-end latency, including candidate generation and scoring, was 3.086–3.181 times that of PostgreSQL.
3. To reduce planning overhead, we tested budgets of 5, 10, 20, and 2 additional candidates. In the budget-of-two run, total latency was 906.815 seconds compared with 908.539 seconds for PostgreSQL in the same run. P95 was 1.938 and 2.031 seconds, respectively. End-to-end latency was essentially at parity. The 0.19% difference in this single run needs further validation.
4. In an early local Top-2 experiment inspired by MoEPlan, learned routing took 874.719 seconds and fixed routing took 884.060 seconds. Learned routing reduced total latency by about 1.06%, with a slightly higher P95. The experiment used an earlier checkpoint and the median of three measurements per query. Comparing absolute latencies with the later budget-of-two experiment requires a shared checkpoint and timing protocol.

Inspired by MoEPlan, we built a local hint library and tested routing policies that screen candidates before generating plans. The 15-feature linear ranker is in `Athena/local-job/routing.py`. The repository also includes its original 9-feature RidgeRouter. The end-to-end routing results above are for the 15-feature ranker.

- [Early Chinese-language experiment summary v3](<reports/Athena 实验复现与优化总结 v3.pdf>)
- [Experiment log for reproducing the authors' workflow](Athena-repro-job256/实验记录.md)
- [Results from three online trials](Athena-repro-job256/online/three-round-summary.json)
- [Results for the budget of two](Athena-repro-job256/budget-2-online/summary.json)
- [Early routing results](Athena/local-job/results/extensions.summary.json)
- [Environment and pinned versions](Athena-repro-job256/provenance.json)

The final checkpoint has SHA-256 `d1970d881308790f5e2b681c0f4c181e89e483d436dbc0b9bca6f8ff879f5705`. The paper's 1.75× end-to-end JOB speedup remains unreplicated locally, and some of its datasets and ablations are outside the scope of the completed work.

A three-round comparison of direct Athena candidate truncation, fixed routing, and learned routing with the same new checkpoint and candidate budget remains pending. The explicit `JOIN` experiments above used a separate CPU-only setup on Mac.

This repository contains reports, code, checkpoints, summaries, and CSV files. Complete raw candidate plans and run records are available as GitHub Release assets. If you downloaded the lightweight version, follow the [experiment archive restoration instructions](docs/experiment-artifacts.md) to restore the raw data before running the scripts that recompute per-query results. The local dual-database setup still awaits validation on a clean machine.

## One-Step Setup and Training

This project reproduces Athena's JOB / IMDb experiments on PostgreSQL and evaluates MoEPlan-inspired ridge regression routing and a CPU-only approach that reuses explicit `JOIN` trees by template. The [Athena source and Docker configuration](Athena) support reproduction, and the [experiments directory](experiments) contains the explicit `JOIN` experiments. The setup scripts download and verify the IMDb data, build the images, start PostgreSQL, and check both the database and the plan selection workflow.

### One-Step Setup on Windows

Start Docker Desktop and confirm that it is running Linux containers. Clone the repository. For an existing clone, run `git pull --ff-only` from the repository root to update it.

```powershell
git clone https://github.com/fluffywood/5003-athena-reproduction.git
cd 5003-athena-reproduction
.\setup.cmd
```

After cloning, you can also double-click [setup.cmd](setup.cmd) in the repository root. The default mode sets up PostgreSQL, IMDb, replay of the authors' results, and a CPU environment for ridge regression. On the first run, the script downloads about 1.2 GB of IMDb data and imports it into the database. The `Setup complete` message confirms that the environment checks passed. Subsequent runs reuse the verified archive and the database volume.

To set up Tree-Mamba training on Windows, use an NVIDIA GPU, a Windows NVIDIA driver with WSL 2 support, and Docker Desktop with its WSL 2 backend. The following commands verify CUDA and then start training on the JOB data included in the repository. [Docker Desktop GPU setup](https://docs.docker.com/desktop/features/gpu/)

```powershell
.\setup.cmd -Gpu
cd Athena
docker compose run --rm athena
```

### Training on a Linux Server

The default training image targets Linux amd64. Install Docker, Docker Compose v2, NVIDIA drivers, and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) on the server. Clone the repository and run the following commands.

```bash
git clone https://github.com/fluffywood/5003-athena-reproduction.git
cd 5003-athena-reproduction
bash setup.sh --gpu
cd Athena
docker compose run --rm --user "$(id -u):$(id -g)" athena
```

Training checkpoints are saved in `Athena/models/athena/JOB/athena/3407/models/`. If the server requires a different PyTorch CUDA image, set `ATHENA_PYTORCH_IMAGE` before setup and training.

### Setup and Replay on Mac

```bash
bash setup.sh --cpu
cd Athena
docker compose -f docker-compose.yml -f compose.mac.yml run --rm replay
```

On Mac, we verified database initialization, candidate plan generation, and replay of 983 records from the authors. We also ran the explicit `JOIN` performance comparisons above and analyzed the execution plans for three representative cases.

### Project Materials and Sources

| Material | Location |
| --- | --- |
| Setup scripts and reproduction changes | [Windows](setup.cmd) · [Linux and Mac](setup.sh) · [Athena source and configuration](Athena) |
| Paper analysis and experiment plan | [Original Word document](<essay/Athena 论文解读与复现实验计划.docx>) |
| Upstream Athena source | [Pinned commit d5d52e9](https://github.com/DBGroup-SUSTech/Athena/tree/d5d52e950a5d14c43c65227c82c1778acdb7454e) |
| MoEPlan source | [Jason010122/MoEPlan](https://github.com/Jason010122/MoEPlan) |
| Original papers and data | [Athena DOI](https://doi.org/10.1145/3725395) · [MoEPlan DOI](https://doi.org/10.1145/3800575) · [JOB IMDb archive](https://event.cwi.nl/da/job/imdb.tgz) |

The scripts download the original IMDb archive and save newly trained models locally. Use the DOI links above to access the papers.

## Athena Paper Overview and Replication Plan

[Original Word document](<essay/Athena 论文解读与复现实验计划.docx>)

Athena uses machine learning to help PostgreSQL choose faster execution plans for a SQL query. This section records the project's early experiment plan and the upstream defaults. See the project progress above for the completed Athena replication, online candidate exploration, and explicit `JOIN` results. The [JOB replication log](Athena-repro-job256/实验记录.md) documents the procedure used for the original Athena replication.

### Why the Same SQL Query Can Run at Different Speeds

Suppose you want to find French films featuring a particular actor. The database can filter for films featuring the actor and then check their countries of production. It can also find all French films first and then check the cast of each one. Both approaches return the same answer, but the amount of data they read and join along the way can differ substantially. An execution plan organizes these operations into a tree. Before running a query, PostgreSQL estimates how many rows each approach will process and picks the plan with the lowest estimated cost. Large estimation errors can lead it to choose a slow plan.

### How Athena Chooses an Execution Plan

**Generate alternative plans.** Athena varies which tables are on the left and right sides of the final join. It reuses subplans that PostgreSQL has already computed during planning, so different final joins yield structurally distinct complete candidates. This expands the search without evaluating every join order individually.

**Score the candidates.** Tree-Mamba reads plan-tree features such as operator types and estimated row counts. It first captures how neighboring nodes interact, then combines information from the two child branches as it moves up the tree. This gives each parent node information about the work performed below it. The model assigns each candidate a relative score and picks the one with the lowest score. The scores are used to rank plans.

**Give costly ranking errors more weight.** During training, Athena compares two plans for the same SQL query and weights the comparison by the difference in measured runtimes. Reversing two plans that take 100 and 110 milliseconds adds only 10 milliseconds. Reversing two plans that take 100 milliseconds and 10 seconds adds nearly 10 seconds. The authors use weighted TaiLr to give the latter kind of error more influence during training.

Table 2 of the paper reports that total end-to-end JOB time fell from 1666 seconds with stock PostgreSQL to 954 seconds with Athena, about 57% of the baseline. STATS-CEB, TPC-DS, and DSB also improved. Our initial focus was JOB because we had already set up IMDb in Docker and the repository supplies the queries and candidate plans for that experiment. [1][2]

### Replication Steps

#### Step 1. Verify the Local Environment

This step is complete. We ran Athena_PG 16.1 on an Apple Silicon Mac and verified that IMDb contained 21 tables and that the `title` table had 2,528,312 rows. JOB query `1a.sql` ran successfully, and the optimizer generated 12 candidate join orders for it. Following step 3.3 of the README, we read all 983 JOB-sample execution records supplied by the authors. Their recorded execution times totaled approximately 818.366 seconds. The 954 seconds reported in the paper also include planning and model scoring, so the two totals cover different portions of the workflow.

```bash
cd Athena
docker compose -f docker-compose.yml -f compose.mac.yml up -d --wait postgres
docker compose -f docker-compose.yml -f compose.mac.yml run --rm replay
```

#### Step 2. Prepare Plans for Training and Testing

Train on the 113 original queries in `workloads/JOB` and test on the 983 expanded queries in `workloads/JOB-sample`. Both sets draw from the same 33 query templates and correspond to the paper's main JOB experiment. First run the training workflow with the candidate plans and timings included in the repository. Then group queries by the number of joined tables and regenerate candidates for a few queries in each group to check that we can generate alternatives, pass hints back to the database, and measure actual runtimes. Finally, generate new candidates for the 983 test queries and keep the default plan as candidate 0. [1 §7.1][2]

```bash
python -u src/Athena/generate_dataset.py --database imdb --workload JOB
python -u src/Athena/generate_dataset.py --database imdb --workload JOB-sample \
  --generate_candidate_plans
```

Run the first command only when regenerating all training candidates. The generator writes to `datasets`. Use a separate working copy and record each candidate by query name and plan fingerprint. Candidate indices can change when plans are regenerated, so record new selections and timings for the new candidate set. The generator adds hints one at a time. Before regenerating candidates, make sure each hint is added to the original SQL. The repository's Docker Compose configuration sets `ATHENA_PLANS_FILE` to `/var/lib/athena-plans/Athena_join_order_plans.txt`, which the client and database access through a shared volume. If that variable is unset, the collection script falls back to `/tmp/Athena_join_order_plans.txt`. In a custom setup, make sure the client can read the file written by the database and connects to the corresponding database instance.

#### Step 3. Retrain the Model and Select Plans

The upstream training and inference code explicitly uses CUDA. Run this step on a Linux host with an NVIDIA GPU. When using the upstream Compose configuration, replace the outdated `ours` method name in the training command with `athena`. The upstream JOB configuration uses random seed 3407, 200 training epochs, a batch size of 512, a learning rate of 0.00001, and weighted-loss parameters α=1 and γ=0.9. The repository also provides the [199.pt](Athena-repro-job256/run/models/athena/JOB/athena/3407-batch256/models/199.pt) checkpoint from our local replication with batch size 256. Run the commands below in the configured GPU environment. [2]

```bash
export CUBLAS_WORKSPACE_CONFIG=:4096:8
python scripts/run_experiments.py --models athena --workloads JOB \
  --methods athena --seeds 3407
python src/Athena/test.py --dataset imdb/JOB-sample/Athena \
  --model models/athena/JOB/athena/3407/models/199.pt
```

### How to Evaluate the Replication

#### Step 4. Benchmark on the Same Machine

Benchmark the stock PostgreSQL default plan and full Athena on the same 983 test queries. Use the same data, database settings, warm-up procedure, timeout, and concurrency level. After warm-up, interleave the two approaches, run each query at least three times, and report the median. Measure candidate planning, model scoring, and execution of the selected plan separately, as well as wall-clock time from submission to completion. End-to-end timing should include the plans generated and scored during that run. Record the execution plan, timeout status, and timing for each run of each query.

The benchmark must execute queries live. The current `scripts/test_model.py` prefers cached results, and its live path recognizes only `JOP`, while the README passes `Athena`. Fix that path or write a separate timing script. Verify that candidate 0 runs without a hint and that each other candidate receives only its corresponding `Leading` hint. Use `EXPLAIN` to verify the execution tree. The script prints a hard-coded GMRL of 1, so calculate the metrics from the measured per-query results. [2]

#### Results to Report

| **Experiment** | **JOB results in the paper** | **Results to report** |
| --- | --- | --- |
| Overall performance | Table 2<br>PostgreSQL: 1666 seconds<br>Athena: 954 seconds | Total end-to-end time for both approaches and the speedup |
| Cost by stage | Tables 9 to 11<br>Planning, inference, and training | Time per stage and the candidate count for each query |
| Query-level regressions | Figure 8<br>36 queries slowed down, 161 sped up | Per-query speedups and slowdowns, timeout count, and P95 latency |
| Benefit of the weighted loss | Table 8<br>Weighted TaiLr: 954 seconds<br>Standard BCE: 1034 seconds | Retrain and benchmark the control model with the same candidates and model architecture |

Times in the table come from the authors' experimental machine. Figure 8 omits queries whose runtimes differ by less than 1 second. [1 §7]

P95 is the time within which 95% of queries complete. Complete the first three comparisons before testing the weighted loss. The fourth tests whether weighting the training loss by runtime differences helps. Keep the candidates, training configuration, and seed fixed and change only the loss. The standard BCE control uses equal weights. This can be configured in the repository code with α=0 and γ=0. Document the environment, raw records for each run, and summary tables in the final report. The main questions are whether Athena shows similar gains on our machine and how execution and planning times contribute to the result. [2]

The current scope is the main JOB experiment. The paper also compares results on three other datasets and tests robustness by using different templates for training and testing. A broader replication would need to prepare those datasets and splits separately. [1 §7.1–7.2]

### Select Join Orders Before Generating Plans

#### Motivation from MoEPlan

In Table 9 of the paper, cumulative JOB planning time was 132 seconds for Athena and 11 seconds for stock PostgreSQL. The repository scripts first search join orders, then generate plans one at a time. Our goal was to reduce the cost of that full search while retaining fast plans. [1][2]

MoEPlan extracts features from the default plan, learns to shortlist promising optimizers, and lets the selected optimizers generate plans. We borrow this screening step and apply it to the join orders found by Athena. After generating the plans, Athena's Tree-Mamba still makes the final selection. [3 §3]

#### Build the Candidate Library and Select Hints

**Offline preparation.** Keep 3–5 join orders per JOB template, expressed as `Leading` hints. The repository contains only 2–6 original training queries per template. Define the training, calibration, and test splits first. Build the library from training queries and measure each candidate's runtime. Use the measured runtimes to train a small model shared across templates. The model ranks candidates using estimated row counts from the default plan and the structure of the hint. Reserve the test queries for final evaluation.

**Online selection.** When an actor or year changes within a template, the best table to filter first may change too. The model reads the default plan for the current query and selects two hints. PostgreSQL generates new plans only for those hints, and Tree-Mamba chooses among those two plans and the default. Unseen templates fall back to full Athena.

#### Run the Ridge Regression Model on a Mac

The [ridge regression experiment script](Athena/scripts/run_ridge_router.py) collects `Leading` hints and measured runtimes from the JOB training queries. It reads estimated row counts from the default plan, uses ridge regression to predict each hinted plan's runtime relative to the default, and generates candidates for the two lowest-scoring hints. Start with template 1 on a Mac with IMDb configured. Run collection commands serially because the database writes candidate join orders to a shared file.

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

printf 'Experiment files saved in %s\n' "$ridge_dir"
```

`samples.json` stores hints and measured runtimes. `model.json` stores the ridge regression weights and the candidate library. `route.json` stores the default plan, generated candidates, and the number of planner calls. `fallback_required` indicates that full Athena should handle the query. This CPU experiment ends after candidate generation. In the full experiment, Tree-Mamba then chooses the plan to execute.

#### Evaluate Whether Screening Helps

**Start with a small sample on a Mac.** Choose a few templates. Both approaches retain the default plan and generate two additional candidates. The fixed approach chooses the two hints with the fastest average training runtime, while the learned approach selects hints for the current query. Benchmark all plans in the small candidate library. Record planner calls and planning times for both approaches, along with the gap between the fastest plan retained by each and the fastest plan in the full library.

**Run the full comparison on a GPU.** Freeze the candidate library and routing policy. Use a common Tree-Mamba checkpoint to compare full Athena, fixed Top-2, and learned Top-2. Include a separate stock PostgreSQL baseline. Record total end-to-end runtime, P95, and the number of queries that slow down substantially. Include the time to obtain the default plan and route the query. The first round covers new parameters for known templates.

Keep learned routing only if it misses fewer fast plans than fixed routing, reduces end-to-end time relative to full Athena, and preserves or improves P95.

#### References

- [1] Li et al., Athena, SIGMOD 2025. [Paper DOI](https://doi.org/10.1145/3725395)

- [2] Athena upstream repository. The replication is based on `d5d52e9`. [README and source code](https://github.com/DBGroup-SUSTech/Athena/tree/d5d52e950a5d14c43c65227c82c1778acdb7454e)

- [3] Liu et al., MoEPlan, ACM TKDD, April 2026. [Paper DOI](https://doi.org/10.1145/3800575)
