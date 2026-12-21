import os
from datetime import datetime, timezone
from urllib.parse import urlsplit

from flask import Flask, redirect, render_template, request
from flask_login import current_user

from sqlalchemy import text

from servicesystem.config import Config
from servicesystem.extensions import db, login_manager, csrf
from servicesystem.models import User
from flask_wtf.csrf import CSRFError


def _cookie_secure(app) -> bool:
    raw = app.config.get("SESSION_COOKIE_SECURE")
    if raw in ("auto", None):
        return bool(app.config.get("FORCE_HTTPS"))
    return raw in (True, "1", "true", "yes", "on")


def _reject_weak_secret(app) -> None:
    key = str(app.config.get("SECRET_KEY") or "")
    banned = {
        "dev-change-me-in-production",
        "change-me-in-production-servicesystem",
        "secret",
        "changeme",
    }
    if len(key) >= 32 and key not in banned:
        return
    if app.config.get("ALLOW_INSECURE_DEV") and not app.config.get("FORCE_HTTPS"):
        app.logger.warning(
            "SECRET_KEY is a known or short default. Set a unique key before publishing the service."
        )
        return
    raise RuntimeError(
        "Refusing to start with a default SECRET_KEY. "
        "Set SECRET_KEY to at least 32 random characters "
        "(python -c \"import secrets; print(secrets.token_hex(32))\"). "
        "Local HTTP only: ALLOW_INSECURE_DEV=1 and FORCE_HTTPS=0."
    )


def _allowed_hosts(app) -> set[str]:
    hosts = {"localhost", "localhost:5000", "localhost:8095", "127.0.0.1", "127.0.0.1:5000", "127.0.0.1:8095"}
    public = (app.config.get("PUBLIC_BASE_URL") or "").strip()
    if public:
        netloc = urlsplit(public).netloc
        if netloc:
            hosts.add(netloc)
    extra = os.environ.get("TRUSTED_HOSTS", "")
    for item in extra.split(","):
        item = item.strip()
        if item:
            hosts.add(item)
    return hosts


def _same_origin(target: str | None, fallback: str) -> str:
    if not target:
        return fallback
    if target.startswith("//") or target.startswith("/\\"):
        return fallback
    parts = urlsplit(target)
    if parts.scheme and parts.scheme not in ("http", "https"):
        return fallback
    if parts.netloc and parts.netloc != request.host:
        return fallback
    return target


