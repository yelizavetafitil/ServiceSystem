"""Бизнес-логика проектов и задач (ТЗ 1–4)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import or_

from servicesystem.extensions import db
from servicesystem.models import Contract, Ticket, User
import uuid

from flask import current_app

from servicesystem.project_management.models import (
    Project,
    ProjectCalendarEvent,
    ProjectMember,
    ProjectStage,
    ProjectTask,
    ProjectTaskAttachment,
    ProjectTaskCollaborator,
    ProjectTaskLink,
    TASK_KANBAN_COLUMNS,
)
from servicesystem.services.storage import get_storage

PROJECT_FILE_MAX_BYTES = 100 * 1024 * 1024


def ensure_support_project(contract: Contract) -> Project:
    """ТЗ 1.9: проект техподдержки = договор."""
    proj = Project.query.filter_by(contract_id=contract.id, is_support_project=True).first()
    if proj:
        return proj
    proj = Project(
        contract_id=contract.id,
        name=f"Техподдержка — {contract.number}",
        is_support_project=True,
        planned_start=contract.signed_at,
        deadline=contract.service_end_date,
    )
    db.session.add(proj)
    db.session.flush()
    return proj


def sync_task_from_ticket(ticket: Ticket, *, kanban_status: str | None = None) -> ProjectTask:
    """ТЗ 3.1–3.2: тикет → задача на Kanban."""
    from sqlalchemy.exc import IntegrityError

    # Ищем по ticket_id явно: backref может быть ещё не подхвачен после assign_hook в том же запросе
    task = ProjectTask.query.filter_by(ticket_id=ticket.id).first()
    if not task and ticket.project_task:
        task = ticket.project_task
    if not task:
        proj = ensure_support_project(ticket.contract)
        priority = ticket.priority
        if priority >= 3:
            priority = max(priority, 3)
        task = ProjectTask(
            project_id=proj.id,
            ticket_id=ticket.id,
            title=f"Заявка {ticket.number}: {ticket.subject}",
            description=ticket.description_md,
            priority=priority,
            kanban_status="todo",
            gantt_sort=next_gantt_sort(proj.id),
            assignee_id=ticket.executor_id,
            due_date=ticket.resolution_deadline.date() if ticket.resolution_deadline else None,
            created_by_id=ticket.auditor_id or ticket.author_id,
        )
        db.session.add(task)
        try:
            with db.session.begin_nested():
                db.session.flush()
        except IntegrityError:
            # Гонка/повторный sync: задача с этим ticket_id уже есть
            task = ProjectTask.query.filter_by(ticket_id=ticket.id).first()
            if not task:
                raise
    if kanban_status:
        task.kanban_status = kanban_status
    elif ticket.status == "new":
        task.kanban_status = "todo"
    elif ticket.status == "in_progress":
        task.kanban_status = "in_progress"
    elif ticket.status in ("on_review", "ready"):
        task.kanban_status = "review"
    elif ticket.status in ("resolved", "rejected"):
        task.kanban_status = "done"
    if ticket.executor_id:
        task.assignee_id = ticket.executor_id
    if ticket.priority >= 3:
        task.is_critical_path = True
    return task


def on_ticket_created_hook(ticket: Ticket) -> None:
    """Задача в канбане создаётся только после назначения исполнителя (не при создании заявки)."""
    return


def _stage_remark_only_subject(title: str | None) -> str:
    t = (title or "").strip()
    if t.startswith("Замечание:"):
        return t[len("Замечание:") :].strip()
    return t


def _drop_redundant_stage_remark_only_tasks(stage_id: int, subject: str) -> None:
    """Убрать задачу «только проект», если по этапу уже есть заявка с той же темой."""
    subj = (subject or "").strip()[:120]
    if not subj:
        return
    rows = ProjectTask.query.filter(
        ProjectTask.stage_id == stage_id,
        ProjectTask.ticket_id.is_(None),
        ProjectTask.title.like("Замечание:%"),
    ).all()
    for task in rows:
        if _stage_remark_only_subject(task.title) == subj:
            db.session.delete(task)


def create_stage_remark_project_task(stage: ProjectStage, ticket: Ticket) -> ProjectTask:
    """Заявка-замечание по этапу — задача в проекте этапа, не в «техподдержке» договора куратора."""
    if not stage or not stage.project_id:
        raise ValueError("no_project")
    existing = ProjectTask.query.filter_by(ticket_id=ticket.id).first()
    if existing:
        if existing.project_id != stage.project_id:
            existing.project_id = stage.project_id
        if stage.id and existing.stage_id != stage.id:
            existing.stage_id = stage.id
        _drop_redundant_stage_remark_only_tasks(stage.id, ticket.subject or "")
        return existing
    priority = ticket.priority
    if priority >= 3:
        priority = max(priority, 3)
    task = ProjectTask(
        project_id=stage.project_id,
        stage_id=stage.id,
        ticket_id=ticket.id,
        title=f"Заявка {ticket.number}: {ticket.subject}",
        description=ticket.description_md,
        priority=priority,
        kanban_status="todo",
        gantt_sort=next_gantt_sort(stage.project_id),
        assignee_id=ticket.executor_id,
        due_date=ticket.resolution_deadline.date() if ticket.resolution_deadline else None,
        created_by_id=ticket.auditor_id or ticket.author_id,
    )
    db.session.add(task)
    db.session.flush()
    _drop_redundant_stage_remark_only_tasks(stage.id, ticket.subject or "")
    return task


def create_stage_remark_project_task_only(
    stage: ProjectStage,
    subject: str,
    description: str,
    *,
    priority: int,
    author_id: int,
) -> ProjectTask:
    """Замечание по этапу без договора проекта — задача в проекте, без заявки SLA."""
    if not stage or not stage.project_id:
        raise ValueError("no_project")
    subj = (subject or "").strip()[:120] or "Замечание по этапу"
    body = (description or "").strip()
    pr = max(1, min(4, int(priority or 1)))
    if pr >= 3:
        pr = max(pr, 3)
    assignee_id = None
    if stage.project and stage.project.curator_auditor_id:
        assignee_id = stage.project.curator_auditor_id
    task = ProjectTask(
        project_id=stage.project_id,
        stage_id=stage.id,
        ticket_id=None,
        title=f"Замечание: {subj}",
        description=body,
        priority=pr,
        kanban_status="todo",
        gantt_sort=next_gantt_sort(stage.project_id),
        assignee_id=assignee_id,
        created_by_id=author_id,
    )
    db.session.add(task)
    db.session.flush()
    note = subj if len(subj) <= 200 else subj[:197] + "…"
    if not stage.remarks_note or stage.remarks_note == "Замечания отсутствуют":
        stage.remarks_note = note
    return task


def stage_remark_tasks_by_stage(stage_ids: list[int]) -> dict[int, list]:
    """Задачи-замечания по этапам (заявка или только проект)."""
    if not stage_ids:
        return {}
    from sqlalchemy import or_

    rows = (
        ProjectTask.query.filter(
            ProjectTask.stage_id.in_(stage_ids),
            or_(
                ProjectTask.ticket_id.isnot(None),
                ProjectTask.title.like("Замечание:%"),
            ),
        )
        .order_by(ProjectTask.id)
        .all()
    )
    by_stage: dict[int, list] = {}
    for t in rows:
        by_stage.setdefault(t.stage_id, []).append(t)
    out: dict[int, list] = {}
    for sid, tasks in by_stage.items():
        ticket_subjects = {
            (t.ticket.subject or "").strip()[:120]
            for t in tasks
            if t.ticket_id and getattr(t, "ticket", None)
        }
        filtered: list = []
        for t in tasks:
            if t.ticket_id:
                filtered.append(t)
                continue
            subj = _stage_remark_only_subject(t.title)
            if subj and subj in ticket_subjects:
                continue
            filtered.append(t)
        out[sid] = filtered
    return out


def on_ticket_assign_hook(ticket: Ticket) -> None:
    if not ticket.executor_id:
        return
    task = sync_task_from_ticket(ticket, kanban_status="in_progress")
    sync_calendar_events_for_task(task)


def on_ticket_sync_hook(ticket: Ticket) -> None:
    """Синхронизация Kanban при изменении статуса — только если задача уже есть или есть исполнитель."""
    if not ticket.project_task and not ticket.executor_id:
        return
    task = sync_task_from_ticket(ticket)
    if ticket.priority >= 3:
        task.is_critical_path = True
        task.priority = max(task.priority, ticket.priority)
    if ticket.resolution_deadline:
        task.due_date = ticket.resolution_deadline.date()
    sync_calendar_events_for_task(task)


def task_opens_as_ticket(task: ProjectTask) -> bool:
    """Задача-зеркало заявки всегда открывается в форме тикета (Гант, карточка, ссылки)."""
    return bool(task.ticket_id and task.ticket)


def user_is_project_gip(user: User, project: Project | None) -> bool:
    """ГИП проекта (поле curator_auditor_id); в портале может быть auditor или executor."""
    if not user or not project:
        return False
    return project.curator_auditor_id == user.id


def gip_project_ids_query(user: User):
    return db.session.query(Project.id).filter(Project.curator_auditor_id == user.id)


def user_can_view_gantt(user: User, project: Project | None = None) -> bool:
    """Гант — админ или ГИП конкретного проекта (или хотя бы одного, если project не задан)."""
    if not user:
        return False
    if user.is_admin:
        return True
    if project is not None:
        return user_is_project_gip(user, project)
    return gip_project_ids_query(user).first() is not None


def user_can_view_week_calendar(user: User) -> bool:
    """Просмотр недели и календаря — admin, auditor и executor (без прав на Гант)."""
    return bool(user and (user.is_admin or user.is_auditor or user.is_executor))


def user_can_reschedule_gantt(user: User, task: ProjectTask | None = None) -> bool:
    """Сроки на Ганте — админ или ГИП проекта задачи."""
    if not user or task is None:
        return False
    if user.is_admin:
        return True
    return user_is_project_gip(user, task.project)


def update_customer_curator_window(project: Project) -> None:
    """ТЗ 1.3: куратор-заказчик — роль и «Подключён»; доступ на срок договора.

    Срок доступа = service_end_date договора организации (не дедлайн проекта).
    Дедлайн проекта договор не продлевает — срок задаётся в карточке договора.
    """
    curator = None
    if project.customer_curator_id:
        curator = db.session.get(User, project.customer_curator_id)
    if not curator and getattr(project, "customer_curator", None):
        curator = project.customer_curator

    contract = None
    if curator and curator.contract:
        contract = curator.contract
    elif project.contract:
        contract = project.contract

    # Окно доступа куратора — срок обслуживания по договору
    end = contract.service_end_date if contract and contract.service_end_date else None
    project.customer_curator_active_until = end

    if not curator:
        return

    if curator.role in ("customer", "customer_curator"):
        curator.role = "customer_curator"

    if contract and not curator.contract_id:
        curator.contract_id = contract.id
        if not curator.organization_id:
            curator.organization_id = contract.organization_id

    # «Подключён», пока действует свой или перекрывающий договор организации
    org_id = (
        curator.organization_id
        or (contract.organization_id if contract else None)
        or (project.contract.organization_id if project.contract else None)
    )
    from servicesystem.models import Contract as ContractModel

    if ContractModel.organization_grants_portal_access(org_id):
        curator.is_active = True
    else:
        curator.is_active = False

    # Приостановленный (но не истёкший) договор снова активируем
    if contract and contract.status == "suspended" and not contract.is_expired:
        contract.status = "active_warranty"


def ensure_customer_curator_contract_access(user: User) -> bool:
    """Роль/привязка куратора; вход разрешён при своём или перекрывающем договоре org."""
    if not user or user.role != "customer_curator":
        if not user:
            return False
        return user.covering_portal_contract() is not None

    from servicesystem.project_management.models import Project

    projects = (
        Project.query.filter_by(
            customer_curator_id=user.id, is_active=True, is_template=False, is_archived=False
        )
        .order_by(Project.id)
        .all()
    )
    for proj in projects:
        update_customer_curator_window(proj)

    contract = user.contract
    if not contract and projects:
        contract = projects[0].contract
        if contract:
            user.contract_id = contract.id
            if not user.organization_id:
                user.organization_id = contract.organization_id

    if user.covering_portal_contract() is None:
        user.is_active = False
        return False
    user.is_active = True
    return True


def sync_calendar_events_for_task(task: ProjectTask) -> None:
    """ТЗ 3.2: события в календарях ответственного и соисполнителей."""
    user_ids = set()
    if task.assignee_id:
        user_ids.add(task.assignee_id)
    for c in task.collaborators:
        user_ids.add(c.user_id)
    if not user_ids:
        return
    start = task.start_date or date.today()
    end_d = task.due_date or start
    starts_at = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
    ends_at = datetime.combine(end_d, datetime.max.time().replace(microsecond=0), tzinfo=timezone.utc)
    title = task.title[:255]
    for uid in user_ids:
        ev = ProjectCalendarEvent.query.filter_by(task_id=task.id, user_id=uid).first()
        if not ev:
            ev = ProjectCalendarEvent(task_id=task.id, user_id=uid, title=title)
            db.session.add(ev)
        ev.title = title
        ev.starts_at = starts_at
        ev.ends_at = ends_at


# Подзадача ещё не в «Выполнено»: её надо закрыть, прежде чем закрывать родителя.
_OPEN_SUBTASK_STATUSES = ("todo", "in_progress", "review")


def project_requires_subtasks_first(project: Project | None) -> bool:
    """Галочка снята: задача верхнего уровня ждёт все подзадачи."""
    if project is None:
        return False
    return not bool(getattr(project, "complete_parent_without_subtasks", True))


def _task_blocked_by_open_subtasks(task: ProjectTask) -> bool:
    project = task.project
    if project is None and task.project_id:
        project = db.session.get(Project, task.project_id)
    if not project_requires_subtasks_first(project):
        return False
    return (
        ProjectTask.query.filter(
            ProjectTask.parent_id == task.id,
            ProjectTask.kanban_status.in_(_OPEN_SUBTASK_STATUSES),
        ).first()
        is not None
    )


def _task_has_open_fs_predecessor(task: ProjectTask) -> bool:
    """Незавершённый предшественник «выполнить после» именно у этой задачи."""
    for link in ProjectTaskLink.query.filter_by(to_task_id=task.id, link_type="blocks"):
        src = db.session.get(ProjectTask, link.from_task_id)
        if src and src.kanban_status != "done":
            return True
    for link in ProjectTaskLink.query.filter_by(from_task_id=task.id, link_type="blocked_by"):
        src = db.session.get(ProjectTask, link.to_task_id)
        if src and src.kanban_status != "done":
            return True
    return False


def task_is_completion_blocked(task: ProjectTask) -> bool:
    """ТЗ 1.7: блокирующие связи. Подзадача ждёт, пока не закрыты предшественники родителя.

    Если в проекте снята галочка «без выполнения подзадач», родитель тоже ждёт
    свои незакрытые подзадачи.
    """
    if _task_blocked_by_open_subtasks(task):
        return True
    seen: set[int] = set()
    current: ProjectTask | None = task
    while current is not None and current.id not in seen:
        seen.add(current.id)
        if _task_has_open_fs_predecessor(current):
            return True
        if not current.parent_id:
            return False
        parent = current.parent
        if parent is None:
            parent = db.session.get(ProjectTask, current.parent_id)
        current = parent
    return False


def _fs_predecessor_tasks(task: ProjectTask) -> list[ProjectTask]:
    preds: list[ProjectTask] = []
    for link in ProjectTaskLink.query.filter_by(to_task_id=task.id, link_type="blocks"):
        src = db.session.get(ProjectTask, link.from_task_id)
        if src:
            preds.append(src)
    for link in ProjectTaskLink.query.filter_by(from_task_id=task.id, link_type="blocked_by"):
        src = db.session.get(ProjectTask, link.to_task_id)
        if src:
            preds.append(src)
    return preds


def fs_followers_board_state(task: ProjectTask) -> list[dict]:
    """Последователи и их подзадачи после смены статуса: можно ли снять «В ожидании».

    Канбан рисует колонку на сервере. Без этого списка карточки остаются
    заблокированными, пока страницу не перезагрузят.
    """
    queue = list(_fs_successor_tasks(task))
    seen: set[int] = set()
    out: list[dict] = []
    while queue:
        cur = queue.pop(0)
        if not cur or cur.id in seen:
            continue
        seen.add(cur.id)
        if cur.kanban_status in ("todo", "in_progress"):
            out.append(
                {
                    "id": cur.id,
                    "status": cur.kanban_status,
                    "blocked": task_is_completion_blocked(cur),
                }
            )
        queue.extend(ProjectTask.query.filter_by(parent_id=cur.id).all())
    parent = task.parent
    if parent is None and task.parent_id:
        parent = db.session.get(ProjectTask, task.parent_id)
    while parent and parent.id not in seen:
        seen.add(parent.id)
        if parent.kanban_status in ("todo", "in_progress"):
            out.append(
                {
                    "id": parent.id,
                    "status": parent.kanban_status,
                    "blocked": task_is_completion_blocked(parent),
                }
            )
        parent = parent.parent or (
            db.session.get(ProjectTask, parent.parent_id) if parent.parent_id else None
        )
    return out


def _fs_successor_tasks(task: ProjectTask) -> list[ProjectTask]:
    succs: list[ProjectTask] = []
    for link in ProjectTaskLink.query.filter_by(from_task_id=task.id, link_type="blocks"):
        dst = db.session.get(ProjectTask, link.to_task_id)
        if dst:
            succs.append(dst)
    for link in ProjectTaskLink.query.filter_by(to_task_id=task.id, link_type="blocked_by"):
        dst = db.session.get(ProjectTask, link.from_task_id)
        if dst:
            succs.append(dst)
    return succs


def enforce_task_fs_start(task: ProjectTask) -> bool:
    """FS: начало не раньше дня после предшественника; выходные/праздники пропускаются."""
    from servicesystem.project_management.work_calendar import (
        add_workday_steps,
        project_uses_work_calendar,
        snap_to_workday,
        workday_steps,
    )

    ends = [p.due_date for p in _fs_predecessor_tasks(task) if p.due_date]
    if not ends:
        return _snap_task_dates_to_workdays(task)
    project = task.project
    min_start = max(ends) + timedelta(days=1)
    if project_uses_work_calendar(project):
        min_start = snap_to_workday(min_start, project)
    cur_start = task.start_date or task.due_date
    if cur_start is None:
        task.start_date = min_start
        task.due_date = min_start
        return True
    if cur_start >= min_start:
        # Даже если FS уже соблюдён — сдвинуть с выходного/праздника
        if project_uses_work_calendar(project):
            return _snap_task_dates_to_workdays(task)
        return False
    if task.start_date and task.due_date:
        if project_uses_work_calendar(project):
            duration_days = workday_steps(task.start_date, task.due_date, project)
        else:
            duration_days = max(0, (task.due_date - task.start_date).days)
    else:
        duration_days = 0
    task.start_date = min_start
    if project_uses_work_calendar(project):
        task.due_date = add_workday_steps(min_start, duration_days, project)
    else:
        task.due_date = min_start + timedelta(days=duration_days)
    return True


def apply_move_keeping_workdays(task: ProjectTask, new_start: date | None, new_due: date | None) -> None:
    """Перенос на Ганте: те же трудодни, выходные и праздники перепрыгиваются.

    Новое начало — ближайший рабочий день; окончание = начало + исходная
    длительность в рабочих днях (не календарная длина полоски).
    """
    from servicesystem.project_management.work_calendar import (
        add_workday_steps,
        project_uses_work_calendar,
        snap_to_workday,
        workday_steps,
    )

    old_start = task.start_date or task.due_date
    old_due = task.due_date or task.start_date
    start = new_start or old_start
    due = new_due or old_due
    if start and due and due < start:
        start, due = due, start
    project = task.project
    if (
        project_uses_work_calendar(project)
        and old_start
        and old_due
        and start
    ):
        steps = workday_steps(old_start, old_due, project)
        start = snap_to_workday(start, project)
        task.start_date = start
        task.due_date = add_workday_steps(start, steps, project)
        return
    task.start_date = start
    task.due_date = due
    if task.start_date and not task.due_date:
        task.due_date = task.start_date
    if task.due_date and not task.start_date:
        task.start_date = task.due_date


def _snap_task_dates_to_workdays(task: ProjectTask) -> bool:
    """Если даты попали на выходной/праздник — сдвинуть вперёд на рабочий день."""
    from servicesystem.project_management.work_calendar import (
        add_workday_steps,
        project_uses_work_calendar,
        snap_to_workday,
        workday_steps,
    )

    project = task.project
    if not project_uses_work_calendar(project):
        return False
    changed = False
    old_start, old_due = task.start_date, task.due_date
    if task.start_date and task.due_date:
        steps = workday_steps(task.start_date, task.due_date, project)
        new_start = snap_to_workday(task.start_date, project)
        new_due = add_workday_steps(new_start, steps, project)
        new_due = snap_to_workday(new_due, project)
        if new_start != task.start_date or new_due != task.due_date:
            task.start_date = new_start
            task.due_date = new_due
            changed = True
    else:
        if task.start_date:
            ns = snap_to_workday(task.start_date, project)
            if ns != task.start_date:
                task.start_date = ns
                changed = True
        if task.due_date:
            nd = snap_to_workday(task.due_date, project)
            if nd != task.due_date:
                task.due_date = nd
                changed = True
    if task.start_date and task.due_date and task.due_date < task.start_date:
        task.due_date = task.start_date
        changed = True
    return changed or (old_start, old_due) != (task.start_date, task.due_date)


def _fs_move_task_with_subtree(task: ProjectTask) -> list[int]:
    """FS/snap задачи и сдвиг всех подзадач на тот же delta (как drag на Ганте)."""
    old_start = task.start_date or task.due_date
    if not (enforce_task_fs_start(task) or _snap_task_dates_to_workdays(task)):
        return []
    changed = [task.id]
    sync_calendar_events_for_task(task)
    new_start = task.start_date or task.due_date
    if old_start and new_start:
        delta = (new_start - old_start).days
        if delta:
            for cid in shift_task_subtree(task, delta):
                if cid not in changed:
                    changed.append(cid)
    return changed


def cascade_fs_schedule(root: ProjectTask) -> list[int]:
    """Применить FS к задаче и цепочке последователей. Возвращает id изменённых задач."""
    changed: list[int] = []
    visited: set[int] = set()
    queue: list[ProjectTask] = [root]
    while queue:
        task = queue.pop(0)
        if task.id in visited:
            continue
        visited.add(task.id)
        for tid in _fs_move_task_with_subtree(task):
            if tid not in changed:
                changed.append(tid)
        for pid in expand_ancestors_to_fit(task):
            if pid not in changed:
                changed.append(pid)
        for succ in _fs_successor_tasks(task):
            if succ.id not in visited:
                queue.append(succ)
    return changed


def cascade_fs_successors_only(task: ProjectTask) -> list[int]:
    """Сдвинуть только последователей FS (саму задачу не откатывать к предшественникам/выходным)."""
    changed: list[int] = []
    for succ in _fs_successor_tasks(task):
        changed.extend(cascade_fs_schedule(succ))
    return changed


def cascade_fs_from_task(task: ProjectTask) -> list[int]:
    """После сдвига сроков: подтянуть саму задачу к предшественникам и сдвинуть последователей."""
    changed = list(_fs_move_task_with_subtree(task))
    for succ in _fs_successor_tasks(task):
        for tid in cascade_fs_schedule(succ):
            if tid not in changed:
                changed.append(tid)
    # После FS снова уложить в окна родителя и старт проекта
    if clamp_task_dates(task):
        if task.id not in changed:
            changed.append(task.id)
        sync_calendar_events_for_task(task)
    for child in iter_task_descendants(task):
        if clamp_task_dates(child):
            if child.id not in changed:
                changed.append(child.id)
            sync_calendar_events_for_task(child)
    for pid in expand_ancestors_to_fit(task):
        if pid not in changed:
            changed.append(pid)
    return changed


def parent_date_window(parent: ProjectTask | None) -> tuple[date | None, date | None]:
    """Окно сроков родителя (min_start, max_due) или (None, None)."""
    if not parent:
        return None, None
    p_start = parent.start_date or parent.due_date
    p_due = parent.due_date or parent.start_date
    if not p_start or not p_due:
        return None, None
    if p_due < p_start:
        p_start, p_due = p_due, p_start
    return p_start, p_due


def dates_within_parent(
    start: date | None,
    due: date | None,
    parent: ProjectTask | None,
) -> bool:
    """True, если сроки пустые/без окна родителя или целиком внутри родителя."""
    p_start, p_due = parent_date_window(parent)
    if not p_start or not p_due:
        return True
    if start and (start < p_start or start > p_due):
        return False
    if due and (due < p_start or due > p_due):
        return False
    return True


def clamp_dates_to_parent(
    start: date | None,
    due: date | None,
    parent: ProjectTask | None,
    project: Project | None = None,
) -> tuple[date | None, date | None]:
    """Подрезать start/due под окно родителя (длительность по возможности сохранить)."""
    from servicesystem.project_management.work_calendar import (
        add_workday_steps,
        project_uses_work_calendar,
        sub_workday_steps,
        workday_steps,
    )

    p_start, p_due = parent_date_window(parent)
    if not p_start or not p_due:
        return start, due
    if start and due and due < start:
        start, due = due, start
    if start is None and due is None:
        return start, due
    if start is None:
        start = due
    if due is None:
        due = start
    assert start is not None and due is not None
    proj = project or (parent.project if parent else None)
    use_wc = project_uses_work_calendar(proj)
    if use_wc:
        span = workday_steps(start, due, proj)
        window = workday_steps(p_start, p_due, proj)
        if span > window:
            return p_start, p_due
        if start < p_start:
            start = p_start
            due = add_workday_steps(start, span, proj)
        if due > p_due:
            due = p_due
            start = sub_workday_steps(due, span, proj)
            if start < p_start:
                start = p_start
        return start, due
    span = max(0, (due - start).days)
    window = max(0, (p_due - p_start).days)
    if span > window:
        return p_start, p_due
    if start < p_start:
        start = p_start
        due = start + timedelta(days=span)
    if due > p_due:
        due = p_due
        start = due - timedelta(days=span)
        if start < p_start:
            start = p_start
    return start, due


def clamp_task_dates_to_parent(task: ProjectTask) -> bool:
    """Уложить сроки задачи в окно родителя. True если изменилось."""
    if not task.parent_id:
        return False
    parent = task.parent
    if parent is None and task.parent_id:
        parent = db.session.get(ProjectTask, task.parent_id)
    project = task.project
    if project is None and task.project_id:
        project = db.session.get(Project, task.project_id)
    old_s, old_d = task.start_date, task.due_date
    ns, nd = clamp_dates_to_parent(task.start_date, task.due_date, parent, project=project)
    if (ns, nd) == (old_s, old_d):
        return False
    task.start_date, task.due_date = ns, nd
    return True


def is_task_ancestor(ancestor: ProjectTask, descendant: ProjectTask) -> bool:
    """True, если ancestor выше descendant в иерархии parent_id."""
    if not ancestor or not descendant or ancestor.id == descendant.id:
        return False
    cur = descendant
    seen: set[int] = set()
    while cur and cur.parent_id:
        if cur.parent_id in seen:
            break
        seen.add(cur.parent_id)
        if cur.parent_id == ancestor.id:
            return True
        cur = cur.parent if cur.parent is not None else db.session.get(ProjectTask, cur.parent_id)
    return False


def tasks_hierarchically_related(a: ProjectTask | None, b: ProjectTask | None) -> bool:
    """Родитель ↔ подзадача (любой глубины): такие пары нельзя связывать FS."""
    if not a or not b or a.id == b.id:
        return False
    return is_task_ancestor(a, b) or is_task_ancestor(b, a)


def forecast_fs_dates_after_predecessor(
    succ: ProjectTask,
    pred: ProjectTask,
) -> tuple[date | None, date | None]:
    """start/due последователя после FS от pred (без записи в БД)."""
    from servicesystem.project_management.work_calendar import (
        add_workday_steps,
        project_uses_work_calendar,
        snap_to_workday,
        workday_steps,
    )

    pred_due = pred.due_date or pred.start_date
    if not pred_due:
        return succ.start_date, succ.due_date
    other_ends = [
        p.due_date
        for p in _fs_predecessor_tasks(succ)
        if p.due_date and p.id != pred.id
    ]
    min_start = max(other_ends + [pred_due]) + timedelta(days=1)
    project = succ.project
    if project_uses_work_calendar(project):
        min_start = snap_to_workday(min_start, project)
    cur_start = succ.start_date or succ.due_date
    if cur_start is None:
        return min_start, min_start
    if cur_start >= min_start:
        return succ.start_date, succ.due_date
    if succ.start_date and succ.due_date:
        if project_uses_work_calendar(project):
            duration_days = workday_steps(succ.start_date, succ.due_date, project)
        else:
            duration_days = max(0, (succ.due_date - succ.start_date).days)
    else:
        duration_days = 0
    new_start = min_start
    if project_uses_work_calendar(project):
        new_due = add_workday_steps(new_start, duration_days, project)
    else:
        new_due = new_start + timedelta(days=duration_days)
    return new_start, new_due


def expand_ancestors_to_fit(task: ProjectTask) -> list[int]:
    """Расширить сроки родителей (вверх по цепочке), чтобы покрыть задачу.

    Нужно после FS между подзадачами: родитель = совокупность подзадач.
    """
    changed: list[int] = []
    cur = task
    guard = 0
    while cur and cur.parent_id and guard < 40:
        guard += 1
        parent = cur.parent if cur.parent is not None else db.session.get(ProjectTask, cur.parent_id)
        if not parent:
            break
        t_start = cur.start_date or cur.due_date
        t_due = cur.due_date or cur.start_date
        if not t_start and not t_due:
            cur = parent
            continue
        dirty = False
        if t_start and (parent.start_date is None or parent.start_date > t_start):
            parent.start_date = t_start
            dirty = True
        if t_due and (parent.due_date is None or parent.due_date < t_due):
            parent.due_date = t_due
            dirty = True
        if parent.start_date and parent.due_date and parent.due_date < parent.start_date:
            parent.due_date = parent.start_date
            dirty = True
        if dirty:
            if parent.id not in changed:
                changed.append(parent.id)
            sync_calendar_events_for_task(parent)
        cur = parent
    return changed


def apply_fs_cascade_and_expand(succ: ProjectTask) -> list[int]:
    """FS-каскад по последователю + расширение родителей под новые сроки."""
    shifted = cascade_fs_schedule(succ)
    ids = list(shifted)
    if succ.id not in ids:
        ids.append(succ.id)
    out = list(shifted)
    for tid in ids:
        t = succ if tid == succ.id else db.session.get(ProjectTask, tid)
        if not t:
            continue
        for pid in expand_ancestors_to_fit(t):
            if pid not in out:
                out.append(pid)
    return out


def fs_link_parent_window_violation(
    pred: ProjectTask,
    succ: ProjectTask,
) -> str | None:
    """
    Перед FS-связью: нельзя выйти за окно проекта.
    Окно родителя не блокирует связь подзадач — после каскада родителя расширяем
    (родитель = совокупность подзадач).
    """
    new_start, new_due = forecast_fs_dates_after_predecessor(succ, pred)
    proj_msg = project_dates_violation_message(new_start, new_due, succ.project)
    if proj_msg:
        return proj_msg
    return None


def project_earliest_start(project: Project | None) -> date | None:
    """Старт проекта — нижняя граница сроков задач."""
    if not project:
        return None
    return getattr(project, "planned_start", None) or None


def project_latest_due(project: Project | None) -> date | None:
    """Крайний срок проекта — верхняя граница сроков задач."""
    if not project:
        return None
    return getattr(project, "deadline", None) or None


def dates_within_project(
    start: date | None,
    due: date | None,
    project: Project | None,
) -> bool:
    """True, если сроки внутри окна проекта (старт…дедлайн)."""
    floor = project_earliest_start(project)
    ceil = project_latest_due(project)
    if floor:
        if start and start < floor:
            return False
        if due and due < floor:
            return False
    if ceil:
        if start and start > ceil:
            return False
        if due and due > ceil:
            return False
    return True


def clamp_dates_to_project(
    start: date | None,
    due: date | None,
    project: Project | None,
) -> tuple[date | None, date | None]:
    """Уложить сроки в окно проекта (не раньше старта, не позже дедлайна)."""
    from servicesystem.project_management.work_calendar import (
        add_workday_steps,
        project_uses_work_calendar,
        sub_workday_steps,
        workday_steps,
    )

    floor = project_earliest_start(project)
    ceil = project_latest_due(project)
    if not floor and not ceil:
        return start, due
    if start and due and due < start:
        start, due = due, start
    if start is None and due is None:
        return start, due
    if start is None:
        start = due
    if due is None:
        due = start
    assert start is not None and due is not None
    use_wc = project_uses_work_calendar(project)
    if use_wc:
        span = workday_steps(start, due, project)
        if floor and start < floor:
            start = floor
            due = add_workday_steps(start, span, project)
        if ceil and due > ceil:
            due = ceil
            start = sub_workday_steps(due, span, project)
            if floor and start < floor:
                start = floor
                due = ceil if ceil >= floor else floor
        if floor and start < floor:
            start = floor
        if ceil and due > ceil:
            due = ceil
        if start > due:
            start = due
        return start, due
    span = max(0, (due - start).days)
    if floor and start < floor:
        start = floor
        due = start + timedelta(days=span)
    if ceil and due > ceil:
        due = ceil
        start = due - timedelta(days=span)
        if floor and start < floor:
            start = floor
            due = ceil if ceil >= floor else floor
        elif start > due:
            start = due
    if floor and start < floor:
        start = floor
    if ceil and due > ceil:
        due = ceil
    if start > due:
        start = due
    return start, due


def clamp_task_dates_to_project(task: ProjectTask) -> bool:
    """Внутри окна проекта. True если изменилось."""
    project = task.project
    if project is None and task.project_id:
        project = db.session.get(Project, task.project_id)
    old_s, old_d = task.start_date, task.due_date
    ns, nd = clamp_dates_to_project(task.start_date, task.due_date, project)
    if (ns, nd) == (old_s, old_d):
        return False
    task.start_date, task.due_date = ns, nd
    return True


def workday_snap_offer(task: ProjectTask) -> dict | None:
    """Если начало или дедлайн на выходном/празднике — сдвинуть на ближайший рабочий.

    Даты задачи уже обновлены. None, если сдвигать нечего.
    """
    before_start, before_due = task.start_date, task.due_date
    if not non_working_dates_message(before_start, before_due, task.project):
        return None
    _snap_task_dates_to_workdays(task)
    after_start, after_due = task.start_date, task.due_date
    if (after_start, after_due) == (before_start, before_due):
        return None

    def _fmt(d: date | None) -> str:
        return d.strftime("%d.%m.%Y") if d else "—"

    return {
        "suggest_start": after_start.isoformat() if after_start else None,
        "suggest_due": after_due.isoformat() if after_due else None,
        "message": (
            f"Срок попадает на нерабочий день ({_fmt(before_start)} — {_fmt(before_due)}). "
            f"Передвинуть на ближайший рабочий: {_fmt(after_start)} — {_fmt(after_due)}?"
        ),
    }


def non_working_dates_message(
    start: date | None,
    due: date | None,
    project: Project | None,
) -> str | None:
    """Предупреждение, если начало/конец на выходном или празднике (без автосдвига)."""
    from servicesystem.project_management.work_calendar import (
        is_non_working_day,
        is_public_holiday,
        is_weekend,
        project_uses_work_calendar,
    )

    if not project_uses_work_calendar(project):
        return None

    def _label(d: date) -> str:
        parts = [d.strftime("%d.%m.%Y")]
        if getattr(project, "skip_weekends", False) and is_weekend(d):
            parts.append("сб" if d.weekday() == 5 else "вс")
        if getattr(project, "skip_public_holidays", False) and is_public_holiday(d):
            parts.append("праздник")
        return " · ".join(parts)

    if start and is_non_working_day(start, project):
        return (
            f"Начало попадает на нерабочий день ({_label(start)}). "
            "Укажите рабочий день — дата не сдвигается автоматически."
        )
    if due and is_non_working_day(due, project):
        return (
            f"Дедлайн попадает на нерабочий день ({_label(due)}). "
            "Укажите рабочий день — дата не сдвигается автоматически."
        )
    return None


def clamp_task_dates(task: ProjectTask, *, snap_workdays: bool = True) -> bool:
    """Родитель + окно проекта (+ рабочие дни, если snap_workdays)."""
    changed = False
    for _ in range(4):
        round_changed = False
        if clamp_task_dates_to_parent(task):
            round_changed = True
        if clamp_task_dates_to_project(task):
            round_changed = True
        if snap_workdays and _snap_task_dates_to_workdays(task):
            round_changed = True
        if round_changed:
            changed = True
        else:
            break
    return changed


def _task_depth(task: ProjectTask, cache: dict[int, int]) -> int:
    """Глубина в иерархии (корень = 0) для порядка snap/clamp."""
    tid = task.id
    if tid in cache:
        return cache[tid]
    depth = 0
    cur = task
    seen: set[int] = set()
    while cur and cur.parent_id and cur.parent_id not in seen:
        seen.add(cur.parent_id)
        depth += 1
        parent = cur.parent
        if parent is None:
            parent = db.session.get(ProjectTask, cur.parent_id)
        cur = parent
        if cur is None:
            break
    cache[tid] = depth
    return depth


def reschedule_project_tasks_to_workdays(project: Project) -> int:
    """
    После включения «не ставить на выходные/праздники» —
    сдвинуть сроки всех задач проекта с нерабочих дней (длительность в трудоднях).
    Родители раньше детей, затем clamp в окна и FS.
    """
    from servicesystem.project_management.work_calendar import project_uses_work_calendar

    if not project or not project_uses_work_calendar(project):
        return 0
    n = 0
    depth_cache: dict[int, int] = {}
    tasks = sorted(
        ProjectTask.query.filter_by(project_id=project.id).all(),
        key=lambda t: (_task_depth(t, depth_cache), gantt_sort_key(t)),
    )
    for task in tasks:
        if _snap_task_dates_to_workdays(task):
            sync_calendar_events_for_task(task)
            n += 1
    # Сначала укладываем в окна (родители уже на рабочих днях)
    for task in tasks:
        if clamp_task_dates(task):
            sync_calendar_events_for_task(task)
            n += 1
    # Подтянуть FS после сдвига с выходных
    for task in tasks:
        cascade_fs_from_task(task)
    return n


def effective_date_window(
    *,
    parent: ProjectTask | None = None,
    project: Project | None = None,
) -> tuple[date | None, date | None]:
    """min/max: max(старт проекта, старт родителя) … min(дедлайн проекта, due родителя)."""
    min_d: date | None = None
    max_d: date | None = None
    p_start, p_due = parent_date_window(parent)
    if p_start:
        min_d = p_start
    if p_due:
        max_d = p_due
    floor = project_earliest_start(project)
    ceil = project_latest_due(project)
    if floor:
        min_d = max(min_d, floor) if min_d else floor
    if ceil:
        max_d = min(max_d, ceil) if max_d else ceil
    if min_d and max_d and max_d < min_d:
        max_d = min_d
    return min_d, max_d


def project_dates_violation_message(
    start: date | None,
    due: date | None,
    project: Project | None,
) -> str | None:
    """Текст ошибки, если сроки вне окна проекта."""
    if dates_within_project(start, due, project):
        return None
    floor = project_earliest_start(project)
    ceil = project_latest_due(project)
    if floor and ((start and start < floor) or (due and due < floor)):
        return f"Нельзя начать задачу раньше старта проекта ({floor.strftime('%d.%m.%Y')})."
    if ceil and ((start and start > ceil) or (due and due > ceil)):
        return f"Нельзя закончить задачу позже крайнего срока проекта ({ceil.strftime('%d.%m.%Y')})."
    return "Сроки задачи должны быть внутри периода проекта."


def iter_task_descendants(task: ProjectTask):
    """Все потомки задачи (BFS)."""
    queue: list[ProjectTask] = list(getattr(task, "subtasks", None) or [])
    if not queue and task.id:
        queue = list(ProjectTask.query.filter_by(parent_id=task.id).all())
    seen: set[int] = set()
    while queue:
        child = queue.pop(0)
        if not child or child.id in seen:
            continue
        seen.add(child.id)
        yield child
        kids = list(getattr(child, "subtasks", None) or [])
        if not kids:
            kids = list(ProjectTask.query.filter_by(parent_id=child.id).all())
        queue.extend(kids)


def shift_task_dates(task: ProjectTask, delta_days: int) -> bool:
    """Сдвинуть start/due на delta календарных дней."""
    if not delta_days:
        return False
    changed = False
    if task.start_date:
        task.start_date = task.start_date + timedelta(days=delta_days)
        changed = True
    if task.due_date:
        task.due_date = task.due_date + timedelta(days=delta_days)
        changed = True
    if task.start_date and task.due_date and task.due_date < task.start_date:
        task.start_date, task.due_date = task.due_date, task.start_date
    if changed:
        sync_task_overdue_days(task)
    return changed


def shift_task_subtree(task: ProjectTask, delta_days: int) -> list[int]:
    """Сдвинуть все подзадачи вместе с родителем (родитель уже сдвинут)."""
    if not delta_days:
        return []
    changed: list[int] = []
    for child in iter_task_descendants(task):
        if shift_task_dates(child, delta_days):
            clamp_task_dates(child)
            sync_calendar_events_for_task(child)
            changed.append(child.id)
    return changed


def default_dates_within_parent(
    parent: ProjectTask | None,
    today: date | None = None,
    *,
    project: Project | None = None,
) -> tuple[date, date]:
    """Дефолт для новой задачи — сегодня, не раньше проекта и внутри родителя."""
    d = today or date.today()
    min_d, max_d = effective_date_window(parent=parent, project=project or (parent.project if parent else None))
    if min_d and d < min_d:
        d = min_d
    if max_d and d > max_d:
        d = max_d
    return d, d


def kanban_sort_key(task: ProjectTask) -> tuple:
    return (-(task.priority or 0), -(1 if task.is_critical_path else 0), task.kanban_sort, task.id)


def gantt_sort_key(task: ProjectTask) -> tuple:
    """Порядок строк на Ганте: ручной gantt_sort, затем id (стабильно по созданию)."""
    return (task.gantt_sort or 0, task.id)


def next_gantt_sort(project_id: int | None) -> int:
    if not project_id:
        return 0
    from sqlalchemy import func

    mx = (
        db.session.query(func.coalesce(func.max(ProjectTask.gantt_sort), 0))
        .filter(ProjectTask.project_id == project_id)
        .scalar()
    )
    return int(mx or 0) + 1


def timer_start(task: ProjectTask, user_id: int) -> None:
    if task.timer_running_since:
        return
    task.timer_running_since = datetime.now(timezone.utc)


def timer_stop(task: ProjectTask, user_id: int) -> int:
    if not task.timer_running_since:
        return 0
    now = datetime.now(timezone.utc)
    delta = int((now - task.timer_running_since).total_seconds())
    task.timer_running_since = None
    task.time_spent_seconds = (task.time_spent_seconds or 0) + delta
    from servicesystem.project_management.models import ProjectTimeLog

    db.session.add(ProjectTimeLog(task_id=task.id, user_id=user_id, seconds=delta))
    return delta


def add_manual_time(task: ProjectTask, user_id: int, hours: float, note: str | None = None) -> None:
    from servicesystem.project_management.models import ProjectTimeLog

    sec = int(hours * 3600)
    if sec <= 0:
        return
    task.time_spent_seconds = (task.time_spent_seconds or 0) + sec
    db.session.add(ProjectTimeLog(task_id=task.id, user_id=user_id, seconds=sec, note=note))


def save_task_attachment(task: ProjectTask, file_obj, uploaded_by_id: int) -> ProjectTaskAttachment:
    storage = get_storage()
    storage.ensure_dir("project_tasks", str(task.id))
    orig = file_obj.filename or "file"
    stored = f"{uuid.uuid4().hex}_{orig}"
    rel = f"project_tasks/{task.id}/{stored}"
    size = storage.save_file(rel, file_obj)
    if size > PROJECT_FILE_MAX_BYTES:
        raise ValueError("file_too_large")
    return ProjectTaskAttachment(
        task_id=task.id,
        original_name=orig[:512],
        stored_name=stored,
        mime_type=getattr(file_obj, "mimetype", None),
        size_bytes=size,
        uploaded_by_id=uploaded_by_id,
    )


def save_stage_attachment(
    stage: ProjectStage,
    file_obj,
    uploaded_by_id: int,
    *,
    kind: str = "report",
):
    from servicesystem.project_management.models import ProjectStageAttachment

    kind = (kind or "report").strip().lower()
    if kind not in ("report", "act"):
        kind = "report"
    storage = get_storage()
    storage.ensure_dir("project_stages", str(stage.id))
    orig = file_obj.filename or "file"
    stored = f"{uuid.uuid4().hex}_{orig}"
    rel = f"project_stages/{stage.id}/{stored}"
    size = storage.save_file(rel, file_obj)
    if size > PROJECT_FILE_MAX_BYTES:
        raise ValueError("file_too_large")
    return ProjectStageAttachment(
        stage_id=stage.id,
        original_name=orig[:512],
        stored_name=stored,
        mime_type=getattr(file_obj, "mimetype", None),
        size_bytes=size,
        kind=kind,
        uploaded_by_id=uploaded_by_id,
    )


def stage_working_days_left(stage: ProjectStage, today: date | None = None) -> int | None:
    """Таймер этапа: рабочие дни до дедлайна (с учётом календаря проекта)."""
    if not stage.deadline:
        return None
    today = today or date.today()
    if stage.deadline < today:
        # просрочка — отрицательное число календарных/рабочих дней
        start, end = stage.deadline, today
        sign = -1
    else:
        start, end = today, stage.deadline
        sign = 1
    from servicesystem.project_management.work_calendar import is_non_working_day

    proj = stage.project
    days = 0
    d = start
    while d < end:
        d += timedelta(days=1)
        if not is_non_working_day(d, proj):
            days += 1
        if (d - start).days > 800:
            break
    return sign * days


def set_stage_acceptance(
    stage: ProjectStage,
    status: str,
    user: User,
) -> None:
    """Приёмка этапа куратором: статусы 1/2/3 из ТЗ ЛК."""
    from servicesystem.project_management.models import STAGE_ACCEPTANCE_STATUSES

    if status not in STAGE_ACCEPTANCE_STATUSES:
        raise ValueError("bad_status")
    stage.acceptance_status = status
    stage.acceptance_at = datetime.now(timezone.utc)
    stage.acceptance_by_id = user.id
    if status == "accepted":
        stage.remarks_note = "Замечания отсутствуют"
    elif status == "accepted_remarks":
        if not stage.remarks_note or stage.remarks_note == "Замечания отсутствуют":
            stage.remarks_note = None
    elif status == "rework":
        if stage.remarks_note == "Замечания отсутствуют":
            stage.remarks_note = None


def stage_tasks_active_count(stage_id: int) -> int:
    """Задачи этапа, ещё не в архиве (для предложения архивации после приёмки)."""
    return (
        ProjectTask.query.filter(
            ProjectTask.stage_id == stage_id,
            ProjectTask.kanban_status != "archived",
        ).count()
    )


def stages_pending_archive_prompt(*, project_id: int | None = None) -> list[dict]:
    """Этапы, принятые куратором, у которых ещё есть незаархивированные задачи."""
    q = ProjectStage.query.filter(
        ProjectStage.acceptance_status.in_(("accepted", "accepted_remarks")),
    )
    if project_id:
        q = q.filter(ProjectStage.project_id == project_id)
    out: list[dict] = []
    for st in q.order_by(ProjectStage.acceptance_at.desc()).limit(30).all():
        n = stage_tasks_active_count(st.id)
        if n <= 0:
            continue
        proj = st.project
        out.append(
            {
                "stage_id": st.id,
                "stage_title": st.title,
                "project_id": st.project_id,
                "project_name": proj.name if proj else "",
                "task_count": n,
                "acceptance_label": st.acceptance_label,
            }
        )
    return out


def archive_stage_tasks(stage: ProjectStage, user: User) -> int:
    """Архивировать все задачи этапа (скрываются с канбана/ганта). Возвращает число."""
    tasks = ProjectTask.query.filter(
        ProjectTask.stage_id == stage.id,
        ProjectTask.kanban_status != "archived",
    ).all()
    n = 0
    for t in tasks:
        move_task_kanban(
            t,
            "archived",
            t.kanban_sort or 0,
            user_id=user.id,
            note=f"Архив после приёмки этапа «{stage.title}»",
            sync_timer=True,
        )
        n += 1
    return n


def restore_stage_tasks(stage: ProjectStage, user: User, *, to_status: str = "done") -> int:
    """Вернуть задачи этапа из архива на доску (по умолчанию в «Выполнено»)."""
    if to_status not in TASK_KANBAN_COLUMNS or to_status == "archived":
        to_status = "done"
    tasks = ProjectTask.query.filter(
        ProjectTask.stage_id == stage.id,
        ProjectTask.kanban_status == "archived",
    ).all()
    n = 0
    for t in tasks:
        move_task_kanban(
            t,
            to_status,
            t.kanban_sort or 0,
            user_id=user.id,
            note=f"Возврат из архива этапа «{stage.title}»",
            sync_timer=False,
        )
        n += 1
    return n


def notify_auditor_stage_acceptance(stage: ProjectStage, status_label: str, curator_name: str = "") -> None:
    proj = stage.project
    auditor = proj.curator_auditor if proj else None
    if not auditor or not auditor.email:
        return
    who = curator_name or (
        stage.acceptance_by.full_name if getattr(stage, "acceptance_by", None) else "—"
    )
    try:
        from servicesystem.services.notify import send_email

        archive_hint = ""
        if status_label and ("Принято" in status_label or "принят" in status_label.lower()):
            archive_hint = (
                "\nПосле приёмки система предложит перенести задачи этапа в архив "
                "(скрываются с канбана и Ганта; при необходимости их можно вернуть)."
            )
        send_email(
            auditor.email,
            f"Приёмка этапа: {stage.title}",
            f"Проект «{proj.name}», этап «{stage.title}»: статус «{status_label}».\n"
            f"Куратор: {who}.{archive_hint}",
        )
    except Exception:
        current_app.logger.exception("stage acceptance notify failed stage=%s", stage.id)


def task_attachment_path(att: ProjectTaskAttachment) -> str:
    return f"project_tasks/{att.task_id}/{att.stored_name}"


def delete_task_attachment(att: ProjectTaskAttachment) -> None:
    rel = task_attachment_path(att)
    try:
        get_storage().delete(rel)
    except Exception:
        pass
    db.session.delete(att)


def list_task_attachments(task_id: int) -> list[ProjectTaskAttachment]:
    return (
        ProjectTaskAttachment.query.filter_by(task_id=task_id)
        .order_by(ProjectTaskAttachment.id.desc())
        .all()
    )


def user_can_delete_task_attachment(user: User, task: ProjectTask, att: ProjectTaskAttachment) -> bool:
    if not user_can_view_task(user, task):
        return False
    if user.is_admin or user_can_edit_task_plan(user, task):
        return True
    if att.verified_at:
        return False
    if att.uploaded_by_id == user.id:
        return True
    return user_can_edit_task(user, task)


def save_project_attachment(project: Project, file_obj, uploaded_by_id: int, *, kind: str = "other"):
    from servicesystem.project_management.models import PROJECT_FILE_KIND_LABELS, ProjectAttachment

    kind = (kind or "other").strip().lower()
    if kind not in PROJECT_FILE_KIND_LABELS:
        kind = "other"
    storage = get_storage()
    storage.ensure_dir("project_files", str(project.id))
    orig = file_obj.filename or "file"
    stored = f"{uuid.uuid4().hex}_{orig}"
    rel = f"project_files/{project.id}/{stored}"
    size = storage.save_file(rel, file_obj)
    if size > PROJECT_FILE_MAX_BYTES:
        raise ValueError("file_too_large")
    return ProjectAttachment(
        project_id=project.id,
        kind=kind,
        original_name=orig[:512],
        stored_name=stored,
        mime_type=getattr(file_obj, "mimetype", None),
        size_bytes=size,
        uploaded_by_id=uploaded_by_id,
    )


def project_attachment_path(att) -> str:
    return f"project_files/{att.project_id}/{att.stored_name}"


def delete_project_attachment(att) -> None:
    rel = project_attachment_path(att)
    try:
        get_storage().delete(rel)
    except Exception:
        pass
    db.session.delete(att)


def stage_attachment_path(att) -> str:
    return f"project_stages/{att.stage_id}/{att.stored_name}"


def delete_stage_attachment(att) -> None:
    rel = stage_attachment_path(att)
    try:
        get_storage().delete(rel)
    except Exception:
        pass
    db.session.delete(att)


def user_can_create_task(user: User, *, parent_id: int | None) -> bool:
    """ТЗ 1.5–1.6: верхний уровень — админ или ГИП проекта; подзадачи — по праву на родителя."""
    if not parent_id:
        return user.is_admin or user_can_edit_task_plan(user, None)
    parent = db.session.get(ProjectTask, parent_id)
    if not parent:
        return False
    return user_can_edit_task(user, parent)


def executors_for_project(project_id: int | None) -> list[User]:
    """Исполнители — участники проекта (project_members), не весь штат."""
    if not project_id:
        return []
    member_ids = db.session.query(ProjectMember.user_id).filter_by(project_id=project_id)
    return (
        User.query.filter(
            User.id.in_(member_ids),
            User.role.in_(("executor", "auditor", "admin")),
            User.is_active.is_(True),
        )
        .order_by(User.full_name)
        .all()
    )


def is_project_member(project_id: int | None, user_id: int | None) -> bool:
    if not project_id or not user_id:
        return False
    return (
        ProjectMember.query.filter_by(project_id=project_id, user_id=user_id).first() is not None
    )


def auditor_project_ids_query(user: User):
    """Проекты аудитора: он ГИП или в команде. Чужие не входят."""
    member_ids = db.session.query(ProjectMember.project_id).filter_by(user_id=user.id)
    return db.session.query(Project.id).filter(
        or_(Project.curator_auditor_id == user.id, Project.id.in_(member_ids))
    )


def limit_projects_query(query, user: User):
    """Админ видит все. Аудитор — только свои."""
    if not user or user.is_admin or not user.is_auditor:
        return query
    return query.filter(Project.id.in_(auditor_project_ids_query(user)))


def user_on_project(user: User, project: Project | None) -> bool:
    """Аудитор состоит в проекте, если назначен ГИПом или участником команды."""
    if not user or not project:
        return False
    if user.is_admin:
        return True
    if not user.is_auditor:
        return False
    if project.curator_auditor_id == user.id:
        return True
    return is_project_member(project.id, user.id)


def user_can_view_custom_field(user: User, field) -> bool:
    vis = field.visibility or "all"
    if vis == "all":
        return True
    if vis == "auditor":
        return user.is_admin or user.is_auditor
    if vis == "staff":
        return user.is_staff
    return False


def gantt_sla_breach(task: ProjectTask, project: Project | None) -> bool:
    if not project or not project.deadline or not task.due_date:
        return False
    return task.due_date > project.deadline


def build_ics_for_user(user: User) -> str:
    """Экспорт ICS (CalDAV-совместимый фид, ТЗ 3.3)."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//ServiceSystem//Projects//RU"]
    events = ProjectCalendarEvent.query.filter_by(user_id=user.id).all()
    for ev in events:
        if not ev.starts_at or not ev.ends_at:
            continue
        def _fmt(dt):
            return dt.strftime("%Y%m%dT%H%M%SZ")

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:project-task-{ev.task_id}-{ev.user_id}@servicesystem",
                f"DTSTART:{_fmt(ev.starts_at)}",
                f"DTEND:{_fmt(ev.ends_at)}",
                f"SUMMARY:{ev.title}",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def maybe_email_task_reminder(user: User, task: ProjectTask, minutes: int) -> None:
    """Дублирование напоминаний на почту (ТЗ 3.3) — при наличии SMTP."""
    if not current_app.config.get("MAIL_ENABLED"):
        return
    try:
        from servicesystem.services.notify import send_email

        send_email(
            user.email,
            f"Напоминание: {task.title}",
            f"Дедлайн задачи: {task.due_date or '—'}",
        )
    except Exception:
        pass


