"""按班次一次编排换线领料：读取工票、在机花样、机位与合用纱批，锁定整班用料。"""
import json
import math
import re

from runtime.errors import BusinessError
from runtime.records import active, expect, pick, read, require, rows

_SHIFT_CODE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,59}$')
_PLANS = {
    'grouped': 'grouped',
    'group': 'grouped',
    'fern-first': 'grouped',
    'motif-first': 'grouped',
    'motif_first': 'grouped',
    'change-saving': 'grouped',
    'sampling': 'sampling',
    'checker-first': 'sampling',
    'early-sample': 'sampling',
    'early-sampling': 'sampling',
}
# Two quoted shift rules: an urgent botanical run weaves half a metre extra, and an urgent
# geometric change needs a longer setup because the harness is re-threaded.
URGENT_EXTRA_METERS = 0.5
URGENT_GEOMETRIC_SETUP = 10
DEFAULT_RESERVE = 8
DEFAULT_TOLERANCE = 15
MAX_ORDERS = 512


def _plan_name(body):
    value = body.get('plan', 'grouped')
    if not isinstance(value, str) or value not in _PLANS:
        raise BusinessError('plan does not match the supported schedules', 400, code='invalid_field')
    return _PLANS[value]


def _first(body, names):
    for name in names:
        if name in body:
            return body[name]
    return None


def _order_codes(body):
    raw = _first(body, ('orders', 'order_codes', 'codes', 'order'))
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ORDERS:
        raise BusinessError('orders must be a non-empty list of order codes', 400, code='invalid_field')
    seen, codes = set(), []
    for value in raw:
        if not isinstance(value, str) or not _SHIFT_CODE.fullmatch(value):
            raise BusinessError('orders contains an invalid order code', 400, code='invalid_field')
        if value not in seen:
            seen.add(value)
            codes.append(value)
    return codes


def _request(body):
    expect(body, ('shift', 'shift_code', 'shift_id', 'orders', 'order_codes', 'codes', 'order',
                  'plan', 'reserve_percent', 'tolerance'))
    shift = _first(body, ('shift', 'shift_code', 'shift_id'))
    if not isinstance(shift, str) or not _SHIFT_CODE.fullmatch(shift):
        raise BusinessError('shift does not match code', 400, code='invalid_field')
    return {
        'shift': shift,
        'orders': _order_codes(body),
        'plan': _plan_name(body),
        'reserve': read(body, 'reserve_percent', 'real:0:25', default=DEFAULT_RESERVE),
        'tolerance': read(body, 'tolerance', 'int:1:150', default=DEFAULT_TOLERANCE),
    }


def _is_urgent(order):
    return order['priority'] == 1 or '急' in order['class_group']


def _preparation(running, current_um, motif, urgent):
    selector = 6 if running == motif['code'] else 19
    extra = URGENT_GEOMETRIC_SETUP if urgent and motif['family'] == 'geometric' else 0
    return selector + math.ceil(abs(current_um - motif['thread_um']) / 5) + extra


def _extra_meters(record, motif):
    return URGENT_EXTRA_METERS if _is_urgent(record) and motif['family'] == 'botanical' else 0.0


def _effective_order(record, motif):
    order = dict(record)
    order['_extra'] = _extra_meters(record, motif)
    order['_meters'] = record['meters'] + order['_extra']
    return order


def _order_entry(order, motif):
    return {
        'order': order['code'], 'motif': motif['code'], 'family': motif['family'],
        'meters': order['_meters'], 'recorded_meters': order['meters'], 'extra_meters': order['_extra'],
        'due_by': order['due_by'], 'priority': order['priority'], 'urgent': _is_urgent(order),
        'class_group': order['class_group'], 'order_revision': order['revision'],
        'hold_cost': order['hold_cost'], 'thread_um': motif['thread_um'],
    }


