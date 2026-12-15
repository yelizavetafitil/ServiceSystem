from datetime import datetime, timezone

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from servicesystem.extensions import db
from servicesystem.models import Contract, User, utcnow
from servicesystem.services.audit import log_audit
from servicesystem.services.rate_limit import clear, hit, too_many

bp = Blueprint("auth", __name__)

_DUMMY_PASSWORD_HASH = generate_password_hash("not-a-real-user-password")
_LOGIN_WINDOW = 15 * 60
_LOGIN_LIMIT = 8


def _client_ip() -> str:
    if current_app.config.get("TRUST_PROXY"):
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded[:64]
    return (request.remote_addr or "unknown")[:64]


def _locked(bucket: str, limit: int = _LOGIN_LIMIT) -> bool:
    return too_many(bucket, limit=limit, window_sec=_LOGIN_WINDOW)


@bp.after_request
def auth_no_cache(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@bp.route("/")
def index():
    if current_user.is_authenticated:
        if current_user.is_admin:
            return redirect(url_for("admin.dashboard"))
        if current_user.is_staff:
            return redirect(url_for("tickets.staff_queue"))
        return redirect(url_for("cabinet.dashboard"))
    return redirect(url_for("auth.login"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("auth.index"))

    if request.method == "POST":
        login_type = request.form.get("login_type", "personal")
        if login_type == "master":
            return _master_login()
        return _personal_login()

    return render_template("auth/login.html")


def _master_login():
    ip = _client_ip()
    if _locked(f"login:{ip}"):
        flash("Слишком много попыток. Повторите через 15 минут.", "danger")
        return redirect(url_for("auth.login"))
    master_login = request.form.get("master_login", "").strip()
    master_password = request.form.get("master_password", "")
    contract = Contract.query.filter_by(master_login=master_login).first()
    if not contract or not contract.check_master_password(master_password):
        hit(f"login:{ip}")
        flash("Неверный мастер-ключ организации.", "danger")
        return redirect(url_for("auth.login"))
    if contract.is_blocked:
        flash("Договор расторгнут или срок обслуживания истёк. Обратитесь к администратору.", "danger")
        return redirect(url_for("auth.login"))
    if contract.is_master_key_expired:
        flash("Срок действия мастер-ключа истёк. Обратитесь к администратору.", "danger")
        return redirect(url_for("auth.login"))
    session.clear()
    session["master_contract_id"] = contract.id
    session.permanent = True
    log_audit(None, "master_login", "contract", contract.id, f"org={contract.organization.name}")
    db.session.commit()
    return redirect(url_for("auth.register"))


def _personal_login():
    ip = _client_ip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if _locked(f"login:{ip}") or _locked(f"login-email:{email}"):
        flash("Слишком много попыток. Повторите через 15 минут.", "danger")
        return redirect(url_for("auth.login"))
    user = User.query.filter_by(email=email).first()
    if user is None:
        check_password_hash(_DUMMY_PASSWORD_HASH, password)
        password_ok = False
    else:
        password_ok = user.check_password(password)
    if not password_ok:
        hit(f"login:{ip}")
        hit(f"login-email:{email}")
        flash("Неверный email или пароль.", "danger")
        return redirect(url_for("auth.login"))
    if user.is_customer:
        if user.is_customer_curator:
            from servicesystem.project_management.services import (
                ensure_customer_curator_contract_access,
            )

            ensure_customer_curator_contract_access(user)
            db.session.commit()
        # Доступ по своему договору ИЛИ перекрывающему договору организации (разработка и т.п.)
        if not user.portal_access_on:
            if user.is_active:
                user.is_active = False
                db.session.commit()
            when = user.portal_disabled_at
            when_txt = when.strftime("%d.%m.%Y") if when else "—"
            flash(
                f"Доступ организации заблокирован или срок обслуживания истёк "
                f"(до {when_txt}). Перекрывающий договор разработки также не действует. "
                "Обратитесь к администратору.",
                "danger",
            )
            return redirect(url_for("auth.login"))
        # Есть свой или перекрывающий договор — УЗ должна быть включена
        if not user.is_active:
            user.is_active = True
            db.session.commit()
    if not user.is_active:
        flash("Учётная запись отключена. Обратитесь к администратору.", "danger")
        return redirect(url_for("auth.login"))
    clear(f"login-email:{email}")
    session.clear()
    login_user(user, remember=False)
    session.permanent = True
    user.last_login_at = utcnow()
    log_audit(user.id, "login")
    db.session.commit()
    return redirect(url_for("auth.index"))


@bp.route("/register", methods=["GET", "POST"])
def register():
    contract_id = session.get("master_contract_id")
    if not contract_id:
        flash("Сначала войдите по мастер-ключу организации.", "warning")
        return redirect(url_for("auth.login"))
    contract = db.session.get(Contract, contract_id)
    if not contract or contract.is_blocked or contract.is_master_key_expired:
        flash("Договор недоступен для регистрации.", "danger")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        if _locked(f"register:{_client_ip()}", limit=20):
            flash("Слишком много попыток регистрации. Повторите через 15 минут.", "danger")
            return redirect(url_for("auth.register"))
        hit(f"register:{_client_ip()}")
        email = request.form.get("email", "").strip().lower()
        if User.query.filter_by(email=email).first():
            flash("Пользователь с таким email уже зарегистрирован.", "danger")
            return redirect(url_for("auth.register"))
        if not request.form.get("pd_consent"):
            flash("Необходимо согласие на обработку персональных данных.", "danger")
            return redirect(url_for("auth.register"))
        phone_mobile = request.form.get("phone_mobile", "").strip() or request.form.get("phone", "").strip()
        if not phone_mobile:
            flash("Укажите мобильный телефон.", "danger")
            return redirect(url_for("auth.register"))

        password = request.form.get("password", "")
        if len(password) < 8:
            flash("Пароль должен быть не короче 8 символов.", "danger")
            return redirect(url_for("auth.register"))
        user = User(
            email=email,
            full_name=request.form.get("full_name", "").strip(),
            position=request.form.get("position", "").strip(),
            phone=phone_mobile,
            phone_work=(request.form.get("phone_work") or "").strip() or None,
            phone_extension=(request.form.get("phone_extension") or "").strip() or None,
            role="customer",
            contract_id=contract.id,
            organization_id=contract.organization_id,
            pd_consent_at=utcnow(),
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()
        from servicesystem.services.directory_sync import create_contact_from_user

        create_contact_from_user(user, author_id=user.id)
        log_audit(
            user.id,
            "register",
            "user",
            user.id,
            f"contract={contract.number}, org={contract.organization.name}, email={email}",
        )
        db.session.commit()
        session.pop("master_contract_id", None)
        flash("Регистрация успешна. Войдите по персональному логину.", "success")
        return redirect(url_for("auth.login"))

    return render_template(
        "auth/register.html",
        contract=contract,
        org_name=contract.organization.name,
    )


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    log_audit(current_user.id, "logout")
    db.session.commit()
    logout_user()
    return redirect(url_for("auth.login"))


@bp.route("/privacy")
def privacy():
    return render_template("auth/privacy.html")
