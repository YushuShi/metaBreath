"""Rebuild saved COPD/IPF summaries and article coverage without screening calls.

Run with: python -m scripts.nonmalignant_summary
The active bundle must verify before any summaries are replaced. Study caches,
screening decisions and the original coverage denominator remain unchanged.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.ticker import MaxNLocator
import pandas as pd

import meta_analysis
from scripts import build_summary_plots as summary
from scripts import export_interim_campaign as exporter
from scripts.analysis_evidence import prepare_row, select_estimates
from analysis_settings_backend import select_cohort_pooling_frame


LABELS = {
    'en': ['Evidence coverage', 'Unique articles per exposure', 'Selected for RR summary',
           'Visible without RR synthesis', '{papers} unique articles | {exposures} exposures',
           'Articles may appear under several exposures; bars must not be added across exposures.',
           'Saved reviewed evidence; screening incomplete. Coverage does not indicate effect direction.',
           'One-study estimates appear in the workbook; forest summaries require at least two studies.'],
    'zh-CN': ['证据覆盖情况', '每种营养因子的独立文献数', '纳入 RR 汇总', '展示但未纳入 RR 合成',
              '{papers} 篇独立文献 | {exposures} 种营养因子',
              '同一文献可涉及多种营养因子；请勿将不同营养因子的条形计数相加。',
              '已审核的保存证据；筛选尚未完成。覆盖情况不代表效应方向。',
              '单项研究估计值列于工作簿；森林图汇总至少需要两项研究。'],
    'zh-TW': ['證據涵蓋情況', '每種營養因子的獨立文獻數', '納入 RR 彙總', '顯示但未納入 RR 合成',
              '{papers} 篇獨立文獻 | {exposures} 種營養因子',
              '同一文獻可涉及多種營養因子；請勿將不同營養因子的長條計數相加。',
              '已審核的儲存證據；篩選尚未完成。涵蓋情況不代表效應方向。',
              '單項研究估計值列於工作簿；森林圖彙總至少需要兩項研究。'],
    'nl': ['Bewijsoverzicht', 'Unieke artikelen per blootstelling', 'Geselecteerd voor RR-overzicht',
           'Zichtbaar zonder RR-synthese', '{papers} unieke artikelen | {exposures} blootstellingen',
           'Artikelen kunnen bij meerdere blootstellingen staan; tel de balken niet bij elkaar op.',
           'Opgeslagen beoordeeld bewijs; screening onvolledig. Aantallen tonen geen effectrichting.',
           'Schattingen uit één studie staan in de werkmap; forestplots vereisen minstens twee studies.'],
    'ko': ['근거 현황', '노출별 고유 논문 수', 'RR 요약에 선택됨', 'RR 합성 없이 표시됨',
           '고유 논문 {papers}편 | 노출 {exposures}개',
           '논문은 여러 노출에 포함될 수 있으므로 노출별 막대 수치를 합산하지 마세요.',
           '저장된 검토 완료 근거이며 선별은 미완료입니다. 논문 수는 효과 방향을 나타내지 않습니다.',
           '단일 연구 추정치는 통합 문서에 표시되며 숲 그림 요약에는 최소 두 연구가 필요합니다.'],
}


def rr_summary_rows(rows, disease, exposure):
    """Apply the saved selection and existing native-RR scientific gates."""
    frame = pd.DataFrame([prepare_row(row) for row in rows])
    if frame.empty:
        return frame
    frame = meta_analysis.nonmalignant_evidence_rows(frame, for_pooling=True)
    frame = meta_analysis.human_pooling_rows(frame)
    frame = meta_analysis.filter_curated_meta_analysis_exclusions(frame, disease, exposure, 'Incidence')
    if frame.empty:
        return frame
    effect = summary._numeric(frame, 'Effect Size')
    low, high = summary._numeric(frame, 'Lower CI'), summary._numeric(frame, 'Upper CI')
    selected = frame.loc[
        frame['Effect Type'].map(meta_analysis.normalize_effect_type).eq('RR')
        & frame['Quality Score'].str.strip().str.lower().isin({'good', 'moderate'})
        & effect.gt(0) & low.gt(0) & high.gt(low) & low.le(effect) & effect.le(high)
    ].copy()
    return select_cohort_pooling_frame(select_estimates(selected, exposure, disease=disease))


def coverage(caches, disease, *, estimates=None):
    papers, selected_papers, contexts = set(), set(), set()
    calculated = {r['Exposure']: r for r in estimates} if estimates is not None else None
    exposures = []
    for path, exposure in caches:
        payload = json.loads(path.read_text())
        if not payload.get('studies'):
            continue
        frame = meta_analysis.nonmalignant_evidence_rows(pd.DataFrame(payload['studies']))
        rows = frame.to_dict(orient='records')
        if not rows:
            continue
        ids = {str(row['PMID']) for row in rows}
        if any(not pmid.isdigit() for pmid in ids):
            raise ValueError(f'Coverage requires a PMID for each article: {path}')
        selected = rr_summary_rows(rows, disease, exposure)
        selected_ids = set(selected['PMID'].astype(str)) if len(selected) else set()
        # Fail on a discrepancy instead of publishing counts that differ from
        # the actual summary workbook. No scientific policy is changed here.
        estimate = (calculated.get(exposure) if calculated is not None
                    else summary.summarize_cache(path, disease, exposure, False))
        if len(selected) != (estimate['number studies'] if estimate else 0):
            raise ValueError(f'Coverage and RR summary selection disagree: {path}')
        papers.update(ids)
        selected_papers.update(selected_ids)
        contexts.update(str(row['context_id']) for row in rows)
        exposures.append({
            'exposure': exposure, 'label': summary.exposure_label(summary.REPO_ROOT, exposure),
            'article_count': len(ids), 'rr_article_count': len(selected_ids),
            'display_article_count': len(ids - selected_ids),
            'rr_estimate_count': len(selected),
        })
    exposures.sort(key=lambda row: (-row['article_count'], row['label']))
    return {
        'article_count': len(papers), 'rr_article_count': len(selected_papers),
        'context_count': len(contexts), 'exposure_count': len(exposures),
        'rr_estimate_count': sum(row['rr_estimate_count'] for row in exposures),
        'exposures': exposures,
    }


def coverage_plot(path, data, disease, mode, locale):
    labels = LABELS[locale]
    rows = data['exposures']
    height = max(6.4, len(rows) * .32 + 3.3)
    with plt.rc_context({'font.family': summary.font_family(locale), 'font.size': 10,
                         'pdf.fonttype': 42, 'axes.unicode_minus': False}):
        fig, ax = plt.subplots(figsize=(12, height), facecolor='white')
        fig.subplots_adjust(left=.38, right=.95, top=1 - 1.55/height, bottom=1.3/height)
        selected = [row['rr_article_count'] for row in rows]
        visible = [row['display_article_count'] for row in rows]
        ax.barh(range(len(rows)), selected, color='#147d80', height=.66)
        ax.barh(range(len(rows)), visible, left=selected, color='#bccbdf', height=.66)
        names = [summary.exposure_label(summary.REPO_ROOT, row['exposure'], locale) for row in rows]
        ax.set_yticks(range(len(rows)), names)
        ax.invert_yaxis()
        for index, row in enumerate(rows):
            ax.text(row['article_count'] + .12, index, str(row['article_count']), va='center', color='#27394f')
        ax.set_xlim(0, max(row['article_count'] for row in rows) + 1)
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_xlabel(labels[1], labelpad=10)
        ax.set_axisbelow(True)
        ax.grid(axis='x', color='#e7edf4', linewidth=.8)
        for side in ('top', 'right', 'left'):
            ax.spines[side].set_visible(False)
        ax.spines['bottom'].set_color('#bdc9d7')
        ax.tick_params(axis='both', length=0, pad=7)
        title = summary.disease_label(disease, locale)
        if locale == 'en':
            title = disease
        fig.text(.045, 1-.35/height, labels[0], fontsize=19, weight='bold', color='#17375b', va='top')
        fig.text(.045, 1-.72/height, title, fontsize=12, color='#27394f', va='top')
        fig.text(.045, 1-1.03/height, labels[4].format(papers=data['article_count'], exposures=len(rows)), color='#526276', va='top')
        ax.legend(handles=[Patch(color='#147d80', label=labels[2]), Patch(color='#bccbdf', label=labels[3])],
                  loc='lower left', bbox_to_anchor=(0, 1.01), borderaxespad=0, frameon=False, fontsize=9)
        mode_text = summary.plot_text('include_subexposures', locale) + ': ' + summary.plot_text(mode, locale)
        footnotes = [mode_text, labels[5], labels[6], labels[7]]
        for i, line in enumerate(footnotes):
            fig.text(.045, (.87 - i*.20)/height, line, fontsize=8.3, color='#526276')
        path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, facecolor='white')
        fig.savefig(path.with_suffix('.png'), dpi=150, facecolor='white')
        plt.close(fig)


def refresh():
    root = summary.REPO_ROOT
    pointer = json.loads((root/'combined/nonmalignant_active_view.json').read_text())
    manifest_path = root/'combined'/pointer['namespace']/'interim_manifest.json'
    if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != pointer['manifest_sha256']:
        raise ValueError('Active manifest checksum differs')
    exporter.activate(manifest_path)  # Verify every declared source asset first.
    manifest = json.loads(manifest_path.read_text())
    with TemporaryDirectory(prefix='metabreath-summaries-') as directory:
        _refresh_plots(root, manifest_path, manifest, Path(directory))


def _refresh_plots(root, manifest_path, manifest, staging):
    generated = []
    for mode in ('yes', 'no'):
        base = manifest_path.parent/'subexposure_views'/mode
        cache_root, plot_root = base/'Cached_results', staging/mode
        old = json.loads((base/'Plot/summary_manifest.json').read_text())
        rebuilt = summary.build(cache_root, plot_root)
        rebuilt['screening_coverage'] = old['screening_coverage']
        for disease, caches in summary.inventory(cache_root).items():
            scope = rebuilt['scopes'][summary.safe_component(disease)]
            data = coverage(caches, disease)
            scope['evidence_coverage'] = data
            filename = 'evidence_coverage_' + summary.safe_component(disease) + '.pdf'
            locales = {}
            for locale in rebuilt['languages']:
                target = summary._localized_plot_path(plot_root, filename, locale)
                coverage_plot(target, data, disease, mode, locale)
                locales[locale] = str(target.relative_to(plot_root))
            scope['plots']['evidence-coverage'] = {
                'filename': filename, 'available': bool(data['article_count']),
                'exposure_count': data['exposure_count'], 'locales': locales, 'preview': True,
            }
        (plot_root/'summary_manifest.json').write_text(json.dumps(rebuilt, indent=2) + '\n')
        generated.extend((path, base/'Plot'/path.relative_to(plot_root))
                         for path in plot_root.rglob('*') if path.is_file())
    files = manifest['files_sha256']
    # All modes and languages must finish before the existing bundle changes.
    for source, path in generated:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.read_bytes())
        files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest['summary_refresh'] = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'builder_sha256': {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in (Path(__file__), Path(summary.__file__))},
        'source': 'Existing validated saved caches; screening decisions unchanged',
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    exporter.activate(manifest_path)
    print(f'Refreshed summaries and verified {len(files)} bundled assets.')


if __name__ == '__main__':
    refresh()
