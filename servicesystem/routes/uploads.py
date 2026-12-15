import uuid
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from servicesystem.decorators import upload_access_required
from servicesystem.extensions import db
from servicesystem.models import TicketAttachment, TicketResponseFile, UploadSession
from servicesystem.services.audit import unique_filename
from servicesystem.services.files import validate_upload
from servicesystem.services.storage import get_storage

bp = Blueprint("uploads", __name__, url_prefix="/uploads")


def _session_expired(sess: UploadSession) -> bool:
    ttl = current_app.config.get("UPLOAD_SESSION_TTL_MINUTES", 5)
    if not sess.updated_at:
        return False
    updated = sess.updated_at
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - updated > timedelta(minutes=ttl)


def _validate_upload_session(sess: UploadSession | None):
    if not sess or sess.user_id != current_user.id:
        return jsonify({"error": "invalid session"}), 400
    if _session_expired(sess):
        return jsonify({"error": "session_expired", "hint": "Resume window is 5 minutes (TZ 5.2.2)"}), 410
    return None


def claim_pending_attachment(att_id, user_id) -> TicketAttachment | None:
    """Bind only an upload this user finished and that is not on a ticket yet."""
    try:
        aid = int(att_id)
    except (TypeError, ValueError):
        return None
    att = db.session.get(TicketAttachment, aid)
    if not att or att.ticket_id is not None:
        return None
    sess = UploadSession.query.filter_by(
        stored_name=att.stored_name,
        user_id=user_id,
        context="ticket",
        completed=True,
    ).first()
    if not sess:
        return None
    return att


def claim_pending_response_file(file_id, user_id, ticket_id: int) -> TicketResponseFile | None:
    try:
        fid = int(file_id)
    except (TypeError, ValueError):
        return None
    rf = db.session.get(TicketResponseFile, fid)
    if not rf or rf.uploaded_by_id != user_id:
        return None
    if rf.ticket_id not in (None, ticket_id):
        return None
    return rf


@bp.route("/init", methods=["POST"])
@login_required
@upload_access_required
def init_upload():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "invalid json"}), 400
    original_name = data.get("filename", "file")
    try:
        total_size = int(data.get("total_size") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректный размер файла"}), 400
    context = data.get("context") or "ticket"
    if context not in ("ticket", "response"):
        return jsonify({"error": "invalid context"}), 400
    if context == "response" and not current_user.is_staff:
        return jsonify({"error": "forbidden"}), 403
    err = validate_upload(original_name, total_size)
    if err:
        return jsonify({"error": err}), 400
    stored = unique_filename(original_name)
    subdir = "tickets" if context == "ticket" else "responses"
    rel = f"{subdir}/{stored}"
    storage = get_storage()
    storage.ensure_dir(subdir)
    storage.write(rel, b"", offset=0)

    session_id = uuid.uuid4().hex
    sess = UploadSession(
        id=session_id,
        user_id=current_user.id,
        original_name=original_name,
        stored_name=stored,
        total_size=total_size,
        mime_type=data.get("mime_type"),
        context=context,
    )
    db.session.add(sess)
    db.session.commit()
    return jsonify({"session_id": session_id, "chunk_size": current_app.config["CHUNK_SIZE"]})


@bp.route("/status/<session_id>")
@login_required
def upload_status(session_id):
    sess = db.session.get(UploadSession, session_id)
    err = _validate_upload_session(sess)
    if err:
        return err
    return jsonify({"received": sess.received_bytes, "total": sess.total_size, "completed": sess.completed})


@bp.route("/chunk/<session_id>", methods=["POST"])
@login_required
def upload_chunk(session_id):
    sess = db.session.get(UploadSession, session_id)
    err = _validate_upload_session(sess)
    if err:
        return err
    chunk = request.get_data()
    try:
        offset = int(request.headers.get("X-Offset", sess.received_bytes))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid offset"}), 400
    if offset != sess.received_bytes:
        return jsonify({"error": "invalid offset", "received": sess.received_bytes}), 409
    chunk_limit = current_app.config.get("CHUNK_SIZE", 8 * 1024 * 1024)
    if not chunk or len(chunk) > chunk_limit or offset + len(chunk) > sess.total_size:
        return jsonify({"error": "chunk exceeds declared size"}), 400
    subdir = "tickets" if sess.context == "ticket" else "responses"
    rel = f"{subdir}/{sess.stored_name}"

    storage = get_storage()
    storage.write(rel, chunk, offset=offset)
    sess.received_bytes = max(sess.received_bytes, offset + len(chunk))
    if sess.received_bytes >= sess.total_size:
        sess.completed = True
    db.session.commit()
    return jsonify({"received": sess.received_bytes, "completed": sess.completed})


@bp.route("/finalize/<session_id>", methods=["POST"])
@login_required
def finalize_upload(session_id):
    sess = db.session.get(UploadSession, session_id)
    err = _validate_upload_session(sess)
    if err:
        return err
    if not sess.completed:
        return jsonify({"error": "not complete"}), 400
    if sess.context == "ticket":
        att = TicketAttachment(
            ticket_id=None,
            original_name=sess.original_name,
            stored_name=sess.stored_name,
            mime_type=sess.mime_type,
            size_bytes=sess.received_bytes,
        )
        db.session.add(att)
        db.session.flush()
        result = {"attachment_id": att.id}
    else:
        rf = TicketResponseFile(
            ticket_id=None,
            original_name=sess.original_name,
            stored_name=sess.stored_name,
            mime_type=sess.mime_type,
            size_bytes=sess.received_bytes,
            uploaded_by_id=current_user.id,
        )
        db.session.add(rf)
        db.session.flush()
        result = {"file_id": rf.id}
    db.session.commit()
    return jsonify(result)
