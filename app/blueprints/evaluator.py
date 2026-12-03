"""BR-10: external evaluators browse approved documents and file access requests."""
from flask import Blueprint, abort, g, jsonify, request
from ..db import get_db, audit
from ..security import login_required

bp = Blueprint("evaluator", __name__, url_prefix="/api/access-requests")

_EVIDENCE_CATEGORIES = """
WITH RECURSIVE evidence_categories(id) AS (
    SELECT id FROM categories WHERE name='Accreditation Evidence' AND is_active=1
    UNION
    SELECT c.id FROM categories c JOIN evidence_categories ec ON c.parent_id=ec.id
)
"""


def _only_evaluator():
    if g.user["role"] != "external_evaluator":
        abort(403)


@bp.get("/catalog")
@login_required
def catalog():
    _only_evaluator()
    rows = get_db().execute(
        _EVIDENCE_CATEGORIES +
        "SELECT d.id, d.title, d.school_year, d.semester, d.document_type, d.current_version_id, "
        "(SELECT group_concat(category_name, ', ') FROM ("
        "SELECT DISTINCT c.name AS category_name FROM document_categories dc "
        "JOIN categories c ON c.id=dc.category_id "
        "WHERE dc.document_id=d.id AND c.is_active=1 ORDER BY c.id"
        ")) AS category, co.code AS course "
        "FROM documents d "
        "LEFT JOIN courses co ON co.id=d.course_id "
        "WHERE d.current_version_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM document_categories dc "
        "WHERE dc.document_id=d.id AND dc.category_id IN (SELECT id FROM evidence_categories)) "
        "ORDER BY d.title").fetchall()
    return jsonify([dict(r) for r in rows])


@bp.get("")
@login_required
def mine():
    _only_evaluator()
    rows = get_db().execute("SELECT r.id, r.document_id, r.status, d.title FROM access_requests r JOIN documents d ON d.id=r.document_id "
                            "WHERE r.evaluator_id=?", (g.user["id"],)).fetchall()
    return jsonify([dict(r) for r in rows])


@bp.post("")
@login_required
def create():
    _only_evaluator()
    doc = (request.get_json(silent=True) or request.form).get("document_id") or abort(400, "document_id required")
    db = get_db()
    if not db.execute(
            _EVIDENCE_CATEGORIES +
            "SELECT 1 FROM documents d WHERE d.id=? AND d.current_version_id IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM document_categories dc "
            "WHERE dc.document_id=d.id AND dc.category_id IN (SELECT id FROM evidence_categories))",
            (doc,),
    ).fetchone():
        abort(404)
    db.execute("INSERT OR IGNORE INTO access_requests (evaluator_id, document_id) VALUES (?,?)", (g.user["id"], doc))
    db.execute(
        "UPDATE access_requests SET status='Pending', decided_by=NULL, decided_at=NULL "
        "WHERE evaluator_id=? AND document_id=? AND status='Denied'",
        (g.user["id"], doc),
    )
    audit("access_request.create", "document", int(doc))
    db.commit()
    return jsonify(ok=True), 201