def create_app(config_class=Config):
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    app.config.from_object(config_class)
    _reject_weak_secret(app)
    app.config["SESSION_COOKIE_SECURE"] = _cookie_secure(app)
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_SECURE"] = app.config["SESSION_COOKIE_SECURE"]
    if app.config.get("TRUST_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    from servicesystem.routes.auth import bp as auth_bp
    from servicesystem.routes.cabinet import bp as cabinet_bp
    from servicesystem.routes.tickets import bp as tickets_bp
    from servicesystem.routes.admin import bp as admin_bp
    from servicesystem.routes.api import bp as api_bp
    from servicesystem.routes.uploads import bp as uploads_bp
    from servicesystem.routes.notifications import bp as notifications_bp
    from servicesystem.project_management.routes import bp as projects_bp
    import servicesystem.project_management.models  # noqa: F401 — register tables

    app.register_blueprint(auth_bp)
    app.register_blueprint(cabinet_bp)
    app.register_blueprint(tickets_bp)
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(api_bp, url_prefix="/api/v1")
    app.register_blueprint(uploads_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(projects_bp, url_prefix="/projects")

    from servicesystem.project_management.routes import projects_ui_context
    from servicesystem.project_management.services import user_can_view_task as _user_can_view_task

    @app.context_processor
    def _projects_template_labels():
        return projects_ui_context()

    from servicesystem.kb_categories import KB_CATEGORIES, kb_category_tone

    @app.context_processor
    def _kb_catalog_categories():
        return {"kb_categories": KB_CATEGORIES}

    @app.template_global("kb_category_tone")
    def _kb_category_tone(value) -> str:
        return kb_category_tone(value)

    from servicesystem.kb_icons import cover_kind, cover_token, kb_icon_presets, kb_icon_svg

    @app.template_global("kb_icon_presets")
    def _kb_icon_presets():
        return kb_icon_presets()

    @app.template_global("kb_icon_svg")
    def _kb_icon_svg(key):
        return kb_icon_svg(key)

    @app.template_global("cover_kind")
    def _cover_kind(value):
        return cover_kind(value)

    @app.template_global("cover_token")
    def _cover_token(value):
        return cover_token(value)

    @app.template_global("can_open_project_task")
    def can_open_project_task(task) -> bool:
        """Можно ли открыть карточку задачи (иначе ссылку делаем неактивной)."""
        if not task or not current_user.is_authenticated:
            return False
        return bool(_user_can_view_task(current_user, task))

    from servicesystem.services.cms_html import render_cms_markdown

    @app.template_filter("markdown")
    def markdown_filter(text):
        return render_cms_markdown(text)

    from servicesystem.services.phone_format import format_work_phone
    from servicesystem.services.vcard import repair_quoted_printable_text

    @app.template_filter("directory_text")
    def directory_text_filter(text):
        return repair_quoted_printable_text(text)

    @app.template_filter("work_phone")
    def work_phone_filter(obj):
        if hasattr(obj, "phone_internal"):
            return format_work_phone(obj.phone_internal, getattr(obj, "phone_extension", None))
        return format_work_phone(obj if isinstance(obj, str) else None, None)

    @app.before_request
    def force_https():
        if not app.config.get("FORCE_HTTPS") or request.is_secure:
            return None
        if request.host not in _allowed_hosts(app):
            return "Недопустимый заголовок Host", 400
        if not request.url.startswith("http://"):
            return None
        return redirect("https://" + request.url[len("http://"):], code=301)

    @app.before_request
    def session_idle_timeout():
        """Server-side 60 min inactivity lock (TZ 5.1.3)."""
        from flask import flash, redirect, session, url_for
        from flask_login import current_user, logout_user

        if not current_user.is_authenticated:
            return
        if request.endpoint and (
            request.endpoint.startswith("static") or request.endpoint == "cabinet.stream_video"
        ):
            return
        now = datetime.now(timezone.utc)
        raw = session.get("_last_activity")
        if raw:
            try:
                last = datetime.fromisoformat(raw)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                idle_sec = (now - last).total_seconds()
                if idle_sec > app.config["PERMANENT_SESSION_LIFETIME"].total_seconds():
                    logout_user()
                    session.clear()
                    flash("Сессия завершена после 60 минут неактивности. Войдите снова.", "warning")
                    return redirect(url_for("auth.login"))
            except ValueError:
                pass
        session["_last_activity"] = now.isoformat()
        session.modified = True

    @app.after_request
    def security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "base-uri 'self'; "
            "object-src 'none'; "
            "frame-ancestors 'self'; "
            "form-action 'self'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "font-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'"
        )
        if app.config.get("FORCE_HTTPS"):
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.context_processor
    def inject_globals():
        maintenance_banner = app.config.get("MAINTENANCE_MESSAGE") or None
        from servicesystem.services.sla import format_duration, sla_status
        return {
            "APP_NAME": app.config["APP_NAME"],
            "ORG_NAME": app.config["ORG_NAME"],
            "ORG_LEGAL_FORM": app.config.get("ORG_LEGAL_FORM", ""),
            "SLA_PRIORITIES": app.config["SLA_PRIORITIES"],
            "CONTRACT_STATUSES": app.config["CONTRACT_STATUSES"],
            "TICKET_STATUSES": app.config["TICKET_STATUSES"],
            "CUSTOMER_TICKET_STATUSES": app.config.get("CUSTOMER_TICKET_STATUSES", {}),
            "ROLES": app.config["ROLES"],
            "HISTORY_ACTION_LABELS": app.config.get("HISTORY_ACTION_LABELS", {}),
            "maintenance_banner": maintenance_banner,
            "MAINTENANCE_AT": app.config.get("MAINTENANCE_AT", ""),
            "MAX_UPLOAD_MB": app.config.get("MAX_UPLOAD_MB", 100),
            "VIDEO_MAX_UPLOAD_MB": app.config.get("VIDEO_MAX_UPLOAD_MB", 1024),
            "sla_status": sla_status,
            "format_duration": format_duration,
        }

    @app.route("/health")
    def health():
        return {"status": "ok", "service": "servicesystem"}

    @app.errorhandler(403)
    def forbidden(e):
        from flask import jsonify, request
        wants_json = (
            request.is_json
            or "application/json" in (request.headers.get("Accept") or "")
        )
        if wants_json:
            return jsonify({"error": "forbidden", "message": "Недостаточно прав."}), 403
        return render_template("errors/403.html"), 403

    @app.errorhandler(413)
    def request_entity_too_large(e):
        from flask import flash, jsonify, redirect, request, url_for

        video_mb = app.config.get("VIDEO_MAX_UPLOAD_MB", 1024)
        msg = f"Файл слишком большой для сервера (лимит видео до {video_mb} МБ)."
        wants_json = request.is_json or "application/json" in (request.headers.get("Accept") or "")
        if wants_json:
            return jsonify({"error": "too_large", "message": msg}), 413
        flash(msg, "danger")
        fallback = url_for("auth.login")
        return redirect(_same_origin(request.referrer, fallback))

    @app.errorhandler(404)
    def not_found(e):
        from flask import jsonify, request
        wants_json = (
            request.is_json
            or "application/json" in (request.headers.get("Accept") or "")
        )
        if wants_json:
            return jsonify({"error": "not_found", "message": "Не найдено."}), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(CSRFError)
    def handle_csrf(e):
        from flask import flash, jsonify, redirect, request, url_for
        msg = "Сессия устарела. Обновите страницу (Ctrl+F5) и повторите действие."
        wants_json = (
            request.is_json
            or "application/json" in (request.headers.get("Accept") or "")
        )
        if wants_json:
            return jsonify({"error": "csrf", "message": msg}), 400
        flash(msg, "warning")
        return redirect(_same_origin(request.referrer, url_for("auth.login")))

    with app.app_context():
        try:
            from servicesystem.schema_init import run_startup_schema_serialized

            run_startup_schema_serialized(_run_startup_schema)
        except Exception:
            app.logger.exception("startup schema init failed")

    return app


def _run_startup_schema(conn):
    _apply_schema_patches(conn)
    from servicesystem.project_management.schema import ensure_project_tables

    ensure_project_tables(conn)
    _setup_audit_triggers(conn)


def _apply_schema_patches(conn=None):
    """Add columns/tables on existing deployments without Alembic."""
    patches = [
        "ALTER TABLE contracts ADD COLUMN IF NOT EXISTS master_key_expires_at DATE",
        "ALTER TABLE video_tutorials ADD COLUMN IF NOT EXISTS video_file VARCHAR(512)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_work VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_extension VARCHAR(16)",
        "ALTER TABLE phone_directory_contacts ADD COLUMN IF NOT EXISTS user_id INTEGER",
        "ALTER TABLE phone_directory_contacts ADD COLUMN IF NOT EXISTS phone_extension VARCHAR(16)",
        "UPDATE phone_directory_contacts SET phone_mobile = '' WHERE phone_mobile IS NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_phone_directory_contacts_user_id ON phone_directory_contacts (user_id) WHERE user_id IS NOT NULL",
        """
        CREATE TABLE IF NOT EXISTS tutorial_sections (
          id SERIAL PRIMARY KEY,
          tutorial_id INTEGER NOT NULL REFERENCES tutorials(id) ON DELETE CASCADE,
          title VARCHAR(512) NOT NULL,
          sort_order INTEGER DEFAULT 0,
          created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_tutorial_sections_tutorial_id ON tutorial_sections (tutorial_id)",
        "ALTER TABLE tutorial_sections ADD COLUMN IF NOT EXISTS content_md TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE tutorials ADD COLUMN IF NOT EXISTS cover_icon VARCHAR(128)",
        """
        CREATE TABLE IF NOT EXISTS tutorial_lessons (
          id SERIAL PRIMARY KEY,
          section_id INTEGER NOT NULL REFERENCES tutorial_sections(id) ON DELETE CASCADE,
          title VARCHAR(512) NOT NULL,
          slug VARCHAR(128) NOT NULL,
          content_md TEXT NOT NULL DEFAULT '',
          sort_order INTEGER DEFAULT 0,
          created_at TIMESTAMPTZ DEFAULT NOW(),
          updated_at TIMESTAMPTZ DEFAULT NOW(),
          CONSTRAINT uq_tutorial_lesson_section_slug UNIQUE (section_id, slug)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_tutorial_lessons_section_id ON tutorial_lessons (section_id)",
        "ALTER TABLE tutorial_lessons ADD COLUMN IF NOT EXISTS parent_id INTEGER REFERENCES tutorial_lessons(id) ON DELETE CASCADE",
        "CREATE INDEX IF NOT EXISTS ix_tutorial_lessons_parent_id ON tutorial_lessons (parent_id)",
        "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS is_archived BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ",
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS is_archived BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ",
        """
        CREATE TABLE IF NOT EXISTS user_notifications (
          id SERIAL PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id),
          category VARCHAR(16) NOT NULL,
          title VARCHAR(255) NOT NULL,
          body VARCHAR(512),
          link_url VARCHAR(512),
          is_urgent BOOLEAN NOT NULL DEFAULT FALSE,
          is_read BOOLEAN NOT NULL DEFAULT FALSE,
          toast_shown BOOLEAN NOT NULL DEFAULT FALSE,
          entity_type VARCHAR(32),
          entity_id INTEGER,
          created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_user_notifications_user_id ON user_notifications (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_user_notifications_category ON user_notifications (category)",
        "CREATE INDEX IF NOT EXISTS ix_user_notifications_is_read ON user_notifications (is_read)",
        "CREATE INDEX IF NOT EXISTS ix_user_notifications_created_at ON user_notifications (created_at)",
    ]
    for sql in patches:
        try:
            if conn is not None:
                conn.execute(text(sql))
            else:
                db.session.execute(text(sql))
        except Exception:
            if conn is not None:
                conn.rollback()
            else:
                db.session.rollback()
    if conn is not None:
        conn.commit()
    else:
        db.session.commit()


def _setup_audit_triggers(conn=None):
    """Prevent UPDATE/DELETE on immutable audit tables via DB triggers."""
    ddl = (
        """
            CREATE OR REPLACE FUNCTION prevent_audit_modification()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION 'Audit records are immutable';
            END;
            $$ LANGUAGE plpgsql;
        """,
        """
            DROP TRIGGER IF EXISTS trg_immutable_audit_logs ON audit_logs;
            CREATE TRIGGER trg_immutable_audit_logs
            BEFORE UPDATE OR DELETE ON audit_logs
            FOR EACH ROW EXECUTE FUNCTION prevent_audit_modification();
        """,
        """
            DROP TRIGGER IF EXISTS trg_immutable_ticket_history ON ticket_history;
            CREATE TRIGGER trg_immutable_ticket_history
            BEFORE UPDATE OR DELETE ON ticket_history
            FOR EACH ROW EXECUTE FUNCTION prevent_audit_modification();
        """,
    )
    try:
        for sql in ddl:
            if conn is not None:
                conn.execute(text(sql))
            else:
                db.session.execute(text(sql))
        if conn is not None:
            conn.commit()
        else:
            db.session.commit()
    except Exception:
        if conn is not None:
            conn.rollback()
        else:
            db.session.rollback()
