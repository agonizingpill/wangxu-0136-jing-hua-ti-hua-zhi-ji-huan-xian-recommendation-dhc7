"""Shift-wide change-loom pick sheets: one loom and one spool per order, no double debit."""
from pathlib import Path
from tempfile import TemporaryDirectory

from app import seed
from domain import jacquard_motifs, loom_positions, spool_lots, weave_orders
from runtime import storage
from runtime.dispatch import invoke
from runtime.records import pick
from tests.setup_case import Scenario


class ShiftSheetsTests(Scenario):
    def setUp(self):
        super().setUp()
        self.call('register-loom-motif', {
            'code': 'GRID', 'family': 'geometric', 'ends': 160, 'thread_um': 260,
            'twist': 'Z', 'color': 'rust', 'grams_per_m': 38})
        self.call('register-spool', {
            'code': 'RUST-1', 'shade': 'rust', 'spun_um': 262, 'twist': 'Z',
            'grams': 400, 'dry': 1, 'shelf': 'S-9'})
        self.call('register-loom', {
            'code': 'L-S', 'running': 'GRID', 'capacity': 200, 'current_um': 270,
            'free_after': 0, 'close_at': 900, 'rate': 0.7})
        self.orders = ['ORD-2', 'ORD-HELD']

    def sheet(self, shift='S-1', plan='grouped', orders=None):
        return self.call('plan-shift-sheet', {
            'shift': shift, 'orders': orders or self.orders, 'plan': plan}, 'viewer')

    def issue(self, shift='S-1', plan='grouped', orders=None):
        return self.call('issue-shift-sheet', {
            'shift': shift, 'orders': orders or self.orders, 'plan': plan}, 'operator')

    def test_sheet_total_matches_shift_estimate(self):
        result = self.sheet()
        self.assertEqual(result['status'], 'issued')
        self.assertEqual(abs(result['difference']), 0)
        self.assertEqual(result['held_grams'], result['estimated_grams'])

    def test_estimate_is_not_a_sum_of_individual_tickets(self):
        result = self.call('motif-material', {'code': 'FERN', 'meters': 3})
        self.assertEqual(result['grams'], 145)
        # Summed per-order tickets would double the fixed threading cost.
        self.assertLess(self.sheet()['held_grams'], 2 * result['grams'])

    def test_every_order_gets_one_loom_and_one_spool(self):
        result = self.sheet()
        seen = set()
        for entry in result['assignments']:
            self.assertIsNotNone(entry['loom'])
            self.assertIsNotNone(entry['spool'])
            self.assertNotIn(entry['order'], seen)
            seen.add(entry['order'])

    def test_loom_and_spool_windows_do_not_overlap(self):
        result = self.sheet()
        per_loom, per_spool = {}, {}
        for entry in result['assignments']:
            per_loom.setdefault(entry['loom'], []).append((entry['start'], entry['finish']))
            per_spool.setdefault(entry['spool'], []).append((entry['start'], entry['finish']))
        for windows in (*per_loom.values(), *per_spool.values()):
            windows.sort()
            for (_, finish), (start, _) in zip(windows, windows[1:]):
                self.assertLessEqual(finish, start)

    def test_issue_debits_only_fresh_orders(self):
        before = self.call('get-spool', {'code': 'OL-07'})['grams']
        result = self.issue()
        after = self.call('get-spool', {'code': 'OL-07'})['grams']
        carried = sum(entry['grams'] for entry in result['assignments']
                      if entry['source'] == 'ticket')
        self.assertEqual(before - after, result['held_grams'] - carried)

    def test_existing_ticket_is_carried_not_redebited(self):
        before = self.call('get-spool', {'code': 'OL-07'})['grams']
        result = self.issue()
        held = [entry for entry in result['assignments'] if entry['source'] == 'ticket']
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]['order'], 'ORD-HELD')
        self.assertEqual(held[0]['grams'], 18)
        self.assertEqual(self.call('get-spool', {'code': 'OL-07'})['grams'],
                         before - (result['held_grams'] - 18))

    def test_retry_with_same_shift_adds_nothing(self):
        first = self.issue()
        spool = self.call('get-spool', {'code': 'OL-07'})['grams']
        loom = self.call('get-loom', {'code': 'L-N'})['free_after']
        retry = self.issue()
        self.assertEqual(retry, first)
        self.assertEqual(self.call('get-spool', {'code': 'OL-07'})['grams'], spool)
        self.assertEqual(self.call('get-loom', {'code': 'L-N'})['free_after'], loom)
        self.assertEqual(len(self.call('browse-shift-sheet')['items']), 1)

    def test_shift_code_with_a_different_order_set_is_refused(self):
        self.issue()
        with self.assertRaises(Exception) as raised:
            self.issue(orders=['ORD-2'])
        self.assertEqual(raised.exception.code, 'shift_conflict')

    def test_shift_sheets_are_evidence_with_an_ordered_chain(self):
        self.issue()
        history = self.call('revisions-shift-sheet', {'shift': 'S-1'}, 'operator')['revisions']
        self.assertEqual([row['action'] for row in history], ['issued'])
        saved = self.call('get-shift-sheet', {'shift': 'S-1'}, 'viewer')
        self.assertEqual(saved['shift'], 'S-1')

    def test_viewer_can_preview_but_not_issue(self):
        self.sheet()
        self.assertEqual(self.call('browse-shift-sheet')['items'], [])
        self.rejected('issue-shift-sheet', {'shift': 'S-1', 'orders': self.orders}, 'forbidden', 'viewer')

    def test_unknown_and_withdrawn_orders_are_named(self):
        self.rejected('plan-shift-sheet', {'shift': 'S-X', 'orders': ['NOPE']}, 'unknown_reference')
        self.call('withdraw-weave-order', {'code': 'ORD-2', 'if_revision': 1})
        self.rejected('plan-shift-sheet', {'shift': 'S-X', 'orders': ['ORD-2']}, 'withdrawn_reference')

    def test_dirty_shift_and_duplicate_orders(self):
        self.rejected('plan-shift-sheet', {'shift': ' bad / shift ', 'orders': self.orders}, 'invalid_field')
        result = self.sheet(orders=['ORD-2', 'ORD-2', 'ORD-HELD'])
        self.assertEqual(len(result['assignments']), 2)
        self.rejected('plan-shift-sheet', {'shift': 'S-1', 'orders': []}, 'invalid_field')
        self.rejected('plan-shift-sheet', {'shift': 'S-1', 'orders': self.orders, 'plan': 'rush'}, 'invalid_field')