def tasks_for_user_query(user: User, *, project_id: int | None = None, include_completed: bool = False):
    q = ProjectTask.query
    if not include_completed:
        q = q.filter(ProjectTask.kanban_status != "done")
    if project_id:
        q = q.filter(ProjectTask.project_id == project_id)
    if user.is_admin:
        return q
    if user.is_auditor:
        return q.filter(ProjectTask.project_id.in_(auditor_project_ids_query(user)))
    if user.is_executor:
        collab = db.session.query(ProjectTaskCollaborator.task_id).filter_by(user_id=user.id)
        return q.filter(
            or_(
                ProjectTask.assignee_id == user.id,
                ProjectTask.id.in_(collab),
                ProjectTask.created_by_id == user.id,
            )
        )
    if user.role == "customer_curator":
        proj_ids = db.session.query(Project.id).filter_by(customer_curator_id=user.id)
        return q.filter(ProjectTask.project_id.in_(proj_ids))
    return q.filter(ProjectTask.id == -1)


def record_task_status_event(
    task: ProjectTask,
    to_status: str,
    *,
    user_id: int | None = None,
    note: str | None = None,
    from_status: str | None = None,
) -> None:
    """Журнал смены статуса (+ снимок накопленного времени)."""
    from servicesystem.project_management.models import ProjectTaskStatusEvent

    prev = from_status if from_status is not None else task.kanban_status
    if prev == to_status and not note:
        return
    db.session.add(
        ProjectTaskStatusEvent(
            task_id=task.id,
            user_id=user_id,
            from_status=prev,
            to_status=to_status,
            note=(note or None),
            time_spent_snapshot=int(task.time_spent_seconds or 0),
        )
    )


