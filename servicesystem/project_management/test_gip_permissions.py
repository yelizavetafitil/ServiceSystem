"""Проверка прав ГИП / Гант (запуск: python -m servicesystem.project_management.test_gip_permissions)."""
from __future__ import annotations

import uuid

from servicesystem.app_factory import create_app
from servicesystem.extensions import db
from servicesystem.models import User
from flask_login import logout_user

from servicesystem.project_management.check_routes import _delete_project_cascade, _login
from servicesystem.project_management.models import Project, ProjectMember, ProjectTask
from servicesystem.project_management.services import (
    gip_project_ids_query,
    user_can_edit_task_plan,
    user_can_reschedule_gantt,
    user_can_view_gantt,
    user_is_project_gip,
)


def _fail(errors: list[str], msg: str) -> None:
    errors.append(msg)


def test_service_layer(errors: list[str]) -> Project | None:
    admin = User.query.filter_by(email="admin@belnipi.by").first()
    auditor = User.query.filter_by(email="auditor@belnipi.by").first()
    executor = User.query.filter_by(email="executor@belnipi.by").first()
    if not all((admin, auditor, executor)):
        _fail(errors, "need admin/auditor/executor demo users")
        return None

    name = f"__gip_perm_{uuid.uuid4().hex[:10]}"
    proj = Project(name=name, curator_auditor_id=executor.id, is_active=True)
    db.session.add(proj)
    db.session.flush()
    db.session.add(ProjectMember(project_id=proj.id, user_id=executor.id, role="executor"))
    # auditor в команде, но не ГИП (до явной смены curator в тестах ниже)
    db.session.add(ProjectMember(project_id=proj.id, user_id=auditor.id, role="auditor"))
    task = ProjectTask(project_id=proj.id, title="__gip_test_task", kanban_status="todo")
    db.session.add(task)
    db.session.commit()

    if not user_is_project_gip(executor, proj):
        _fail(errors, "executor must be GIP when curator_auditor_id set")
    if user_is_project_gip(auditor, proj):
        _fail(errors, "team auditor must not be GIP unless assigned")
    if not user_can_view_gantt(executor, proj):
        _fail(errors, "GIP executor must view gantt for project")
    if user_can_view_gantt(auditor, proj):
        _fail(errors, "non-GIP auditor must not view gantt for this project")
    if not user_can_view_gantt(executor):
        _fail(errors, "GIP executor must see gantt tab globally")
    if not user_can_edit_task_plan(executor, task):
        _fail(errors, "GIP executor must plan tasks")
    if user_can_edit_task_plan(auditor, task):
        _fail(errors, "non-GIP auditor must not plan tasks on this project")
    if not user_can_reschedule_gantt(executor, task):
        _fail(errors, "GIP executor must reschedule on gantt")
    if user_can_reschedule_gantt(auditor, task):
        _fail(errors, "non-GIP auditor must not reschedule on gantt")
    if not user_can_reschedule_gantt(admin, task):
        _fail(errors, "admin must reschedule on gantt")

    # swap GIP to auditor
    proj.curator_auditor_id = auditor.id
    db.session.commit()
    db.session.refresh(proj)
    if not user_can_view_gantt(auditor, proj):
        _fail(errors, "auditor as assigned GIP must view gantt")
    if user_can_view_gantt(executor, proj):
        _fail(errors, "former GIP executor must lose project gantt")

    gip_ids = {row[0] for row in gip_project_ids_query(auditor).all()}
    if proj.id not in gip_ids:
        _fail(errors, "gip_project_ids_query must include GIP projects")

    proj.curator_auditor_id = executor.id
    db.session.commit()
    db.session.expire_all()
    return proj


def _reset_login(app) -> None:
    with app.test_request_context():
        logout_user()


def test_http_gantt(errors: list[str], proj: Project, client) -> None:
    executor = User.query.filter_by(email="executor@belnipi.by").first()
    auditor = User.query.filter_by(email="auditor@belnipi.by").first()
    assert executor and auditor

    pid = proj.id
    gantt_url = f"/projects/arm?view=gantt&project={pid}"
    app = client.application

    client_ex = app.test_client()
    _login(client_ex, executor.email)
    r_gip = client_ex.get(gantt_url, follow_redirects=False)
    if r_gip.status_code != 200:
        _fail(errors, f"executor GIP gantt expect 200 got {r_gip.status_code}")

    _reset_login(app)
    client_au = app.test_client()
    _login(client_au, auditor.email)
    r_foreign = client_au.get(gantt_url, follow_redirects=False)
    if r_foreign.status_code not in (302, 303):
        gip_uid = db.session.query(Project.curator_auditor_id).filter_by(id=pid).scalar()
        _fail(
            errors,
            f"auditor non-GIP foreign project gantt expect redirect got {r_foreign.status_code} "
            f"(curator_in_db={gip_uid}, auditor_id={auditor.id})",
        )

    db.session.query(Project).filter_by(id=pid).update(
        {Project.curator_auditor_id: auditor.id}
    )
    db.session.commit()
    db.session.expire_all()
    _reset_login(app)
    client_ex2 = app.test_client()
    _login(client_ex2, executor.email)
    r_no = client_ex2.get(gantt_url, follow_redirects=False)
    if r_no.status_code not in (302, 303):
        _fail(errors, f"executor non-GIP gantt expect redirect got {r_no.status_code}")


def main() -> int:
    errors: list[str] = []
    app = create_app()
    with app.app_context():
        client = app.test_client()
        proj = test_service_layer(errors)
        if proj:
            try:
                test_http_gantt(errors, proj, client)
            finally:
                try:
                    _delete_project_cascade(proj)
                except Exception:
                    db.session.rollback()

    if errors:
        print("GIP PERMISSION FAILURES:")
        for e in errors:
            print(" ", e)
        return 1
    print("GIP permissions OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())