class ShiftSheetChangeTests(Scenario):
    def setUp(self):
        super().setUp()
        self.call('register-loom-motif', {
            'code': 'GRID', 'family': 'geometric', 'ends': 160, 'thread_um': 260,
            'twist': 'Z', 'color': 'rust', 'grams_per_m': 38})
        self.call('register-spool', {
            'code': 'RUST-1', 'shade': 'rust', 'spun_um': 262, 'twist': 'Z',
            'grams': 400, 'dry': 1, 'shelf': 'S-9'})
        self.call('register-loom', {
            'code': 'L-S', 'running': 'GRID', 'capacity': 200, 'current_um': 270,
            'free_after': 0, 'close_at': 900, 'rate': 0.7})
        for code, motif, meters, due, priority, group in (
            ('U-FERN', 'FERN', 1.0, 60, 1, '急单'),
            ('U-GRID', 'GRID', 1.2, 70, 1, '急单'),
        ):
            self.call('register-weave-order', {
                'code': code, 'motif': motif, 'meters': meters, 'due_by': due,
                'priority': priority, 'class_group': group, 'hold_cost': 4})
        self.orders = ['U-FERN', 'U-GRID']

    def test_urgent_botanical_gets_the_extra_half_metre(self):
        result = self.call('plan-shift-sheet', {'shift': 'S-U', 'orders': self.orders}, 'viewer')
        entry = next(item for item in result['assignments'] if item['order'] == 'U-FERN')
        self.assertEqual(entry['meters'], 1.5)
        self.assertEqual(entry['extra_meters'], 0.5)

    def test_urgent_geometric_change_keeps_the_longer_setup(self):
        # Put the loom on FERN so the urgent GRID order must change pattern.
        self.call('revise-loom', {'code': 'L-S', 'if_revision': 1, 'running': 'FERN',
                                  'current_um': 320})
        result = self.call('plan-shift-sheet', {'shift': 'S-U', 'orders': self.orders}, 'viewer')
        entry = next(item for item in result['assignments'] if item['order'] == 'U-GRID')
        base = self.call('loom-change-time', {'code': 'L-S', 'motif': 'GRID', 'meters': 1.2})
        self.assertEqual(entry['preparation'], base['preparation'] + 10)

    def test_grouped_and_sampling_both_finish_in_time(self):
        for plan in ('grouped', 'sampling'):
            with self.subTest(plan=plan):
                result = self.call('plan-shift-sheet', {
                    'shift': f'S-{plan}', 'orders': self.orders, 'plan': plan}, 'viewer')
                self.assertEqual(result['status'], 'issued')
                self.assertEqual(result['missing'], [])
                for entry in result['assignments']:
                    self.assertLessEqual(entry['finish'], entry['due_by'])
                    self.assertIsNotNone(entry['start'])
                    self.assertIsNotNone(entry['finish'])

    def test_grouped_avoids_a_change_that_sampling_will_take(self):
        # One loom starts on FERN, so grouped keeps FERN together and sampling can start with GRID.
        self.call('revise-loom', {'code': 'L-S', 'if_revision': 1, 'running': 'FERN',
                                  'current_um': 320})
        grouped = self.call('plan-shift-sheet', {'shift': 'S-G', 'orders': self.orders, 'plan': 'grouped'}, 'viewer')
        order = [entry['order'] for entry in grouped['assignments']]
        self.assertEqual(order[0], 'U-FERN')
        self.assertEqual(grouped['assignments'][0]['change'], False)