def move_task_kanban(
    task: ProjectTask,
    new_status: str,
    sort: int = 0,
    *,
    user_id: int | None = None,
    note: str | None = None,
    sync_timer: bool = True,
) -> None:
    if new_status not in TASK_KANBAN_COLUMNS:
        raise ValueError("invalid status")
    if new_status in ("done", "review") and task_is_completion_blocked(task):
        raise ValueError("blocked")
    prev = task.kanban_status
    # Таймер: уход из «В работе» / вход в «В работе» (кнопки карточки и DnD)
    if sync_timer and user_id and prev != new_status:
        if prev == "in_progress" and new_status != "in_progress":
            timer_stop(task, user_id)
        if new_status == "in_progress" and prev != "in_progress":
            # старт после смены статуса — ниже
            pass
    task.kanban_status = new_status
    task.kanban_sort = sort
    if new_status == "done":
        task.completed_at = datetime.now(timezone.utc)
    elif prev == "done":
        task.completed_at = None
    if prev != new_status:
        record_task_status_event(
            task, new_status, user_id=user_id, note=note, from_status=prev
        )
    if sync_timer and user_id and prev != new_status and new_status == "in_progress":
        timer_start(task, user_id)


# Матрица соседних переходов (без «через шаг»)
_KANBAN_ADJACENT: dict[str, frozenset[str]] = {
    "todo": frozenset({"in_progress", "rejected", "archived"}),
    "in_progress": frozenset({"todo", "review", "rejected", "archived"}),
    "review": frozenset({"in_progress", "done", "rejected", "archived"}),
    "done": frozenset({"review", "archived"}),
    "rejected": frozenset({"todo", "in_progress", "archived"}),
    "archived": frozenset({"todo", "in_progress", "review", "done", "rejected"}),
}


