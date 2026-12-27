"""One-time PostgreSQL repair for three repeated batches of empty teacher seeds."""


def ensure_unique_teacher_profiles(conn):
    """Caller owns the transaction. Never merge logins or change name-based references."""
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('idx_teachers_normalized_name_unique')")
    if cur.fetchone()[0] is not None:
        return
    cur.execute("LOCK TABLE teachers IN SHARE ROW EXCLUSIVE MODE")
    cur.execute("""
        SELECT array_agg(id ORDER BY id) FROM teachers WHERE TRIM(COALESCE(teacher_name,'')) <> ''
        GROUP BY LOWER(TRIM(teacher_name)) HAVING COUNT(*) > 1
    """)
    duplicates = sorted(row[0] for row in cur.fetchall())
    if duplicates:
        if duplicates != [[123,2537,2540,2543], [359,2538,2541,2544], [2536,2539,2542,2545]]:
            return
        # Only the verified seed IDs, and only if they still match their originals.
        # Changed rows, unknown duplicates or ID references require fresh review.
        cur.execute("""
            WITH targets(duplicate_id, kept_id) AS (VALUES
                (2537,123), (2538,359), (2539,2536),
                (2540,123), (2541,359), (2542,2536),
                (2543,123), (2544,359), (2545,2536)
            )
            SELECT t.id, k.id FROM targets x
            JOIN teachers t ON t.id = x.duplicate_id
            JOIN teachers k ON k.id = x.kept_id AND k.teacher_name = t.teacher_name
            WHERE t.username IS NULL AND t.password IS NULL AND t.password_hash IS NULL
              AND t.email IS NULL AND t.phone IS NULL AND t.notes IS NULL
              AND t.created_at IS NULL AND t.updated_at IS NULL
              AND t.hourly_rate = 30 AND t.active = 1 AND t.must_change_password = 0
              AND NOT EXISTS (SELECT 1 FROM teacher_work_reminders WHERE teacher_id = t.id)
              AND NOT EXISTS (SELECT 1 FROM admissions_orders WHERE teacher_id::text = t.id::text)
              AND NOT EXISTS (SELECT 1 FROM studio_enrollment_windows WHERE teacher_id::text = t.id::text)
              AND NOT EXISTS (SELECT 1 FROM admissions_coupons
                              WHERE teacher_ids ~ ('(^|[^0-9])' || t.id::text || '([^0-9]|$)'))
        """)
        pairs = cur.fetchall()
        if len(pairs) != 9:
            return
        cur.execute("""
            CREATE TABLE IF NOT EXISTS teacher_seed_archive (
                original_id BIGINT PRIMARY KEY, kept_id BIGINT NOT NULL,
                original_row JSONB NOT NULL, archived_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        for original, kept in pairs:
            cur.execute("""
                INSERT INTO teacher_seed_archive (original_id, kept_id, original_row)
                SELECT id, ?, to_jsonb(t) FROM teachers t WHERE id = ?
                ON CONFLICT (original_id) DO NOTHING
            """, (kept, original))
            cur.execute("""
                DELETE FROM teachers t USING teacher_seed_archive a
                WHERE t.id = ? AND a.original_id = t.id AND a.kept_id = ?
                  AND a.original_row = to_jsonb(t)
            """, (original, kept))
            if cur.rowcount != 1:
                raise ValueError('Teacher archive verification failed')
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_teachers_normalized_name_unique
        ON teachers (LOWER(TRIM(teacher_name))) WHERE TRIM(COALESCE(teacher_name,'')) <> ''
    """)
