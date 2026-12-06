"""从现有会话记录生成面板视图；不修改任务、成果或时间线。"""
from bisect import bisect_right
from datetime import datetime

from .reasoning import LEVEL_NAMES
from .store import ACTIVE_STATUSES, CHAT_JOBS, STATUSES

WORKFLOW_STARTERS = {'plan', 'proposal', 'side'}
DIRECT_STARTERS = set(CHAT_JOBS.values())
LOG_ARTIFACT_KINDS = {'run_command', 'run_check', 'read_file'}


def is_log_artifact(artifact):
    return ((artifact.get('meta') or {}).get('kind') in LOG_ARTIFACT_KINDS
            or (artifact.get('name') or '').lower().endswith('.log'))


def format_clock(iso_text):
    try:
        return datetime.fromisoformat(iso_text).astimezone().strftime('%H:%M')
    except (ValueError, TypeError, OverflowError, OSError):
        return ''


def _snippet(text, limit=20):
    first = next((' '.join(line.split()) for line in text.splitlines() if line.strip()), '')
    return first if len(first) <= limit else first[:limit-1] + '…'


def group_rounds(state):
    prompts, requirements, replies, assigned, parents = {}, {}, {}, {}, {}
    for event in state.get('events', ()):
        meta = event.get('meta') or {}
        job = meta.get('job')
        if event['kind'] == 'message' and event['actor'] == 'user' and not meta.get('guide'):
            prompts[event['seq']] = event
        elif event['kind'] == 'requirements' and job:
            requirements[job] = meta
            for entry in meta.get('assigned', ()):
                assigned[entry['job']] = job
        elif event['kind'] == 'verification' and job and meta.get('parent'):
            parents.setdefault(job, meta['parent'])  # 同一个验证可被复用，保留首次派发者。
        if job and meta.get('reply_to'):
            replies[job] = meta['reply_to']

    def prompt_index(direct):
        entries = sorted((e.get('at') or '', seq) for seq, e in prompts.items()
                         if bool(e.get('meta', {}).get('direct')) == direct)
        return [t for t, _ in entries], [seq for _, seq in entries]

    prompt_indexes = {direct: prompt_index(direct) for direct in (False, True)}
    rounds, by_job, workflows = [], {}, []
    for task in state.get('tasks', ()):
        ident, kind = task['id'], task['kind']
        direct = kind in DIRECT_STARTERS
        group = None
        if kind not in WORKFLOW_STARTERS and not direct:
            group = by_job.get(assigned.get(ident)) or by_job.get(parents.get(ident))
            if group is None and workflows:
                basis = task.get('basis') or {}
                group = next((r for r in reversed(workflows) if basis and
                              all(v in r['basis_values'].get(k, ()) for k, v in basis.items())), workflows[-1])
        if group is None:
            meta = requirements.get(ident, {})
            source = next((prompts[seq] for seq in reversed(meta.get('source_messages', ())) if seq in prompts),
                          prompts.get(replies.get(ident)))
            if not source:
                dates, seqs = prompt_indexes[direct]
                end = bisect_right(dates, task.get('at') or '')
                source = prompts[seqs[end-1]] if end else {}
            summary = _snippet(source.get('body', ''))
            if meta.get('followup'):
                summary = '目标续推：' + _snippet(meta['followup'], 18)
            group = dict(key=ident, index=len(rounds)+1, summary=summary, clock=format_clock(task.get('at')),
                         tasks=[], core_artifacts=[], log_artifacts=[], basis_values={}, is_direct=direct)
            for k, v in (meta.get('versions') or {}).items():
                group['basis_values'][k] = {v}
            rounds.append(group)
            if not direct:
                workflows.append(group)
        group['tasks'].append(task)
        for k, v in (task.get('basis') or {}).items():
            group['basis_values'].setdefault(k, set()).add(v)
        by_job[ident] = group

    other = dict(key='__unmapped__', index=None, summary='', clock='', tasks=[], core_artifacts=[], log_artifacts=[])
    for artifact in state.get('artifacts', ()):
        group = by_job.get(artifact.get('job'), other)
        group['log_artifacts' if is_log_artifact(artifact) else 'core_artifacts'].append(artifact)
    if other['core_artifacts'] or other['log_artifacts']:
        rounds.append(other)
    for group in rounds:
        statuses = [task['status'] for task in group['tasks']]
        group['has_active'] = any(s in ACTIVE_STATUSES for s in statuses)
        group['all_obsolete'] = bool(statuses) and all(s == 'obsolete' for s in statuses)
    return rounds