def task_kanban_board_column(task: ProjectTask) -> str:
    """Колонка на доске: «waiting» — виртуальная для заблокированных (к исполнению / в работе)."""
    if task.kanban_status in ("todo", "in_progress") and task_is_completion_blocked(task):
        return "waiting"
    return task.kanban_status


def normalize_blocked_tasks_to_waiting(tasks: list[ProjectTask], *, user_id: int | None = None) -> int:
    """Заблокированные «В работе» → «К исполнению» (на доске окажутся в «В ожидании»)."""
    n = 0
    for task in tasks:
        if task.kanban_status != "in_progress":
            continue
        if not task_is_completion_blocked(task):
            continue
        move_task_kanban(
            task,
            "todo",
            task.kanban_sort or 0,
            user_id=user_id,
            note="Авто: блокировка — в ожидании",
            sync_timer=True,
        )
        n += 1
    return n


# Исполнитель и свои задачи аудитора (без самопроверки)
_KANBAN_EXEC_TRANSITIONS = frozenset({
    ("todo", "in_progress"),
    ("in_progress", "todo"),
    ("in_progress", "review"),
    ("review", "in_progress"),
})
# Свои задачи аудитора: как исполнитель + самопроверка
_KANBAN_AUDITOR_OWN = _KANBAN_EXEC_TRANSITIONS | frozenset({
    ("review", "done"),
    ("done", "review"),
})
# Чужие задачи аудитора: только верификация / доработка / архив / отклонение с проверки
# (к исполнению ↔ в работе — только смотреть)
_KANBAN_AUDITOR_OTHER = frozenset({
    ("review", "done"),
    ("review", "in_progress"),
    ("done", "review"),
    ("review", "rejected"),
    ("done", "archived"),
    ("rejected", "archived"),
    ("archived", "done"),
    ("archived", "review"),
    ("archived", "todo"),
    ("archived", "in_progress"),
    ("archived", "rejected"),
})