def _plan_key(entry, plan):
    if plan == 'grouped':
        family_rank = {'botanical': 0, 'geometric': 1, 'stripe': 2}.get(entry['family'], 3)
        return (family_rank, entry['motif'], 0 if entry['urgent'] else 1,
                entry['due_by'], entry['priority'], entry['order'])
    first = 0 if entry['urgent'] and entry['family'] == 'geometric' else (1 if entry['urgent'] else 2)
    return (first, entry['due_by'], entry['priority'], entry['motif'], entry['order'])


def _eligible(motif, spools, tolerance):
    choices = []
    for spool in spools:
        delta = abs(motif['thread_um'] - spool['spun_um'])
        if (spool['dry'] and spool['shade'] == motif['color'] and spool['twist'] == motif['twist']
                and delta <= tolerance):
            choices.append((delta, spool['code']))
    choices.sort(key=lambda item: (item[0], item[1]))
    return choices


def _blocked(entry, reason):
    entry.update({'status': 'blocked', 'reason': reason, 'source': 'sheet', 'loom': None,
                  'spool': None, 'grams': 0, 'start': None, 'finish': None,
                  'preparation': None, 'run': None})


def _schedule(pending, motif_by_code, looms, eligible, state, plan, reserve):
    """Assign each pending order one loom and one eligible spool; neither window may overlap."""
    pending.sort(key=lambda entry: _plan_key(entry, plan))
    loom_free, loom_running, loom_um = state['loom_free'], state['loom_running'], state['loom_um']
    spool_free, spool_left = state['spool_free'], state['spool_left']
    revision = {loom['code']: loom['revision'] for loom in looms}
    for entry in pending:
        motif = motif_by_code[entry['motif']]
        need = max(1, math.ceil(entry['meters'] * motif['grams_per_m'] * (1 + reserve / 100)))
        pair = eligible.get(entry['motif']) or ()
        if not pair:
            _blocked(entry, 'spool_shortage')
            continue
        options = [(delta, code) for delta, code in pair if spool_left.get(code, 0) >= need]
        if not options:
            _blocked(entry, 'spool_shortage')
            continue
        best = None
        for loom in looms:
            if loom['capacity'] < motif['ends']:
                continue
            code = loom['code']
            prep = _preparation(loom_running[code], loom_um[code], motif, entry['urgent'])
            run = math.ceil(entry['meters'] / loom['rate'])
            ready = loom_free[code]
            close_at = loom['close_at']
            due = entry['due_by']
            hold = entry['hold_cost']
            for delta, spool in options:
                spool_ready = spool_free[spool]
                start = ready if ready >= spool_ready else spool_ready
                finish = start + prep + run
                if finish > close_at or finish > due:
                    continue
                score = prep + delta / 5 + hold * finish / due
                if best is None or (score, finish) < best[0]:
                    best = ((score, finish, code, spool), code, spool, prep, run, start, finish, delta)
        if best is None:
            _blocked(entry, 'no_feasible_slot')
            continue
        _, loom_code, spool_code, prep, run, start, finish, delta = best
        entry.update({'status': 'committed', 'source': 'sheet', 'loom': loom_code, 'spool': spool_code,
                      'grams': 0, 'start': start, 'finish': finish, 'preparation': prep, 'run': run,
                      'change': loom_running[loom_code] != entry['motif'], 'delta_um': delta,
                      'loom_revision': revision[loom_code], 'spool_revision': None})
        loom_free[loom_code] = finish
        loom_running[loom_code] = entry['motif']
        loom_um[loom_code] = motif['thread_um']
        spool_free[spool_code] = finish
        spool_left[spool_code] = spool_left.get(spool_code, 0) - need


def _shift_estimate(committed, motif_by_code, reserve):
    groups = {}
    for entry in committed:
        groups[entry['motif']] = groups.get(entry['motif'], 0.0) + entry['meters']
    total, detail = 0, []
    for motif_code in sorted(groups):
        motif = motif_by_code[motif_code]
        meters = groups[motif_code]
        threading = math.ceil(motif['ends'] / 12)
        grams = math.ceil(threading + meters * motif['grams_per_m'] * (1 + reserve / 100))
        total += grams
        detail.append({'motif': motif_code, 'meters': meters, 'threading_grams': threading,
                       'grams': grams, 'motif_revision': motif['revision']})
    return total, detail


