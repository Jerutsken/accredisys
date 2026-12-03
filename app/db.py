import json, sqlite3
from pathlib import Path
import click
from flask import current_app, g
from .version_files import prune_all_version_files

SCHEMA = Path(__file__).resolve().parent.parent / "schema.sql"


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(e=None):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def init_db():
    get_db().executescript(SCHEMA.read_text())
    migrate_faculty_profile_schema()
    migrate_document_categories()
    migrate_category_taxonomy()


CATEGORY_TAXONOMY = {
    "Accreditation Evidence": [],
    "Course & Instruction": [
        "Course Syllabus",
        "Examination Collection",
        "Class List",
        "Grading Sheet",
        "Instructional Material",
    ],
    "Faculty & Student Records": [
        "Certificate",
        "Professional License / Eligibility",
        "Academic Transcript / Diploma",
        "Research & Publication",
        "Community Activity",
    ],
    "Departmental": [
        "Curriculum",
        "Departmental Report",
        "Industry Partnership",
        "Policy",
    ],
}


def _ensure_category(db, name, parent_id):
    if parent_id is None:
        row = db.execute(
            "SELECT id FROM categories WHERE name=? AND parent_id IS NULL",
            (name,),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT id FROM categories WHERE name=? AND parent_id=?",
            (name, parent_id),
        ).fetchone()
    if row:
        db.execute("UPDATE categories SET is_active=1 WHERE id=?", (row["id"],))
        return row["id"]
    return db.execute(
        "INSERT INTO categories (name, parent_id, is_active) VALUES (?,?,1)",
        (name, parent_id),
    ).lastrowid


def migrate_document_categories():
    db = get_db()
    db.execute(
        "CREATE TABLE IF NOT EXISTS document_categories ("
        "document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE, "
        "category_id INTEGER NOT NULL REFERENCES categories(id), "
        "PRIMARY KEY(document_id, category_id))"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_document_categories_category "
        "ON document_categories(category_id, document_id)"
    )
    db.execute(
        "INSERT OR IGNORE INTO document_categories (document_id, category_id) "
        "SELECT id, category_id FROM documents"
    )
    db.commit()


def migrate_category_taxonomy():
    db = get_db()
    columns = {row["name"] for row in db.execute("PRAGMA table_info(categories)").fetchall()}
    if "is_active" not in columns:
        db.execute("ALTER TABLE categories ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")

    taxonomy_ids = set()
    category_ids_by_name = {}

    def add_children(nodes, parent_id):
        entries = nodes.items() if isinstance(nodes, dict) else ((name, []) for name in nodes)
        for name, descendants in entries:
            category_id = _ensure_category(db, name, parent_id)
            taxonomy_ids.add(category_id)
            category_ids_by_name[name] = category_id
            if descendants:
                add_children(descendants, category_id)

    add_children(CATEGORY_TAXONOMY, None)

    legacy_targets = {
        "Compliance & Accreditation": "Accreditation Evidence",
        "Syllabi": "Course Syllabus",
        "Major Courses": "Course Syllabus",
        "General Education": "Course Syllabus",
        "Examination Collections": "Examination Collection",
        "Faculty Credentials": "Certificate",
        "Research & Activities": "Research & Publication",
        "Certificate / Training": "Certificate",
        "Extension / Community Activity": "Community Activity",
        "Curriculum / Program Specification": "Curriculum",
        "Departmental Report / Statistics": "Departmental Report",
        "MOU / Industry Partnership": "Industry Partnership",
        "Meeting Minutes / Policy": "Policy",
    }
    categories = db.execute("SELECT id, name, parent_id FROM categories").fetchall()
    by_id = {row["id"]: row for row in categories}
    legacy_mappings = {}
    retired_categories = {
        row["id"] for row in categories
        if row["name"] in {"Award / Recognition", "Awards"}
    }
    for row in categories:
        if row["id"] in taxonomy_ids:
            continue
        target_name = row["name"] if row["name"] in category_ids_by_name else legacy_targets.get(row["name"])
        ancestor_id = row["parent_id"]
        while ancestor_id and not target_name:
            ancestor = by_id.get(ancestor_id)
            if not ancestor:
                break
            if ancestor["name"] == "Accreditation Evidence":
                target_name = "Accreditation Evidence"
                break
            ancestor_id = ancestor["parent_id"]
        if target_name:
            legacy_mappings[row["id"]] = category_ids_by_name[target_name]

    for old_id, new_id in legacy_mappings.items():
        db.execute(
            "INSERT OR IGNORE INTO document_categories (document_id, category_id) "
            "SELECT document_id, ? FROM document_categories WHERE category_id=?",
            (new_id, old_id),
        )
        db.execute("DELETE FROM document_categories WHERE category_id=?", (old_id,))
        db.execute("UPDATE documents SET category_id=? WHERE category_id=?", (new_id, old_id))
        db.execute("UPDATE categories SET is_active=0 WHERE id=?", (old_id,))
    for category_id in retired_categories:
        db.execute("UPDATE categories SET is_active=0 WHERE id=?", (category_id,))
    db.commit()


def migrate_faculty_profile_schema():
    db = get_db()
    tables = {r["name"] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if not {"faculty_profiles", "courses", "users"}.issubset(tables):
        return

    columns = {r["name"] for r in db.execute("PRAGMA table_info(faculty_profiles)").fetchall()}
    additions = {
        "photo_path": "TEXT",
        "address": "TEXT",
        "contact_number": "TEXT",
        "facebook_name": "TEXT",
        "ust_email": "TEXT",
        "faculty_status": "TEXT NOT NULL DEFAULT 'Full-time' CHECK (faculty_status IN ('Full-time','Part-time'))",
        "date_started": "TEXT",
    }
    for name, definition in additions.items():
        if name not in columns:
            db.execute(f"ALTER TABLE faculty_profiles ADD COLUMN {name} {definition}")
    db.execute(
        "CREATE TABLE IF NOT EXISTS faculty_courses ("
        "faculty_id INTEGER NOT NULL REFERENCES faculty_profiles(id) ON DELETE CASCADE, "
        "course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE, "
        "PRIMARY KEY (faculty_id, course_id))"
    )
    db.execute(
        "INSERT OR IGNORE INTO faculty_profiles (user_id) "
        "SELECT id FROM users WHERE role='dept_chair'"
    )
    db.commit()


def audit(action, entity=None, entity_id=None, detail=None):
    uid = g.user["id"] if getattr(g, "user", None) else None
    get_db().execute(
        "INSERT INTO audit_log (user_id, action, entity, entity_id, detail) VALUES (?,?,?,?,?)",
        (uid, action, entity, entity_id, json.dumps(detail) if detail is not None else None))


def init_app(app):
    app.teardown_appcontext(close_db)
    with app.app_context():
        migrate_faculty_profile_schema()

    @app.cli.command("init-db")
    def _init():
        init_db(); click.echo("Database initialised.")

    @app.cli.command("prune-version-files")
    def _prune_version_files():
        """Apply the version-file retention policy to existing documents."""
        removed = prune_all_version_files(get_db(), current_app.config["UPLOAD_DIR"])
        click.echo(f"Removed file contents for {len(removed)} older version(s).")