def kanban_task_is_own(user: User, task: ProjectTask) -> bool:
    if not user:
        return False
    if task.assignee_id == user.id or task.created_by_id == user.id:
        return True
    return task.collaborators.filter_by(user_id=user.id).first() is not None


def kanban_transition_allowed(user: User, task: ProjectTask, new_status: str) -> str | None:
    """Проверка DnD/API. None = ок, иначе код ошибки: forbidden / skip / blocked / need_report."""
    if new_status not in TASK_KANBAN_COLUMNS:
        return "bad_status"
    prev = task.kanban_status
    if prev == new_status:
        return None
    if new_status not in _KANBAN_ADJACENT.get(prev, frozenset()):
        return "skip"
    # Заблокированные нельзя брать в работу / закрывать
    if new_status in ("in_progress", "done", "review") and task_is_completion_blocked(task):
        return "blocked"

    is_own = kanban_task_is_own(user, task)

    if user and user.is_admin:
        # Админ — любые соседние переходы
        pass
    elif user and user.is_auditor:
        allowed = _KANBAN_AUDITOR_OWN if is_own else _KANBAN_AUDITOR_OTHER
        if (prev, new_status) not in allowed:
            return "forbidden"
    else:
        # Исполнитель: todo ↔ in_progress ↔ review; в done/rejected/archived сам не тащит
        if (prev, new_status) not in _KANBAN_EXEC_TRANSITIONS:
            return "forbidden"

    if new_status == "review" and not (task.completion_report or "").strip():
        return "need_report"
    return None


