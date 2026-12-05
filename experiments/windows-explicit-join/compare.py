"""Validate paired Mac/Windows raw logs and regenerate the report outputs."""
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
import numpy as np


HERE = Path(__file__).resolve().parent
EXPERIMENTS = HERE.parent
REPORTS = EXPERIMENTS.parent / 'reports'
BASE = 'postgres_default'
GATED = 'training_gated'
PLATFORMS = ('Mac', 'Windows')
BENCHMARKS = {
    'full-job': (983, [('explicit_join_policy', '983 JOB-sample / first all-explicit')]),
    'training-gate': (983, [('all_explicit', '983 JOB-sample / three-arm all-explicit'),
                            (GATED, '983 JOB-sample / three-arm gated')]),
    'fresh-imdb': (396, [(GATED, '396 new parameters / frozen gate')]),
}
COLORS = {'Mac': '#5c768d', 'Windows': '#1b6b6b'}


def load(directory):
    return [json.loads(line) for line in (directory / 'measurements.jsonl').read_text(encoding='utf-8').splitlines()]


def summarize(rows, arm):
    timings = np.array([[row['arms'][name]['wall_ms'] / 1000 for name in (BASE, arm)] for row in rows])
    if not (np.isfinite(timings).all() and (timings > 0).all()):
        raise ValueError('Timings must be finite and positive')
    baseline, strategy = timings.sum(axis=0)
    p95_baseline, p95_strategy = np.quantile(timings, .95, axis=0)
    def for_arm(row, key):
        value = row[key]
        return value[arm] if isinstance(value, dict) else value

    matched = [for_arm(row, 'matching_results') for row in rows]
    explicit = sum(for_arm(row, 'explicit_applied') for row in rows)
    return {
        'verified_equal_results': matched.count(True), 'result_mismatches': matched.count(False),
        'baseline_timeouts': sum(row['arms'][BASE]['status'] == 'timeout' for row in rows),
        'strategy_timeouts': sum(row['arms'][arm]['status'] == 'timeout' for row in rows),
        'query_count': len(rows), 'explicit_queries': explicit, 'baseline_seconds': float(baseline), 'strategy_seconds': float(strategy),
        'saving_seconds': float(baseline - strategy), 'total_reduction_pct': float(100 * (1 - strategy / baseline)),
        'baseline_p95_seconds': float(p95_baseline), 'strategy_p95_seconds': float(p95_strategy),
        'p95_reduction_pct': float(100 * (1 - p95_strategy / p95_baseline)),
        'faster_queries': int((timings[:, 0] > timings[:, 1]).sum()),
        'over_20_percent_slower': int((timings[:, 1] > 1.2 * timings[:, 0]).sum()),
    }


def read_comparisons():
    comparisons = []
    for suite, (count, arms) in BENCHMARKS.items():
        directories = (EXPERIMENTS / f'explicit-join-{suite}', HERE / suite)
        mac, windows = (load(directory) for directory in directories)
        manifests = [json.loads((directory / 'workload_manifest.json').read_text(encoding='utf-8'))
                     for directory in directories]
        if manifests[0] != manifests[1]:
            raise ValueError(f'{suite}: workload manifests differ')
        identities = [[(row['query'], row['family'], row['order']) for row in rows] for rows in (mac, windows)]
        if (identities[0] != identities[1] or len(identities[0]) != count
                or len({item[0] for item in identities[0]}) != count):
            raise ValueError(f'{suite}: measurements differ in query count, ID, family or schedule')
        for platform, rows in zip(PLATFORMS, (mac, windows)):
            for row in rows:
                if any(result['status'] not in {'ok', 'timeout'} for result in row['arms'].values()):
                    raise ValueError(f'{suite}: {platform} has an unknown status for {row["query"]}')
        for m, w in zip(mac, windows):
            if m['explicit_applied'] != w['explicit_applied'] or m['fallback_reason'] != w['fallback_reason']:
                raise ValueError(f'{suite}: mismatched arm application for {m["query"]}')
        for arm, label in arms:
            entry = {'suite': suite, 'arm': arm, 'label': label, 'platforms': {}}
            for platform, rows in zip(PLATFORMS, (mac, windows)):
                by_family = {family: [row for row in rows if row['family'] == family] for family in range(33)}
                stats = {
                    'all': summarize(rows, arm),
                    'without_template_26': summarize([row for row in rows if row['family'] != 26], arm),
                    'per_template': {str(family): summarize(family_rows, arm)
                                     for family, family_rows in by_family.items()},
                }
                if suite == 'fresh-imdb':
                    for label, enabled in [('rewritten_only', True), ('fallback_only', False)]:
                        stats[label] = summarize([row for row in rows if row['explicit_applied'][arm] == enabled], arm)
                entry['platforms'][platform] = stats
            comparisons.append(entry)
    return comparisons