def _apportion(entries, target, reserve, spool_available):
    """Give each fresh order a ceiling share, then fit the whole-shift estimate.

    The per-order ceiling keeps one order from overdrawing its spool; the final total is
    trimmed or topped up to the shift-wide estimate so the pick sheet stays within 1 gram.
    """
    if not entries:
        return
    for entry in entries:
        exact = entry['meters'] * entry['_grams_per_m'] * (1 + reserve / 100)
        entry['grams'] = max(1, math.ceil(exact)) if target > 0 else 0
    total = sum(entry['grams'] for entry in entries)
    if total > target:
        # Trim the largest shares first down to one gram until the sheet matches the estimate.
        for entry in sorted(entries, key=lambda item: (-item['grams'], item['order'])):
            if total <= target:
                break
            take = min(total - target, entry['grams'] - 1)
            entry['grams'] -= take
            total -= take
    elif total < target:
        weights = [max(0.000001, entry['meters'] * entry['_grams_per_m']) for entry in entries]
        scale = sum(weights)
        extra = target - total
        bonus = [extra * weight / scale for weight in weights]
        for entry, share in zip(entries, bonus):
            entry['grams'] += int(math.floor(share))
        left = target - sum(entry['grams'] for entry in entries)
        ranking = sorted(range(len(entries)), key=lambda i: (-(bonus[i] - math.floor(bonus[i])), entries[i]['order']))
        for index in ranking[:max(0, left)]:
            entries[index]['grams'] += 1
    # A spool can only give what it holds; trim the heaviest consumers on an overdrawn spool.
    by_spool = {}
    for entry in entries:
        if entry.get('spool'):
            by_spool.setdefault(entry['spool'], []).append(entry)
    for spool, users in by_spool.items():
        available = spool_available.get(spool, 0)
        held = sum(entry['grams'] for entry in users)
        for entry in sorted(users, key=lambda item: (-item['grams'], item['order'])):
            if held <= available:
                break
            take = min(held - available, entry['grams'] - 1)
            entry['grams'] -= take
            held -= take
    # After capping, put any freed grams back on orders whose spool still has room.
    deficit = target - sum(entry['grams'] for entry in entries)
    if deficit <= 0:
        return
    room = {spool: spool_available.get(spool, 0) - sum(user['grams'] for user in users)
            for spool, users in by_spool.items()}
    for entry in sorted(entries, key=lambda item: item['order']):
        if deficit <= 0:
            break
        capacity = room.get(entry['spool'], 0) if entry.get('spool') else 0
        take = min(deficit, capacity)
        if take <= 0:
            continue
        entry['grams'] += take
        room[entry['spool']] = capacity - take
        deficit -= take


def _available(base_spool, refund):
    merged = dict(base_spool)
    for code, grams in refund.items():
        merged[code] = merged.get(code, 0) + grams
    return merged


def _state_from_bases(looms, spools, base_loom, base_spool, refund):
    state = {'loom_free': {}, 'loom_running': {}, 'loom_um': {}, 'spool_free': {}, 'spool_left': {}}
    for loom in looms:
        base = base_loom.get(loom['code']) or {}
        state['loom_free'][loom['code']] = base.get('free_after', loom['free_after'])
        state['loom_running'][loom['code']] = base.get('running', loom['running'])
        state['loom_um'][loom['code']] = base.get('current_um', loom['current_um'])
    for spool in spools:
        state['spool_free'][spool['code']] = 0
        state['spool_left'][spool['code']] = base_spool.get(spool['code'], spool['grams']) + refund.get(spool['code'], 0)
    return state


def _occupy(state, entry):
    if entry.get('loom'):
        state['loom_free'][entry['loom']] = max(state['loom_free'].get(entry['loom'], 0), entry['finish'])
    if entry.get('spool'):
        state['spool_free'][entry['spool']] = max(state['spool_free'].get(entry['spool'], 0), entry['finish'])