def apply_kanban_move(
    user: User,
    task: ProjectTask,
    new_status: str,
    sort: int = 0,
    *,
    force_empty_report: bool = False,
    note: str | None = None,
) -> None:
    err = kanban_transition_allowed(user, task, new_status)
    if err == "need_report" and force_empty_report:
        err = None
    if err:
        raise ValueError(err)
    # Таймер учёта времени включается/останавливается внутри move_task_kanban
    move_task_kanban(
        task,
        new_status,
        sort,
        user_id=user.id if user else None,
        note=note or "Перемещение на канбане",
    )


def build_task_blockers_map(tasks: list[ProjectTask]) -> dict[int, list[ProjectTask]]:
    """Незавершённые FS-предшественники («выполнить после») для карточек канбана.

    Подзадача наследует незакрытых предшественников родителя и предков.
    """
    ids = {t.id for t in tasks if t and t.id}
    if not ids:
        return {}
    from sqlalchemy import and_

    by_id = {t.id: t for t in tasks if t and t.id}
    while True:
        missing = {
            t.parent_id for t in by_id.values() if t.parent_id and t.parent_id not in by_id
        }
        if not missing:
            break
        loaded = ProjectTask.query.filter(ProjectTask.id.in_(missing)).all()
        if not loaded:
            break
        for parent in loaded:
            by_id[parent.id] = parent
    scope_ids = set(by_id)

    links = ProjectTaskLink.query.filter(
        or_(
            and_(
                ProjectTaskLink.to_task_id.in_(scope_ids),
                ProjectTaskLink.link_type == "blocks",
            ),
            and_(
                ProjectTaskLink.from_task_id.in_(scope_ids),
                ProjectTaskLink.link_type == "blocked_by",
            ),
        )
    ).all()
    pairs: list[tuple[int, int]] = []
    pred_ids: set[int] = set()
    for link in links:
        if link.link_type == "blocks":
            pairs.append((link.to_task_id, link.from_task_id))
            pred_ids.add(link.from_task_id)
        else:
            pairs.append((link.from_task_id, link.to_task_id))
            pred_ids.add(link.to_task_id)
    preds = {
        p.id: p
        for p in ProjectTask.query.filter(ProjectTask.id.in_(pred_ids)).all()
    } if pred_ids else {}
    direct: dict[int, list[ProjectTask]] = {i: [] for i in scope_ids}
    direct_seen: dict[int, set[int]] = {i: set() for i in scope_ids}
    for succ_id, pred_id in pairs:
        if succ_id not in direct:
            continue
        p = preds.get(pred_id)
        if not p or p.kanban_status == "done":
            continue
        if pred_id in direct_seen[succ_id]:
            continue
        direct_seen[succ_id].add(pred_id)
        direct[succ_id].append(p)
    out: dict[int, list[ProjectTask]] = {i: list(direct.get(i, [])) for i in ids}
    seen: dict[int, set[int]] = {i: {p.id for p in out[i]} for i in ids}
    for task in tasks:
        if not task or not task.id or not task.parent_id:
            continue
        cur_id = task.parent_id
        guard: set[int] = set()
        while cur_id and cur_id not in guard:
            guard.add(cur_id)
            for pred in direct.get(cur_id, []):
                if pred.id in seen[task.id] or pred.kanban_status == "done":
                    continue
                seen[task.id].add(pred.id)
                out[task.id].append(pred)
            parent = by_id.get(cur_id)
            cur_id = parent.parent_id if parent else None
    strict_ids = {
        p.id
        for p in Project.query.filter(Project.id.in_({t.project_id for t in tasks if t and t.project_id})).all()
        if project_requires_subtasks_first(p)
    } if any(t and t.project_id for t in tasks) else set()
    if strict_ids:
        open_children = ProjectTask.query.filter(
            ProjectTask.parent_id.in_(ids),
            ProjectTask.project_id.in_(strict_ids),
            ProjectTask.kanban_status.in_(_OPEN_SUBTASK_STATUSES),
        ).all()
        for child in open_children:
            bucket = out.get(child.parent_id)
            if bucket is None:
                continue
            seen_ids = seen.get(child.parent_id)
            if seen_ids is not None and child.id in seen_ids:
                continue
            if seen_ids is not None:
                seen_ids.add(child.id)
            bucket.append(child)
    return out