def finish(ax):
    ax.spines[['top', 'right', 'bottom', 'left']].set_visible(False)
    ax.axvline(0, color='#263849', linewidth=.9, zorder=1)
    ax.grid(axis='x', color='#dce4ea', linewidth=.65)
    ax.set_axisbelow(True)
    ax.tick_params(length=0, pad=5)


def plot_reductions(comparisons):
    fig, axes = plt.subplots(1, 2, figsize=(9.1, 3.35), sharey=True)
    fig.subplots_adjust(left=.238, right=.975, top=.817, bottom=.187, wspace=.22)
    ticks = ['983: first all-explicit', '983: three-arm all-explicit', '983: three-arm gated',
             '396: new parameters']
    ranks = np.arange(len(ticks))
    values = [entry['platforms'][platform][scope]['total_reduction_pct']
              for entry in comparisons for platform in PLATFORMS for scope in ('all', 'without_template_26')]
    xmin, xmax = min(-16, min(values)), max(32, max(values))
    pad = (xmax - xmin) * .19
    for ax, scope, title in zip(axes, ('all', 'without_template_26'), ('All templates', 'Without template 26')):
        ax.set_xlim(xmin - pad, xmax + pad)
        for offset, platform in zip((-.17, .17), PLATFORMS):
            values = [entry['platforms'][platform][scope]['total_reduction_pct'] for entry in comparisons]
            ax.barh(ranks + offset, values, height=.29, color=COLORS[platform], zorder=2, label=platform)
            for y, value in zip(ranks + offset, values):
                ax.annotate(f'{value:+.1f}%', (value, y), xytext=(3 if value >= 0 else -3, 0),
                            textcoords='offset points',
                            ha='left' if value >= 0 else 'right', va='center', fontsize=8)
        finish(ax)
        ax.set_title(title, loc='left', fontsize=11, fontweight='semibold')
        ax.set_xlabel('Reduction in total latency (%)', fontsize=9)
    axes[0].set_yticks(ranks, ticks, fontsize=9)
    axes[0].invert_yaxis()
    axes[0].legend(loc='lower left', bbox_to_anchor=(0, 1.16), ncols=2, frameon=False, fontsize=9)
    fig.savefig(REPORTS / 'athena-cross-platform-overview.pdf')
    plt.close(fig)


def plot_templates(comparison):
    fig, ax = plt.subplots(figsize=(8.65, 4.5))
    fig.subplots_adjust(left=.09, right=.975, top=.85, bottom=.148)
    family_numbers = [f'{family:02d}' for family in range(33)]
    mac = comparison['platforms']['Mac']['per_template']
    windows = comparison['platforms']['Windows']['per_template']
    values = np.array([[mac[str(family)]['saving_seconds'], windows[str(family)]['saving_seconds']]
                       for family in range(33)])
    ranks = np.arange(33)
    is_rewritten = np.array([bool(mac[str(family)]['explicit_queries']) for family in range(33)])
    for index, platform in enumerate(PLATFORMS):
        x = ranks + (-.19 if index == 0 else .19)
        ax.bar(x[is_rewritten], values[is_rewritten, index], width=.35, color=COLORS[platform])
        ax.bar(x[~is_rewritten], values[~is_rewritten, index], width=.35,
               facecolor='white', edgecolor=COLORS[platform], linewidth=.55, hatch='///')
    for family in (16, 22, 26):
        ax.axvspan(family-.48, family+.48, color='#e7eff0', zorder=0)
    ax.axhline(0, color='#263849', linewidth=.9)
    ax.spines[['top', 'right', 'bottom', 'left']].set_visible(False)
    ax.grid(axis='y', color='#dce4ea', linewidth=.65)
    ax.set_axisbelow(True)
    ax.set_xlim(-.65, 32.65)
    ax.set_xticks(ranks, family_numbers, fontsize=7.5, rotation=45)
    ax.set_xlabel('JOB template')
    ax.set_ylabel('Time saved (s)')
    ax.tick_params(length=0, pad=4)
    keys = [Patch(facecolor=COLORS[p], label=p) for p in PLATFORMS]
    keys.append(Patch(facecolor='white', edgecolor='#5c768d', hatch='///', label='Identical default SQL'))
    ax.legend(handles=keys, loc='lower left', bbox_to_anchor=(-.015, 1.015), ncols=3, frameon=False)
    fig.savefig(REPORTS / 'athena-cross-platform-templates.pdf')
    plt.close(fig)


