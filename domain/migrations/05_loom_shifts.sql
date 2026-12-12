-- Shift-wide change-loom pick sheets and their immutable allocation attempts.
CREATE TABLE loom_shifts (
    shift TEXT PRIMARY KEY NOT NULL
        CHECK (length(shift) BETWEEN 1 AND 60),
    revision INTEGER NOT NULL DEFAULT 1
        CHECK (revision >= 1),
    state TEXT NOT NULL DEFAULT 'issued'
        CHECK (state IN ('issued', 'partial')),
    plan TEXT NOT NULL
        CHECK (length(plan) BETWEEN 1 AND 60),
    reserve_percent REAL NOT NULL
        CHECK (reserve_percent BETWEEN 0 AND 25),
    tolerance INTEGER NOT NULL DEFAULT 15
        CHECK (tolerance BETWEEN 1 AND 150),
    estimated_grams INTEGER NOT NULL
        CHECK (estimated_grams >= 0),
    held_grams INTEGER NOT NULL DEFAULT 0
        CHECK (held_grams >= 0),
    attempt INTEGER NOT NULL DEFAULT 1
        CHECK (attempt >= 1),
    order_codes TEXT NOT NULL DEFAULT '[]',
    base_loom TEXT NOT NULL DEFAULT '{}',
    base_spool TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE loom_shift_orders (
    shift TEXT NOT NULL
        REFERENCES loom_shifts(shift),
    attempt INTEGER NOT NULL CHECK (attempt >= 1),
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    order_code TEXT NOT NULL
        REFERENCES weave_orders(code),
    motif TEXT NOT NULL
        REFERENCES jacquard_motifs(code),
    loom TEXT REFERENCES loom_positions(code),
    spool TEXT REFERENCES spool_lots(code),
    held_grams INTEGER NOT NULL DEFAULT 0
        CHECK (held_grams >= 0),
    start INTEGER CHECK (start IS NULL OR start >= 0),
    finish INTEGER CHECK (finish IS NULL OR finish >= 0),
    preparation INTEGER CHECK (preparation IS NULL OR preparation >= 0),
    run INTEGER CHECK (run IS NULL OR run >= 0),
    status TEXT NOT NULL DEFAULT 'unassigned'
        CHECK (status IN ('committed', 'blocked', 'withdrawn')),
    reason TEXT,
    source TEXT NOT NULL DEFAULT 'sheet'
        CHECK (source IN ('sheet', 'ticket')),
    order_revision INTEGER NOT NULL DEFAULT 1,
    spool_revision INTEGER,
    loom_revision INTEGER,
    PRIMARY KEY (shift, attempt, order_code),
    UNIQUE (shift, attempt, sequence)
);
CREATE INDEX loom_shift_orders_lookup
    ON loom_shift_orders (shift, attempt, status, sequence);
CREATE TABLE loom_shifts_revisions (
    shift TEXT NOT NULL
        REFERENCES loom_shifts(shift),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    actor_role TEXT NOT NULL
        CHECK (actor_role IN ('admin','operator','viewer')),
    action TEXT NOT NULL
        CHECK (action IN ('issued', 'refreshed')),
    snapshot TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (shift, revision)
);
CREATE TRIGGER loom_shift_revision_increments
BEFORE UPDATE ON loom_shifts
FOR EACH ROW
WHEN NEW.revision <> OLD.revision + 1 OR NEW.shift <> OLD.shift
BEGIN
    SELECT RAISE(ABORT, 'invalid revision step');
END;
CREATE TRIGGER loom_shift_order_cannot_change
BEFORE UPDATE ON loom_shift_orders
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'issued shift allocations cannot be rewritten');
END;
CREATE TRIGGER loom_shift_order_cannot_disappear
BEFORE DELETE ON loom_shift_orders
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'issued shift allocations cannot be deleted');
END;
CREATE TRIGGER loom_shift_revision_evidence_cannot_change
BEFORE UPDATE ON loom_shifts_revisions
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'shift sheet evidence cannot be rewritten');
END;
CREATE TRIGGER loom_shift_revision_evidence_cannot_disappear
BEFORE DELETE ON loom_shifts_revisions
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'shift sheet evidence cannot be deleted');
END;