def build_tasks_wbs_map(
    tasks: list[ProjectTask],
    *,
    include_archived: bool = True,
) -> dict[int, str]:
    """Единый WBS проекта (1, 1.1, 2…) — Гант, канбан, дерево и архив.

    Номер считается по всем задачам проекта, включая архив, в порядке gantt_sort.
    Архив только скрывает строку: номера остальных не сдвигаются, в архиве
    остаётся тот же номер. Параметр include_archived сохранён для вызовов
    и на нумерацию не влияет.
    """
    del include_archived
    by_project: dict[int | None, list[ProjectTask]] = {}
    project_ids = {t.project_id for t in tasks if t.project_id}
    if project_ids:
        q = ProjectTask.query.filter(ProjectTask.project_id.in_(project_ids))
        for t in q.all():
            by_project.setdefault(t.project_id, []).append(t)
    for t in tasks:
        if not t.project_id:
            by_project.setdefault(None, []).append(t)
    out: dict[int, str] = {}
    for _pid, group in by_project.items():
        by_id = {t.id: t for t in group}
        children: dict[int | None, list[int]] = {None: []}
        for t in group:
            pid = t.parent_id if t.parent_id in by_id else None
            children.setdefault(pid, []).append(t.id)
        for pid, ids in children.items():
            ids.sort(key=lambda i: gantt_sort_key(by_id[i]))
        visited: set[int] = set()

        def walk(tid: int, parts: list[int]) -> None:
            if tid in visited:
                return
            visited.add(tid)
            out[tid] = ".".join(str(p) for p in parts)
            for j, cid in enumerate(children.get(tid, []), start=1):
                walk(cid, parts + [j])

        roots = children.get(None, [])
        for i, tid in enumerate(roots, start=1):
            walk(tid, [i])
        n_root = len(roots)
        for tid in by_id:
            if tid not in visited:
                n_root += 1
                walk(tid, [n_root])
    return out


_ACTIVE_OVERDUE_STATUSES = ("todo", "in_progress", "review")


def sync_task_overdue_days(task: ProjectTask, *, today: date | None = None) -> bool:
    """Сбросить счётчик просрочки, если дедлайн не просрочен или задача закрыта."""
    today = today or date.today()
    still_overdue = (
        task.kanban_status in _ACTIVE_OVERDUE_STATUSES
        and task.due_date is not None
        and task.due_date < today
    )
    if still_overdue:
        return False
    prev = task.overdue_days or 0
    if prev:
        task.overdue_days = 0
        return True
    return False


def task_overdue_days_visible(task: ProjectTask, *, today: date | None = None) -> int:
    """Просрочка для UI: только при due_date строго раньше сегодня."""
    today = today or date.today()
    if task.kanban_status not in _ACTIVE_OVERDUE_STATUSES:
        return 0
    if not task.due_date or task.due_date >= today:
        return 0
    return task.overdue_days or 0


def rollover_overdue_tasks(*, today: date | None = None) -> int:
    """ТЗ 4.1: перенос просроченных на следующий день + счётчик."""
    from servicesystem.project_management.work_calendar import snap_to_workday

    today = today or date.today()
    moved = 0
    q = ProjectTask.query.filter(
        ProjectTask.due_date.isnot(None),
        ProjectTask.due_date < today,
        ProjectTask.kanban_status.in_(_ACTIVE_OVERDUE_STATUSES),
    )
    for task in q:
        task.overdue_days = (task.overdue_days or 0) + 1
        nxt = today + timedelta(days=1)
        task.due_date = snap_to_workday(nxt, task.project)
        moved += 1
    return moved


def duplicate_task(
    source: ProjectTask,
    *,
    copy_subtasks: bool = True,
    copy_links: bool = False,
    created_by_id: int,
) -> ProjectTask:
    """ТЗ 4.2."""
    clone = ProjectTask(
        project_id=source.project_id,
        stage_id=source.stage_id,
        title=f"{source.title} (копия)",
        description=source.description,
        priority=source.priority,
        kanban_status="todo",
        gantt_sort=next_gantt_sort(source.project_id),
        assignee_id=source.assignee_id,
        start_date=source.start_date,
        due_date=source.due_date,
        created_by_id=created_by_id,
    )
    db.session.add(clone)
    db.session.flush()
    for c in source.collaborators:
        db.session.add(ProjectTaskCollaborator(task_id=clone.id, user_id=c.user_id))
    if copy_subtasks:
        for sub in ProjectTask.query.filter_by(parent_id=source.id):
            child = duplicate_task(sub, copy_subtasks=False, copy_links=False, created_by_id=created_by_id)
            child.parent_id = clone.id
            child.title = sub.title
    if copy_links:
        for link in source.links_out:
            db.session.add(
                ProjectTaskLink(
                    from_task_id=clone.id,
                    to_task_id=link.to_task_id,
                    link_type=link.link_type,
                )
            )
    return clone


def project_from_template(
    template: Project,
    *,
    name: str,
    contract_id: int | None,
    curator_id: int,
    customer_curator_id: int | None = None,
    planned_start=None,
    deadline=None,
    member_ids: list[int] | None = None,
) -> Project:
    """ТЗ 4.3: этапы, поля, задачи (дерево) и связи между задачами."""
    from servicesystem.project_management.models import ProjectCustomField, ProjectTaskLink

    proj = Project(
        contract_id=contract_id,
        name=name,
        description=template.description,
        planned_start=planned_start or template.planned_start,
        deadline=deadline or template.deadline,
        skip_weekends=bool(getattr(template, "skip_weekends", False)),
        skip_public_holidays=bool(getattr(template, "skip_public_holidays", False)),
        complete_parent_without_subtasks=bool(getattr(template, "complete_parent_without_subtasks", True)),
        curator_auditor_id=curator_id,
        customer_curator_id=customer_curator_id,
        template_source_id=template.id,
        is_template=False,
    )
    db.session.add(proj)
    db.session.flush()
    stage_map: dict[int, int] = {}
    for st in template.stages.order_by(ProjectStage.sort_order):
        ns = ProjectStage(
            project_id=proj.id,
            title=st.title,
            deadline=st.deadline,
            cost=st.cost,
            responsible_id=st.responsible_id,
            sort_order=st.sort_order,
        )
        db.session.add(ns)
        db.session.flush()
        stage_map[st.id] = ns.id
    for cf in template.custom_fields.order_by(ProjectCustomField.sort_order):
        db.session.add(
            ProjectCustomField(
                project_id=proj.id,
                name=cf.name,
                field_type=cf.field_type,
                visibility=cf.visibility,
                sort_order=cf.sort_order,
            )
        )
    member_ids_set = set(member_ids or [])
    for m in template.members:
        member_ids_set.add(m.user_id)
    for uid in member_ids_set:
        db.session.add(ProjectMember(project_id=proj.id, user_id=uid, role="executor"))
    task_map: dict[int, int] = {}
    for t in ProjectTask.query.filter_by(project_id=template.id, parent_id=None):
        _clone_task_tree(t, proj.id, stage_map, curator_id, task_map)
    template_task_ids = set(task_map.keys())
    if template_task_ids:
        for link in ProjectTaskLink.query.filter(
            ProjectTaskLink.from_task_id.in_(template_task_ids),
            ProjectTaskLink.to_task_id.in_(template_task_ids),
        ):
            nf, nt = task_map.get(link.from_task_id), task_map.get(link.to_task_id)
            if nf and nt:
                db.session.add(
                    ProjectTaskLink(from_task_id=nf, to_task_id=nt, link_type=link.link_type)
                )
    return proj