def write_latex(comparisons):
    lines = []
    short_names = ['First all-explicit', 'Three-arm all-explicit', 'Three-arm gated', 'New parameters, gated']
    for entry, label in zip(comparisons, short_names):
        for platform in PLATFORMS:
            stats = entry['platforms'][platform]['all']
            name = label if platform == 'Mac' else ''
            lines.append(' & '.join([name, platform, f"{stats['baseline_seconds']:,.2f}",
                         f"{stats['strategy_seconds']:,.2f}", f"{stats['total_reduction_pct']:+.2f}\\%",
                         f"{stats['p95_reduction_pct']:+.2f}\\%", str(stats['over_20_percent_slower'])]) + r' \\')
    table = '\\newcommand{\\CrossPlatformRows}{%\n' + '\n'.join(lines) + '\n}\n'
    (REPORTS / 'athena-cross-platform-table.tex').write_text(table, encoding='utf-8')


def describe(value):
    return f'{"down" if value >= 0 else "up"} {abs(value):.2f}\\%'


def write_findings(comparisons):
    gated = next(item['platforms'] for item in comparisons if item['suite'] == 'training-gate' and item['arm'] == GATED)
    fresh = comparisons[-1]['platforms']
    mac, windows = (fresh[platform] for platform in PLATFORMS)
    total = 'total_reduction_pct'
    p95 = 'p95_reduction_pct'
    base, policy = 'baseline_seconds', 'strategy_seconds'
    mac_saving, win_saving = (group['per_template']['26']['saving_seconds'] for group in (mac, windows))
    snippets = [
        r'\paragraph{JOB-sample results.} '
        f"With the three-arm gated policy, total latency was {describe(gated['Mac']['all'][total])} on Mac "
        f"and {describe(gated['Windows']['all'][total])} on Windows. Removing template~26 gave reductions of "
        f"{gated['Mac']['without_template_26'][total]:.2f}\\% and {gated['Windows']['without_template_26'][total]:.2f}\\%, respectively.",
        r'\paragraph{New-parameter results.} '
        f"On Mac, total latency was {describe(mac['all'][total])} and P95 was {describe(mac['all'][p95])}. "
        f"On Windows, total latency was {describe(windows['all'][total])} and P95 was {describe(windows['all'][p95])} "
        f"({windows['all']['baseline_p95_seconds']:.3f} to {windows['all']['strategy_p95_seconds']:.3f}~s). "
        f"The Windows run verified matching results for {windows['all']['verified_equal_results']} of 396 paired queries. "
        f"There were {windows['all']['baseline_timeouts']} default and {windows['all']['strategy_timeouts']} policy timeouts. "
        f"Across the 144 rewritten Windows queries, total latency was {describe(windows['rewritten_only'][total])} "
        f"and P95 was {describe(windows['rewritten_only'][p95])}. "
        f"Across the 252 Windows fallback queries, which submitted the same SQL in both arms, it was "
        f"{describe(windows['fallback_only'][total])}. This subset indicates how much timings can differ without a rewrite.",
        r'\paragraph{Concentration of savings.} '
        f"The measured net contribution of template~26 was {mac_saving:+.2f}~s on Mac and {win_saving:+.2f}~s on Windows. "
        f"Without template~26, total latency was {describe(mac['without_template_26'][total])} on Mac and "
        f"{describe(windows['without_template_26'][total])} on Windows. For template~16, total latency was "
        f"{describe(mac['per_template']['16'][total])} on Mac and {describe(windows['per_template']['16'][total])} on Windows. "
        f"On Windows, template~22 used default SQL in both arms and took "
        f"{windows['per_template']['22'][base]:.2f}~s and {windows['per_template']['22'][policy]:.2f}~s, respectively. "
        f"The {windows['per_template']['22']['saving_seconds']:+.2f}~s difference for this unchanged template "
        f"is part of the measured {windows['all']['saving_seconds']:+.2f}~s whole-workload saving. "
        f"The rewritten subset saved {windows['rewritten_only']['saving_seconds']:.2f}~s on Windows "
        f"versus {mac['rewritten_only']['saving_seconds']:.2f}~s on Mac.",
        r'\paragraph{One template changed direction.} '
        f"Template~28 was {describe(mac['per_template']['28'][total])} on Mac and "
        f"{describe(windows['per_template']['28'][total])} on Windows. This illustrates that using the same "
        "join tree and filter values can still yield different relative performance across environments.",
    ]
    (REPORTS / 'athena-cross-platform-findings.tex').write_text('\n\n'.join(snippets) + '\n', encoding='utf-8')



def main():
    comparisons = read_comparisons()
    (HERE / 'comparison.json').write_text(json.dumps(comparisons, indent=2) + '\n', encoding='utf-8')
    plot_reductions(comparisons)
    plot_templates(comparisons[-1])
    write_latex(comparisons)
    write_findings(comparisons)


if __name__ == '__main__':
    main()