_ASSIGNMENT_FIELDS = ('order', 'motif', 'family', 'meters', 'extra_meters', 'due_by', 'priority',
                      'urgent', 'class_group', 'loom', 'spool', 'grams', 'start', 'finish',
                      'preparation', 'run', 'status', 'reason', 'source', 'change', 'delta_um',
                      'order_revision', 'spool_revision', 'loom_revision', 'ticket')


def _response(shift, request, revision, attempt, entries, estimate, detail):
    committed = [entry for entry in entries if entry['status'] == 'committed']
    missing = [entry for entry in entries if entry['status'] != 'committed']
    solid = sorted((entry for entry in committed if entry['start'] is not None),
                   key=lambda entry: (entry['start'], entry['loom'] or '', entry['order']))
    floating = sorted((entry for entry in committed if entry['start'] is None),
                      key=lambda entry: entry['order'])
    assignments = []
    for index, entry in enumerate(solid + floating + sorted(missing, key=lambda item: item['order'])):
        item = {key: entry.get(key) for key in _ASSIGNMENT_FIELDS}
        item['sequence'] = index
        assignments.append(item)
    held = sum(entry['grams'] for entry in committed)
    if not committed:
        status = 'shortage'
    elif missing:
        status = 'partial'
    else:
        status = 'issued'
    return {
        'shift': shift, 'plan': request['plan'], 'revision': revision, 'attempt': attempt,
        'status': status, 'complete': not missing, 'state': status,
        'reserve_percent': request['reserve'], 'tolerance': request['tolerance'],
        'estimated_grams': estimate, 'total_grams': held, 'held_grams': held,
        'difference': held - estimate,
        'assignments': assignments, 'orders': assignments, 'sheet': assignments,
        'missing': [{'order': entry['order'], 'reason': entry.get('reason') or 'order_withdrawn'}
                    for entry in missing],
        'unassigned': [entry['order'] for entry in missing],
        'motifs': detail,
    }


def _load(conn, shift):
    row = conn.execute('SELECT * FROM loom_shifts WHERE shift=?', (shift,)).fetchone()
    if row is None:
        raise BusinessError(f'Unknown loom_shifts reference {shift}', 404, code='unknown_reference')
    return dict(row)


def _stored_snapshot(conn, shift):
    row = conn.execute('SELECT snapshot FROM loom_shifts_revisions WHERE shift=? ORDER BY revision DESC LIMIT 1',
                       (shift,)).fetchone()
    return json.loads(row['snapshot'])


def _catalog(conn, codes, allow_withdrawn):
    motifs = {row['code']: row for row in active(conn, 'jacquard_motifs')}
    looms = active(conn, 'loom_positions')
    spools = active(conn, 'spool_lots')
    tickets = {row['order_code']: row for row in rows(
        conn, 'SELECT * FROM loom_tickets WHERE withdrawn=0 ORDER BY code')}
    orders = []
    for code in codes:
        record = pick(conn, 'weave_orders', code)
        if record is None:
            raise BusinessError(f'Unknown weave_orders reference {code}', 404, code='unknown_reference')
        if record['withdrawn'] and not allow_withdrawn:
            raise BusinessError(f'Withdrawn weave_orders reference {code}', code='withdrawn_reference')
        if record['motif'] not in motifs:
            raise BusinessError(f'Withdrawn jacquard_motifs reference {record["motif"]}',
                                code='withdrawn_reference')
        orders.append(record)
    return motifs, looms, spools, tickets, orders


def _ticket_entry(order, motif, ticket, loom_map, spool_map):
    entry = _order_entry(order, motif)
    entry.update({
        'status': 'committed', 'source': 'ticket', 'loom': ticket['loom'], 'spool': ticket['spool'],
        'grams': ticket['held_grams'], 'start': 0, 'finish': ticket['finish'],
        'preparation': None, 'run': None, 'change': None, 'ticket': ticket['code'],
        'loom_revision': loom_map[ticket['loom']]['revision'] if ticket['loom'] in loom_map else None,
        'spool_revision': spool_map[ticket['spool']]['revision'] if ticket['spool'] in spool_map else None,
    })
    return entry