def select_current_rounds(rounds):
    actual = [r for r in rounds if r['index'] is not None]
    if not actual:
        return rounds
    primary = next((r for r in reversed(actual) if not r['all_obsolete']), actual[-1])
    return [r for r in reversed(actual) if r is primary or r['has_active']]


def _join(*parts):
    return ' · '.join(str(p) for p in parts if p)


def _row(row_type, text, *, ident=None, toggle=None, tooltip=None, expanded=False):
    return dict(row_type=row_type, text=text, id=ident, toggle=toggle, tooltip=tooltip or text, expanded=expanded)


def _header(group, count, opened, *, toggle=True):
    title = f"第 {group['index']} 轮" if group['index'] is not None else '其他成果'
    prefix = ('▾ ' if opened else '▸ ') if toggle else ''
    return _row('round_header', prefix + _join(title, group['clock'], group['summary']) + f'（{count}）',
                toggle=('round', group['key']) if toggle else None, expanded=opened)


def _badge(groups, scope):
    if scope == 'all':
        n = sum(r['index'] is not None for r in groups)
        return f'共 {n} 轮' if n else ''
    return f"第 {groups[0]['index']} 轮" if groups and groups[0]['index'] is not None else ''


def build_task_rows(state, *, scope='current', expanded_rounds=None, rounds=None):
    rounds = group_rounds(state) if rounds is None else rounds
    current = select_current_rounds(rounds)
    groups = [r for r in (reversed(rounds) if scope == 'all' else current) if r['tasks']]
    rows = []
    for r in groups:
        tasks = [t for t in r['tasks'] if scope == 'all' or t['status'] != 'obsolete']
        if not tasks:
            continue
        opened = scope == 'current' or (expanded_rounds or {}).get(
            ('tasks', r['key']), r in current)
        if scope == 'all' or len(groups) > 1:
            rows.append(_header(r, f'{len(tasks)} 项', opened, toggle=scope == 'all'))
        if opened:
            for task in reversed(tasks):
                status = STATUSES.get(task['status'], task['status'])
                effort = task.get('effort')
                subtitle = _join(status, format_clock(task.get('at')), task.get('model'), LEVEL_NAMES.get(effort, effort))
                rows.append(_row('task', task['title']+'\n'+subtitle, ident=task['id']))
    return rows or [_row('empty', '暂无任务')], _badge(groups, scope)


def build_artifact_rows(state, *, scope='current', expanded_rounds=None, expanded_logs=None, rounds=None):
    rounds = group_rounds(state) if rounds is None else rounds
    current = select_current_rounds(rounds)
    all_groups = [r for r in reversed(rounds) if r['core_artifacts'] or r['log_artifacts']]
    all_groups.sort(key=lambda r: r['index'] is None)
    groups = all_groups if scope == 'all' else [r for r in current if r['core_artifacts'] or r['log_artifacts']]
    rows = []
    for r in groups:
        core, logs = r['core_artifacts'], r['log_artifacts']
        if not (core or logs):
            continue
        opened = scope == 'current' or (expanded_rounds or {}).get(
            ('artifacts', r['key']), r['has_active'] or r is all_groups[0])
        if scope == 'all' or len(groups) > 1:
            counts = _join(f'{len(core)} 份成果' if core else '', f'{len(logs)} 条日志' if logs else '')
            rows.append(_header(r, counts, opened, toggle=scope == 'all'))
        if not opened:
            continue
        for a in reversed(core):
            number = f"第 {r['index']} 轮" if r['index'] is not None else '其他成果'
            rows.append(_row('artifact', a['name']+'\n'+_join(format_clock(a.get('at')), number, r['summary']), ident=a['id']))
        if not logs:
            continue
        show = r['key'] in (expanded_logs or ())
        rows.append(_row('log_toggle', ('▾ ' if show else '▸ ') + f'命令与检查日志（{len(logs)} 项）',
                         toggle=('logs', r['key']), expanded=show))
        if show:
            for a in reversed(logs):
                meta = a.get('meta') or {}
                command = meta.get('command') or ' '.join(map(str, meta.get('argv') or ())) or meta.get('folder') or ''
                status = f"退出码 {meta['exit_code']}" if meta.get('exit_code') is not None else ''
                clock = format_clock(a.get('at'))
                rows.append(_row('artifact', a['name']+'\n'+_join(clock, _snippet(command, 28), status), ident=a['id'],
                                 tooltip=a['name']+'\n'+_join(clock, command, status)))
    return rows or [_row('empty', '暂无成果')], _badge(groups if scope == 'all' else current, scope)