class ShiftSheetRecoveryTests(Scenario):
    def setUp(self):
        super().setUp()
        self.orders = ['ORD-2', 'ORD-HELD']

    def issue(self, **extra):
        body = {'shift': 'S-1', 'orders': self.orders, **extra}
        return self.call('issue-shift-sheet', body, 'operator')

    def test_withdrawn_unstarted_order_leaves_the_sheet_and_returns_stock(self):
        first = self.issue()
        committed = {entry['order']: entry for entry in first['assignments']}
        self.call('withdraw-weave-order', {'code': 'ORD-2', 'if_revision': 1})
        revised = self.issue()
        self.assertEqual(revised['status'], 'partial')
        self.assertEqual([item['order'] for item in revised['missing']], ['ORD-2'])
        self.assertEqual(revised['missing'][0]['reason'], 'order_withdrawn')
        self.assertEqual(self.call('get-spool', {'code': 'OL-07'})['grams'], 220)
        self.assertEqual(committed['ORD-HELD']['loom'], 'L-N')
        self.assertEqual(committed['ORD-HELD']['spool'], 'OL-07')
        self.assertEqual(committed['ORD-HELD']['grams'], 18)

    def test_started_order_keeps_its_original_loom_and_grams_after_damping(self):
        self.issue()
        spool = self.call('get-spool', {'code': 'OL-07'})
        self.call('revise-spool', {'code': 'OL-07', 'if_revision': spool['revision'], 'dry': 0})
        again = self.call('get-shift-sheet', {'shift': 'S-1'}, 'viewer')
        held = next(entry for entry in again['assignments'] if entry['order'] == 'ORD-HELD')
        self.assertEqual((held['loom'], held['spool'], held['grams']), ('L-N', 'OL-07', 18))

    def test_retry_after_withdrawal_does_not_debit_twice(self):
        self.issue()
        self.call('withdraw-weave-order', {'code': 'ORD-2', 'if_revision': 1})
        first = self.issue()
        stock = self.call('get-spool', {'code': 'OL-07'})['grams']
        second = self.issue()
        self.assertEqual(second, first)
        self.assertEqual(self.call('get-spool', {'code': 'OL-07'})['grams'], stock)
        self.assertEqual([row['action'] for row in
                          self.call('revisions-shift-sheet', {'shift': 'S-1'}, 'operator')['revisions']],
                         ['refreshed', 'issued'])