def _bases(looms, spools):
    return ({loom['code']: {'free_after': loom['free_after'], 'running': loom['running'],
                            'current_um': loom['current_um']} for loom in looms},
            {spool['code']: spool['grams'] for spool in spools})


def _revise_stock(conn, looms, spools, base_loom, prior, entries, role):
    from domain import loom_positions, spool_lots
    prior_debit, new_debit = {}, {}
    for row in prior:
        if row['source'] == 'sheet' and row['status'] == 'committed' and row['held_grams']:
            prior_debit[row['spool']] = prior_debit.get(row['spool'], 0) + row['held_grams']
    for entry in entries:
        if entry['status'] == 'committed' and entry.get('source') == 'sheet' and entry.get('grams'):
            new_debit[entry['spool']] = new_debit.get(entry['spool'], 0) + entry['grams']
    for spool in spools:
        old, new = prior_debit.get(spool['code'], 0), new_debit.get(spool['code'], 0)
        if old == new:
            continue
        wanted = spool['grams'] + old - new
        if wanted < 0:
            raise BusinessError(f'Spool {spool["code"]} cannot cover the shift sheet', code='spool_shortage')
        spool_lots.revise(conn, {'code': spool['code'], 'if_revision': spool['revision'],
                                 'grams': wanted}, role)

    final, prior_finish = {}, {}
    for row in prior:
        if row['status'] == 'committed' and row.get('finish') is not None:
            prior_finish[row['loom']] = max(prior_finish.get(row['loom'], 0), row['finish'])
    for entry in entries:
        if entry['status'] != 'committed' or entry.get('loom') is None:
            continue
        item = final.setdefault(entry['loom'], {'finish': 0, 'motif': None})
        if (entry['finish'] or 0) >= item['finish']:
            item['finish'] = entry['finish'] or 0
            item['motif'] = entry['motif']
    motif_um = {row['code']: row['thread_um']
                for row in conn.execute('SELECT code, thread_um FROM jacquard_motifs')}
    for loom in looms:
        base = base_loom.get(loom['code']) or {'free_after': loom['free_after'],
                                               'running': loom['running'],
                                               'current_um': loom['current_um']}
        item = final.get(loom['code'])
        wanted_free = max(base['free_after'], item['finish'] if item else 0)
        # A later ticket may have pushed this loom's queue beyond our previous run.
        if loom['free_after'] > prior_finish.get(loom['code'], base['free_after']):
            wanted_free = max(wanted_free, loom['free_after'])
        wanted_running = item['motif'] if item and item['motif'] else base['running']
        wanted_um = motif_um.get(wanted_running, base['current_um'])
        if (wanted_free, wanted_running, wanted_um) == (loom['free_after'], loom['running'],
                                                        loom['current_um']):
            continue
        if wanted_free > loom['close_at']:
            continue
        loom_positions.revise(conn, {'code': loom['code'], 'if_revision': loom['revision'],
                                     'free_after': wanted_free, 'running': wanted_running,
                                     'current_um': wanted_um}, role)