def _clone_task_tree(
    task: ProjectTask,
    project_id: int,
    stage_map: dict[int, int],
    creator_id: int,
    task_map: dict[int, int],
) -> ProjectTask:
    nt = ProjectTask(
        project_id=project_id,
        stage_id=stage_map.get(task.stage_id) if task.stage_id else None,
        title=task.title,
        description=task.description,
        priority=task.priority,
        kanban_status="todo",
        assignee_id=task.assignee_id,
        start_date=task.start_date,
        due_date=task.due_date,
        created_by_id=creator_id,
    )
    db.session.add(nt)
    db.session.flush()
    task_map[task.id] = nt.id
    for sub in ProjectTask.query.filter_by(parent_id=task.id):
        child = _clone_task_tree(sub, project_id, stage_map, creator_id, task_map)
        child.parent_id = nt.id
    return nt


def user_can_manage_project(user: User, project: Project) -> bool:
    if user.is_admin:
        return True
    return user_is_project_gip(user, project)


def user_can_delete_project(user: User, project: Project | None = None) -> bool:
    """Удаление — админ; ГИП своего проекта. Шаблоны — админ или любой auditor (legacy)."""
    if not user:
        return False
    if user.is_admin or project is None:
        return True
    if project.is_template:
        return user.is_admin or user.is_auditor
    return user_is_project_gip(user, project)


def count_task_links(task: ProjectTask) -> int:
    """Число входящих и исходящих связей задачи."""
    tid = task.id
    return ProjectTaskLink.query.filter(
        or_(ProjectTaskLink.from_task_id == tid, ProjectTaskLink.to_task_id == tid)
    ).count()


def clear_all_task_links(task: ProjectTask) -> int:
    """Удалить все связи задачи. Возвращает число удалённых."""
    tid = task.id
    n = ProjectTaskLink.query.filter(
        or_(ProjectTaskLink.from_task_id == tid, ProjectTaskLink.to_task_id == tid)
    ).delete(synchronize_session=False)
    return int(n or 0)


def change_task_parent(
    task: ProjectTask,
    new_parent_id: int | None,
    *,
    break_links: bool = False,
) -> tuple[str | None, dict]:
    """
    Сменить родителя: None — отдельная задача верхнего уровня; иначе — подзадача.
    Возвращает (error_code|None, payload). error_code:
      has_links — нужны break_links;
      bad_parent / cycle / same — некорректный родитель.
    """
    extra: dict = {"link_count": count_task_links(task)}
    if new_parent_id is not None:
        try:
            new_parent_id = int(new_parent_id)
        except (TypeError, ValueError):
            return "bad_parent", extra
        if new_parent_id == task.id:
            return "same", extra
        parent = db.session.get(ProjectTask, new_parent_id)
        if not parent or parent.project_id != task.project_id:
            return "bad_parent", extra
        if is_task_ancestor(task, parent):
            return "cycle", {
                **extra,
                "message": "Нельзя сделать родителем свою подзадачу.",
            }
        # уже этот родитель
        if task.parent_id == new_parent_id:
            return None, {**extra, "unchanged": True}
    else:
        if not task.parent_id:
            return None, {**extra, "unchanged": True}

    link_n = int(extra["link_count"] or 0)
    if link_n and not break_links:
        return "has_links", {
            **extra,
            "link_count": link_n,
            "message": "У задачи есть связи. Разорвать?",
        }

    if break_links and link_n:
        cleared = clear_all_task_links(task)
        db.session.flush()
        extra["links_cleared"] = cleared
        extra["link_count"] = 0

    if new_parent_id is None:
        task.parent_id = None
    else:
        parent = db.session.get(ProjectTask, new_parent_id)
        assert parent is not None
        task.parent_id = parent.id
        if parent.stage_id and not task.stage_id:
            task.stage_id = parent.stage_id
        clamp_task_dates(task)
        sync_calendar_events_for_task(task)

    return None, extra


def delete_project(project: Project) -> None:
    """Удалить проект с этапами, задачами и файлами. Заявки заказчика не трогает.

    Коммит делает вызывающий код.
    """
    from servicesystem.models import UserNotification
    from servicesystem.project_management.models import (
        ProjectAttachment,
        ProjectCustomField,
        ProjectStageAttachment,
        ProjectTaskChecklistItem,
        ProjectTaskComment,
        ProjectTaskCustomValue,
        ProjectTaskStatusEvent,
        ProjectTimeLog,
    )

    pid = project.id
    task_ids = [
        tid for (tid,) in db.session.query(ProjectTask.id).filter(ProjectTask.project_id == pid).all()
    ]
    stage_ids = [
        sid for (sid,) in db.session.query(ProjectStage.id).filter(ProjectStage.project_id == pid).all()
    ]
    storage = get_storage()
    for att in ProjectAttachment.query.filter_by(project_id=pid).all():
        try:
            storage.delete(project_attachment_path(att))
        except Exception:
            pass
    ProjectAttachment.query.filter_by(project_id=pid).delete(synchronize_session=False)
    if task_ids:
        for att in ProjectTaskAttachment.query.filter(ProjectTaskAttachment.task_id.in_(task_ids)).all():
            try:
                storage.delete(task_attachment_path(att))
            except Exception:
                pass
    if stage_ids:
        for att in ProjectStageAttachment.query.filter(ProjectStageAttachment.stage_id.in_(stage_ids)).all():
            try:
                storage.delete(stage_attachment_path(att))
            except Exception:
                pass
        ProjectStageAttachment.query.filter(ProjectStageAttachment.stage_id.in_(stage_ids)).delete(
            synchronize_session=False
        )
    if task_ids:
        UserNotification.query.filter(
            UserNotification.entity_type == "task",
            UserNotification.entity_id.in_(task_ids),
        ).delete(synchronize_session=False)
        ProjectTaskLink.query.filter(
            or_(
                ProjectTaskLink.from_task_id.in_(task_ids),
                ProjectTaskLink.to_task_id.in_(task_ids),
            )
        ).delete(synchronize_session=False)
        ProjectCalendarEvent.query.filter(ProjectCalendarEvent.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTaskCollaborator.query.filter(ProjectTaskCollaborator.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTaskAttachment.query.filter(ProjectTaskAttachment.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTaskComment.query.filter(ProjectTaskComment.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTaskCustomValue.query.filter(ProjectTaskCustomValue.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTimeLog.query.filter(ProjectTimeLog.task_id.in_(task_ids)).delete(synchronize_session=False)
        ProjectTaskStatusEvent.query.filter(ProjectTaskStatusEvent.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTaskChecklistItem.query.filter(ProjectTaskChecklistItem.task_id.in_(task_ids)).delete(
            synchronize_session=False
        )
        ProjectTask.query.filter(ProjectTask.id.in_(task_ids)).update(
            {ProjectTask.parent_id: None},
            synchronize_session=False,
        )
        ProjectTask.query.filter(ProjectTask.id.in_(task_ids)).delete(synchronize_session=False)
    ProjectStage.query.filter_by(project_id=pid).delete(synchronize_session=False)
    ProjectMember.query.filter_by(project_id=pid).delete(synchronize_session=False)
    ProjectCustomField.query.filter_by(project_id=pid).delete(synchronize_session=False)
    Project.query.filter(Project.template_source_id == pid).update(
        {Project.template_source_id: None},
        synchronize_session=False,
    )
    db.session.delete(project)


def delete_project_task(task: ProjectTask) -> None:
    """Удалить задачу вместе со связями, событиями календаря и отвязать подзадачи.

    Без явной очистки PostgreSQL/SQLAlchemy падают на NOT NULL у calendar_events
    и на FK входящих links (to_task_id).
    """
    tid = task.id
    ProjectTaskLink.query.filter(
        or_(ProjectTaskLink.from_task_id == tid, ProjectTaskLink.to_task_id == tid)
    ).delete(synchronize_session=False)
    ProjectCalendarEvent.query.filter_by(task_id=tid).delete(synchronize_session=False)
    ProjectTask.query.filter_by(parent_id=tid).update(
        {ProjectTask.parent_id: None},
        synchronize_session=False,
    )
    db.session.delete(task)


def user_can_edit_task(user: User, task: ProjectTask) -> bool:
    if user.is_admin:
        return True
    if user.is_auditor:
        return user_on_project(user, task.project)
    if task.assignee_id == user.id:
        return True
    if task.created_by_id == user.id:
        return True
    return task.collaborators.filter_by(user_id=user.id).first() is not None


def user_can_edit_task_plan(user: User, task: ProjectTask | None = None) -> bool:
    """Планирование (сроки, этап, исполнитель, иерархия и т.д.) — админ или ГИП проекта."""
    if not user:
        return False
    if user.is_admin:
        return True
    if task is None:
        return gip_project_ids_query(user).first() is not None
    return user_is_project_gip(user, task.project)


def user_can_manage_task_links(user: User, task: ProjectTask | None = None) -> bool:
    """Связи между задачами — только ГИП/админ (не исполнители)."""
    return user_can_edit_task_plan(user, task)


def user_can_view_status_journal(user: User) -> bool:
    """Журнал статусов — админ или ГИП хотя бы одного проекта."""
    return bool(user and (user.is_admin or user_can_edit_task_plan(user, None)))


def user_can_link_project_tasks(
    user: User, from_task: ProjectTask | None, to_task: ProjectTask | None
) -> bool:
    """Связь FS/related на Ганте — только ГИП/админ."""
    if not user or not from_task or not to_task:
        return False
    if from_task.project_id != to_task.project_id or not from_task.project_id:
        return False
    return user_can_edit_task_plan(user)


def user_can_delete_task(user: User, task: ProjectTask | None = None) -> bool:
    """Удаление из БД — админ и ГИП проекта. Исполнитель — статус Отклонено/Архив."""
    if not user:
        return False
    if user.is_admin:
        return True
    if task is None:
        return user_can_edit_task_plan(user, None)
    return user_is_project_gip(user, task.project)


def user_can_manage_collaborators(user: User, task: ProjectTask) -> bool:
    """Соисполнители правит только ГИП/админ; исполнитель только видит."""
    return user_can_edit_task_plan(user, task)


def user_can_view_others_time_logs(user: User, project: Project | None = None) -> bool:
    """Чужие тайм-логи — админ или ГИП проекта (или любого, если project не задан)."""
    if not user:
        return False
    if user.is_admin:
        return True
    if project is not None:
        return user_is_project_gip(user, project)
    return gip_project_ids_query(user).first() is not None


def user_can_view_task(user: User, task: ProjectTask) -> bool:
    """Просмотр карточки задачи (ссылки без доступа — неактивны в UI)."""
    if not user or not task:
        return False
    if user.is_admin:
        return True
    if user.is_auditor:
        return user_on_project(user, task.project)
    if user_can_edit_task(user, task):
        return True
    if user.role == "customer_curator" and task.project and task.project.customer_curator_id == user.id:
        return True
    # Исполнитель видит задачи своего проекта (правка — только свои)
    if user.is_executor and task.project_id:
        return (
            ProjectMember.query.filter_by(
                project_id=task.project_id, user_id=user.id
            ).first()
            is not None
        )
    return False
