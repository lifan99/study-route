"""Upgrade the single-objective schema inside the caller's SQLite transaction."""

import sqlite3


def upgrade_v1(conn: sqlite3.Connection) -> None:
    # Both old parent tables are referenced (turns and questions form a cycle).
    # Check all restored references before releasing the deferred DROP constraints.
    conn.execute("PRAGMA defer_foreign_keys=ON")
    conn.execute("""CREATE TABLE objectives_new (
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), goal TEXT NOT NULL,
        UNIQUE(project_id,goal)
    )""")
    conn.execute("INSERT INTO objectives_new SELECT id,project_id,goal FROM study_objectives")
    conn.execute("DROP TABLE study_objectives")
    conn.execute("ALTER TABLE objectives_new RENAME TO study_objectives")
    conn.execute("""CREATE TABLE questions_new (
        id TEXT PRIMARY KEY, objective_id TEXT NOT NULL REFERENCES study_objectives(id),
        origin_turn_id TEXT REFERENCES study_turns(id), prompt TEXT NOT NULL,
        question_type TEXT NOT NULL DEFAULT 'short_answer',
        purpose TEXT NOT NULL DEFAULT 'study' CHECK(purpose IN ('study','practice')),
        public_fields TEXT NOT NULL DEFAULT '{}', grading TEXT NOT NULL DEFAULT '{}'
    )""")
    conn.execute("""INSERT INTO questions_new(id,objective_id,origin_turn_id,prompt)
                    SELECT id,objective_id,origin_turn_id,prompt FROM study_questions""")
    conn.execute("DROP TABLE study_questions")
    conn.execute("ALTER TABLE questions_new RENAME TO study_questions")
    conn.execute("""CREATE UNIQUE INDEX study_followup ON study_questions(origin_turn_id)
                    WHERE purpose='study'""")
    conn.execute(
        "ALTER TABLE study_turns ADD COLUMN objective_id TEXT REFERENCES study_objectives(id)"
    )
    conn.execute("""UPDATE study_turns SET objective_id=(
                    SELECT objective_id FROM study_questions WHERE id=study_turns.question_id)""")
    conn.execute("CREATE INDEX objective_turns ON study_turns(project_id,objective_id,seq)")
    conn.execute("""CREATE TABLE issue_new (
        project_id TEXT NOT NULL REFERENCES projects(id),
        objective_id TEXT NOT NULL REFERENCES study_objectives(id), request_id TEXT NOT NULL,
        in_reply_to TEXT REFERENCES study_turns(id), question_id TEXT NOT NULL REFERENCES study_questions(id),
        requested_question_id TEXT REFERENCES study_questions(id), PRIMARY KEY(project_id,request_id)
    )""")
    conn.execute("""INSERT INTO issue_new(project_id,objective_id,request_id,in_reply_to,question_id)
                    SELECT o.project_id,r.objective_id,r.request_id,r.in_reply_to,r.question_id
                    FROM study_issue_requests r JOIN study_objectives o ON o.id=r.objective_id""")
    conn.execute("DROP TABLE study_issue_requests")
    conn.execute("ALTER TABLE issue_new RENAME TO study_issue_requests")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("题卡迁移后的学习记录引用不完整")
    conn.execute("PRAGMA defer_foreign_keys=OFF")
    conn.execute("PRAGMA user_version=2")
