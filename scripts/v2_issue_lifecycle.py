"""GitLab lifecycle for V2; use V1's configurable status names.

No label mutations on dry runs or local-only trials. Compare the authorized
issue before writing, preserve unrelated labels, never overwrite remote work.
"""
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from opencode_pipeline import statuses
from opencode_pipeline.v2_real_publish import GitLab, issue_snapshot, project_path

PagedRows = Callable[[GitLab, str, dict[str, Any]], Iterable[dict[str, Any]]]


def labels(cfg: dict[str, Any]) -> statuses.StatusLabels:
    return cast(statuses.StatusLabels, cfg.get('statuses', statuses.LABELS))


def transition(api: GitLab, cfg: dict[str, Any], iid: int, snapshot: dict[str, Any], source: str, destination: str) -> dict[str, Any]:
    path = project_path(cfg['tasks']) + '/issues/' + str(iid)
    if issue_snapshot(api, cfg['tasks'], iid, cfg['authors']) != snapshot:
        raise ValueError('issue-changed-before-status-transition')
    fresh = api.request(path)
    if fresh.get('updated_at') != snapshot['updated_at'] or fresh.get('state') != 'opened' or [x for x in fresh.get('labels', []) if labels(cfg).is_status(x)] != [source]:
        raise ValueError('issue-status-changed')
    if source != destination:
        api.request(path, {'add_labels': destination, 'remove_labels': source}, method='PUT')
    after = issue_snapshot(api, cfg['tasks'], iid, cfg['authors'])
    row = api.request(path)
    if ([x for x in row.get('labels', []) if labels(cfg).is_status(x)] != [destination]
            or row.get('updated_at') != after['updated_at'] or any(after[k] != snapshot[k] for k in ('author','title','description'))):
        raise ValueError('issue-status-transition-uncertain')
    return after


def old_enough(row: dict[str, Any], cutoff: datetime) -> bool:
    try:
        stamp = datetime.fromisoformat(row['updated_at'].replace('Z', '+00:00'))
        return stamp.tzinfo is not None and stamp < cutoff
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def recover(api: GitLab, cfg: dict[str, Any], paged_rows: PagedRows, select_issue: Callable[..., tuple[str, str, str]], *, minutes: int = 120, exclude: int | None = None) -> list[int]:
    """V1's orphan policy: expired in-progress -> error, never loop in TODO.

    Shared Actions concurrency serializes runs. Only this configured set of
    projects/authors is touched; explicit resume is excluded from recovery.
    """
    st = labels(cfg)
    cutoff = datetime.now(UTC) - timedelta(minutes=minutes)
    path = project_path(cfg['tasks']) + '/issues'
    recovered = []
    for row in paged_rows(api, path, {'state':'opened','labels':st.in_progress,'updated_before':cutoff.isoformat()}):
        iid = cast(int, row.get('iid'))
        if iid == exclude or not old_enough(row, cutoff):
            continue
        try:
            fresh = api.request(path + '/' + str(iid))
            if not old_enough(fresh, cutoff):
                continue
            select_issue(fresh, cfg, iid, resume=True)
            snap = issue_snapshot(api, cfg['tasks'], iid, cfg['authors'])
            transition(api, cfg, iid, snap, st.in_progress, st.error)
            recovered.append(iid)
            api.request(path + '/' + str(iid) + '/notes', {'body':'OpenCode V2 : exécution précédente interrompue. Reprise possible en indiquant le numéro de cette issue.'})
        except Exception:
            continue
    return recovered


RATE_MARKER = '<!-- opencode-v2-rate-limit -->'


def token_user(api: GitLab, cfg: dict[str, Any]) -> str:
    if '_token_user' not in cfg:
        try:
            row = api.request('user')
            cfg['_token_user'] = str(row.get('username','')).lower()
        except Exception:
            cfg['_token_user'] = ''
    return cast(str, cfg['_token_user'])


def history(api: GitLab, cfg: dict[str, Any], iid: int, paged_rows: PagedRows) -> list[dict[str, Any]]:
    path=project_path(cfg['tasks'])+'/issues/'+str(iid)
    return list(paged_rows(api,path+'/notes',{'sort':'asc','order_by':'created_at','per_page':10}))


def provenance(api: GitLab, cfg: dict[str, Any], iid: int, paged_rows: PagedRows, notes: list[dict[str, Any]]) -> None:
    """Reuse V1's exact provenance logic, including the token's own label changes."""
    from opencode_pipeline.issue_trust import parse_allowlist, provenance_problem
    if not cfg.get('provenance',True):
        return
    path=project_path(cfg['tasks'])+'/issues/'+str(iid)
    events=list(paged_rows(api,path+'/resource_label_events',{}))
    # V1's helper reads the process-level TODO label. Normalize only this
    # configured label in the history passed to that pure helper.
    events=[ev | {'label':(ev.get('label') or {}) | {'name':statuses.TODO}}
            if (ev.get('label') or {}).get('name')==labels(cfg).todo else ev for ev in events]
    names,ids=parse_allowlist(cfg['authors'])
    me=token_user(api,cfg)
    if me:
        names=names | {me}
    if provenance_problem(events,notes,names,ids):
        raise ValueError('issue-provenance-rejected')


def recent_rate_limits(api: GitLab, cfg: dict[str, Any], notes: list[dict[str, Any]], *, now: datetime | None = None) -> list[datetime]:
    from opencode_pipeline.rate_limit import WINDOW_SEC
    me=token_user(api,cfg)
    now=now or datetime.now(UTC)
    stamps=[]
    for note in notes:
        if not me or note.get('system') or (note.get('author') or {}).get('username','').lower()!=me or not str(note.get('body','')).startswith(RATE_MARKER+'\n'):
            continue
        try:
            stamp=datetime.fromisoformat(note['created_at'].replace('Z','+00:00'))
            if stamp.tzinfo is not None and 0 <= (now-stamp).total_seconds() <= WINDOW_SEC:
                stamps.append(stamp)
        except (TypeError,ValueError,KeyError,AttributeError):
            continue
    return sorted(stamps)


def cooldown(api: GitLab, cfg: dict[str, Any], notes: list[dict[str, Any]]) -> bool:
    stamps=recent_rate_limits(api,cfg,notes)
    return bool(stamps and (datetime.now(UTC)-stamps[-1]).total_seconds()<cfg.get('backoff_seconds',600))