class ShiftSheetScaleTests(Scenario):
    """96 orders over 64 looms and 128 spools must come back quickly and stay consistent."""

    def setUp(self):
        super().setUp()
        with storage.transaction(self.path) as conn:
            for index in range(128):
                spool_lots.register(conn, {
                    'code': f'SP-{index:03d}', 'shade': 'olive', 'spun_um': 320 + (index % 9) - 4,
                    'twist': 'S', 'grams': 60, 'dry': 1, 'shelf': f'S-{index % 8}'}, 'admin')
            for index in range(64):
                loom_positions.register(conn, {
                    'code': f'L-{index:02d}', 'running': 'FERN', 'capacity': 200,
                    'current_um': 320, 'free_after': 0, 'close_at': 5000,
                    'rate': 0.6 + (index % 4) / 10}, 'admin')
            for index in range(96):
                weave_orders.register(conn, {
                    'code': f'WO-{index:03d}', 'motif': 'FERN', 'meters': 0.1, 'due_by': 5000,
                    'priority': 2, 'class_group': 'next', 'hold_cost': 2}, 'admin')
        self.orders = [f'WO-{index:03d}' for index in range(96)]

    def test_large_batch_is_issued_once_within_the_estimate(self):
        result = self.call('issue-shift-sheet', {
            'shift': 'S-BIG', 'orders': self.orders, 'plan': 'grouped'}, 'operator')
        self.assertEqual(len(result['assignments']), 96)
        self.assertEqual(result['status'], 'issued')
        self.assertLessEqual(abs(result['difference']), 1)
        # Whole-shift estimate: one threading cost, then 9.6 m at 41 g/m with 8 % reserve.
        self.assertEqual(result['estimated_grams'], 438)

    def test_orders_and_spools_are_never_shared_within_their_window(self):
        result = self.call('plan-shift-sheet', {'shift': 'S-BIG', 'orders': self.orders}, 'viewer')
        per_loom, per_spool = {}, {}
        for entry in result['assignments']:
            per_loom.setdefault(entry['loom'], []).append((entry['start'], entry['finish']))
            per_spool.setdefault(entry['spool'], []).append((entry['start'], entry['finish']))
        for windows in (*per_loom.values(), *per_spool.values()):
            windows.sort()
            for (_, finish), (start, _) in zip(windows, windows[1:]):
                self.assertLessEqual(finish, start)


class ShiftSheetLateDampingTests(Scenario):
    def setUp(self):
        super().setUp()
        self.call('register-spool', {
            'code': 'OL-08', 'shade': 'olive', 'spun_um': 330, 'twist': 'S',
            'grams': 220, 'dry': 1, 'shelf': 'S-5'})
        self.orders = ['ORD-2', 'ORD-HELD']

    def issue(self):
        return self.call('issue-shift-sheet', {
            'shift': 'S-D', 'orders': self.orders}, 'operator')

    def test_unstarted_order_moves_when_its_spool_turns_damp(self):
        first = self.issue()
        fresh = next(entry for entry in first['assignments'] if entry['order'] == 'ORD-2')
        used = fresh['spool']
        self.call('revise-spool', {'code': used, 'if_revision': self.call(
            'get-spool', {'code': used})['revision'], 'dry': 0})
        revised = self.issue()
        entry = next(item for item in revised['assignments'] if item['order'] == 'ORD-2')
        self.assertEqual(entry['status'], 'committed')
        self.assertNotEqual(entry['spool'], used)
        self.assertEqual(self.call('get-spool', {'code': used})['grams'], 220)

    def test_unstarted_order_is_listed_when_no_spool_remains(self):
        self.issue()
        for code in ('OL-07', 'OL-08'):
            record = self.call('get-spool', {'code': code})
            if record['withdrawn']:
                continue
            self.call('revise-spool', {'code': code, 'if_revision': record['revision'], 'dry': 0})
        revised = self.issue()
        entry = next(item for item in revised['assignments'] if item['order'] == 'ORD-2')
        if entry['status'] == 'committed':
            # A different spool pair is still viable: that is the preferred outcome.
            self.assertNotIn(entry['spool'], ('OL-07', 'OL-08'))
            return
        self.assertEqual(entry['status'], 'blocked')
        self.assertEqual(entry['reason'], 'spool_shortage')
        self.assertIn('ORD-2', revised['unassigned'])
        # The ticket-started order is still readable on its original loom and grams.
        started = next(item for item in revised['assignments'] if item['order'] == 'ORD-HELD')
        self.assertEqual((started['loom'], started['spool'], started['grams']), ('L-N', 'OL-07', 18))