def _store(conn, shift, request, revision, attempt, response, base_loom, base_spool, order_codes, role):
    action = 'issued' if revision == 1 else 'refreshed'
    values = (revision, response['state'], request['plan'], request['reserve'],
              request['tolerance'], response['estimated_grams'], response['held_grams'], attempt,
              json.dumps(order_codes, ensure_ascii=False), json.dumps(base_loom, sort_keys=True),
              json.dumps(base_spool, sort_keys=True))
    if revision == 1:
        conn.execute(
            '''INSERT INTO loom_shifts(shift, revision, state, plan, reserve_percent, tolerance,
                estimated_grams, held_grams, attempt, order_codes, base_loom, base_spool)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''', (shift, *values))
    else:
        conn.execute(
            '''UPDATE loom_shifts SET revision=?, state=?, plan=?, reserve_percent=?, tolerance=?,
                estimated_grams=?, held_grams=?, attempt=?, order_codes=?, base_loom=?, base_spool=?
                WHERE shift=?''', (*values, shift))
    for index, entry in enumerate(response['assignments']):
        conn.execute(
            '''INSERT INTO loom_shift_orders(shift, attempt, sequence, order_code, motif, loom, spool,
                held_grams, start, finish, preparation, run, status, reason, source, order_revision,
                spool_revision, loom_revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (shift, attempt, index, entry['order'], entry['motif'], entry.get('loom'),
             entry.get('spool'), entry.get('grams', 0), entry.get('start'), entry.get('finish'),
             entry.get('preparation'), entry.get('run'), entry['status'], entry.get('reason'),
             entry.get('source', 'sheet'), entry.get('order_revision', 1),
             entry.get('spool_revision'), entry.get('loom_revision')),
        )
    conn.execute(
        'INSERT INTO loom_shifts_revisions(shift, revision, actor_role, action, snapshot) VALUES (?,?,?,?,?)',
        (shift, revision, role, action, json.dumps(response, ensure_ascii=False, sort_keys=True)),
    )


def _rows_signature(records):
    fields = ('order_code', 'motif', 'loom', 'spool', 'held_grams', 'start', 'finish',
              'preparation', 'run', 'status', 'reason', 'source')
    return [tuple(row.get(field) for field in fields) for row in records]


def _assignments_signature(assignments):
    fields = ('order', 'motif', 'loom', 'spool', 'grams', 'start', 'finish',
              'preparation', 'run', 'status', 'reason', 'source')
    return [tuple(entry.get(field) for field in fields) for entry in assignments]


def _eligible_map(motifs, spools, tolerance, needed):
    return {code: _eligible(motifs[code], spools, tolerance) for code in needed if code in motifs}


def _issue_new(conn, request, role):
    shift = request['shift']
    motifs, looms, spools, tickets, orders = _catalog(conn, request['orders'], False)
    eligible = _eligible_map(motifs, spools, request['tolerance'],
                            {order['motif'] for order in orders})
    base_loom, base_spool = _bases(looms, spools)
    state = _state_from_bases(looms, spools, base_loom, base_spool, {})
    loom_map = {loom['code']: loom for loom in looms}
    spool_map = {spool['code']: spool for spool in spools}

    entries, pending = [], []
    for order in orders:
        motif = motifs[order['motif']]
        effective = _effective_order(order, motif)
        ticket = tickets.get(order['code'])
        if ticket is not None:
            entry = _ticket_entry(effective, motif, ticket, loom_map, spool_map)
            _occupy(state, entry)
        else:
            entry = _order_entry(effective, motif)
            pending.append(entry)
        entries.append(entry)
    # Ticket allocations that still hold stock and queue time go first; the rest are scheduled.
    _schedule(pending, motifs, looms, eligible, state, request['plan'], request['reserve'])

    committed = [entry for entry in entries if entry['status'] == 'committed']
    estimate, detail = _shift_estimate(committed, motifs, request['reserve'])
    ticket_grams = sum(entry['grams'] for entry in committed if entry.get('source') == 'ticket')
    fresh = [entry for entry in committed if entry.get('source') != 'ticket']
    for entry in fresh:
        entry['_grams_per_m'] = motifs[entry['motif']]['grams_per_m']
    _apportion(fresh, max(0, estimate - ticket_grams), request['reserve'], base_spool)
    response = _response(shift, request, 1, 1, entries, estimate, detail)
    _revise_stock(conn, looms, spools, base_loom, [], entries, role)
    _store(conn, shift, request, 1, 1, response, base_loom, base_spool, request['orders'], role)
    return response


def _refresh(conn, request, role):
    shift = request['shift']
    stored = _load(conn, shift)
    codes = json.loads(stored['order_codes'])
    if set(codes) != set(request['orders']):
        raise BusinessError('Shift code belongs to a different order set', code='shift_conflict')
    base_loom = json.loads(stored['base_loom'])
    saved_spool = json.loads(stored['base_spool'] or '{}')
    prior = [dict(row) for row in conn.execute(
        'SELECT * FROM loom_shift_orders WHERE shift=? AND attempt=? ORDER BY sequence',
        (shift, stored['attempt']))]
    prior_by_order = {row['order_code']: row for row in prior}
    snapshot = _stored_snapshot(conn, shift)

    motifs = {row['code']: row for row in active(conn, 'jacquard_motifs')}
    looms = active(conn, 'loom_positions')
    spools = active(conn, 'spool_lots')
    loom_map = {loom['code']: loom for loom in looms}
    spool_map = {spool['code']: spool for spool in spools}
    base_spool = {spool['code']: saved_spool.get(spool['code'], spool['grams']) for spool in spools}
    tickets = {row['order_code']: row for row in rows(
        conn, 'SELECT * FROM loom_tickets WHERE withdrawn=0 ORDER BY code')}
    records = []
    for code in codes:
        record = pick(conn, 'weave_orders', code)
        if record is not None:
            records.append(record)

    # Only a locked ticket proves an order was already started; those keep their original
    # loom, spool and grams even when the spool later turns damp. The rest are re-planned.
    refund, entries, pending = {}, [], []
    for order in records:
        motif = motifs.get(order['motif'])
        previous = prior_by_order.get(order['code'])
        if motif is None or order['withdrawn']:
            fake = motif or {'code': order['motif'], 'family': 'stripe', 'ends': 12,
                             'thread_um': 100, 'twist': 'S', 'color': '', 'grams_per_m': 1,
                             'revision': 1}
            entry = _order_entry(_effective_order(order, fake), fake)
            entry.update({'status': 'withdrawn', 'reason': 'order_withdrawn', 'source': 'sheet',
                          'loom': None, 'spool': None, 'grams': 0, 'start': None, 'finish': None,
                          'preparation': None, 'run': None})
            if previous and previous['source'] == 'sheet' and previous['status'] == 'committed':
                refund[previous['spool']] = refund.get(previous['spool'], 0) + previous['held_grams']
            entries.append(entry)
            continue
        effective = _effective_order(order, motif)
        ticket = tickets.get(order['code'])
        if ticket is not None:
            # A ticket issued after the sheet already debited its own grams; release the sheet's.
            if previous and previous['source'] == 'sheet' and previous['status'] == 'committed':
                refund[previous['spool']] = refund.get(previous['spool'], 0) + previous['held_grams']
            entries.append(_ticket_entry(effective, motif, ticket, loom_map, spool_map))
            continue
        if previous and previous['source'] == 'sheet' and previous['status'] == 'committed':
            refund[previous['spool']] = refund.get(previous['spool'], 0) + previous['held_grams']
        entry = _order_entry(effective, motif)
        entry['_grams_per_m'] = motif['grams_per_m']
        entries.append(entry)
        pending.append(entry)

    state = _state_from_bases(looms, spools, base_loom, base_spool, refund)
    for entry in entries:
        if entry.get('status') == 'committed':
            _occupy(state, entry)
            # Carried sheet grams are about to be debited again by this attempt.
            if entry.get('source') == 'sheet':
                state['spool_left'][entry['spool']] -= entry['grams']
    eligible = _eligible_map(motifs, spools, request['tolerance'],
                             {entry['motif'] for entry in pending})
    _schedule(pending, motifs, looms, eligible, state, stored['plan'], stored['reserve_percent'])

    committed = [entry for entry in entries if entry.get('status') == 'committed']
    estimate, detail = _shift_estimate(committed, motifs, stored['reserve_percent'])
    ticket_grams = sum(entry['grams'] for entry in committed if entry.get('source') == 'ticket')
    fixed_grams = sum(entry['grams'] for entry in committed if entry.get('source') == 'sheet')
    fresh = [entry for entry in pending if entry.get('status') == 'committed']
    available = _available(base_spool, refund)
    for entry in committed:
        if entry.get('source') == 'sheet' and entry not in fresh:
            available[entry['spool']] = available.get(entry['spool'], 0) - entry['grams']
    _apportion(fresh, max(0, estimate - ticket_grams - fixed_grams), stored['reserve_percent'], available)

    view = {'plan': stored['plan'], 'reserve': stored['reserve_percent'],
            'tolerance': stored['tolerance']}
    response = _response(shift, view, stored['revision'], stored['attempt'], entries, estimate, detail)
    if _assignments_signature(response['assignments']) == _rows_signature(prior):
        return snapshot
    attempt = stored['attempt'] + 1
    response.update({'revision': stored['revision'] + 1, 'attempt': attempt})
    _revise_stock(conn, looms, spools, base_loom, prior, entries, role)
    _store(conn, shift, view, stored['revision'] + 1, attempt, response, base_loom, base_spool, codes, role)
    return response


def plan(conn, body, role):
    """Preview a shift pick sheet without debiting yarn or occupying a loom."""
    request = _request(body)
    motifs, looms, spools, tickets, orders = _catalog(conn, request['orders'], False)
    eligible = _eligible_map(motifs, spools, request['tolerance'],
                             {order['motif'] for order in orders})
    base_loom, base_spool = _bases(looms, spools)
    state = _state_from_bases(looms, spools, base_loom, base_spool, {})
    loom_map = {loom['code']: loom for loom in looms}
    spool_map = {spool['code']: spool for spool in spools}
    entries, pending = [], []
    for order in orders:
        motif = motifs[order['motif']]
        effective = _effective_order(order, motif)
        ticket = tickets.get(order['code'])
        if ticket is not None:
            entry = _ticket_entry(effective, motif, ticket, loom_map, spool_map)
            _occupy(state, entry)
        else:
            entry = _order_entry(effective, motif)
            pending.append(entry)
        entries.append(entry)
    _schedule(pending, motifs, looms, eligible, state, request['plan'], request['reserve'])
    committed = [entry for entry in entries if entry['status'] == 'committed']
    estimate, detail = _shift_estimate(committed, motifs, request['reserve'])
    ticket_grams = sum(entry['grams'] for entry in committed if entry.get('source') == 'ticket')
    fresh = [entry for entry in committed if entry.get('source') != 'ticket']
    for entry in fresh:
        entry['_grams_per_m'] = motifs[entry['motif']]['grams_per_m']
    _apportion(fresh, max(0, estimate - ticket_grams), request['reserve'], base_spool)
    return _response(request['shift'], request, 0, 0, entries, estimate, detail)


def issue(conn, body, role):
    """Issue one shift pick sheet; the shift code is the idempotent key for a retry."""
    request = _request(body)
    if conn.execute('SELECT 1 FROM loom_shifts WHERE shift=?', (request['shift'],)).fetchone():
        return _refresh(conn, request, role)
    return _issue_new(conn, request, role)


def current(conn, body, role):
    shift = read(body, 'shift', 'code', default=None) or read(body, 'shift_code', 'code')
    _load(conn, shift)
    return _stored_snapshot(conn, shift)


def browse(conn, body, role):
    limit = read(body, 'limit', 'int:1:100', default=30)
    cursor = read(body, 'after', 'code', default=None)
    expect(body, ('limit', 'after'))
    where, values = [], []
    if cursor is not None:
        where.append('shift > ?')
        values.append(cursor)
    clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    records = rows(conn, f'SELECT shift, revision, state, plan, estimated_grams, held_grams, attempt, '
                         f'created_at FROM loom_shifts{clause} ORDER BY shift LIMIT ?',
                   (*values, limit + 1))
    return {'items': records[:limit], 'next': records[limit - 1]['shift'] if len(records) > limit else None}


def revisions(conn, body, role):
    shift = read(body, 'shift', 'code')
    _load(conn, shift)
    records = rows(conn, 'SELECT revision, actor_role, action, recorded_at, snapshot '
                         'FROM loom_shifts_revisions WHERE shift=? ORDER BY revision DESC', (shift,))
    for row in records:
        row['snapshot'] = json.loads(row['snapshot'])
    return {'shift': shift, 'revisions': records}
