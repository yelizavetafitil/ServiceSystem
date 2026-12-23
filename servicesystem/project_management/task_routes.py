"""Карточка задачи: файлы, таймер, связи, комментарии (ТЗ 1.5–1.8)."""
from __future__ import annotations

import mimetypes

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from servicesystem.extensions import db
from servicesystem.models import User
from servicesystem.project_management.models import (
    ProjectCustomField,
    ProjectCalendarFeed,
    ProjectStage,
    ProjectTask,
    ProjectTaskAttachment,
    ProjectTaskComment,
    ProjectTaskCustomValue,
    ProjectTaskLink,
    TASK_LINK_TYPES,
)
from servicesystem.project_management.dates import parse_optional_date
from servicesystem.project_management.routes import KANBAN_LABELS, bp
from servicesystem.project_management.services import (
    add_manual_time,
    build_ics_for_user,
    change_task_parent,
    delete_project_task,
    delete_task_attachment,
    save_task_attachment,
    task_attachment_path,
    user_can_create_task,
    user_can_delete_task,
    user_can_delete_task_attachment,
    user_can_manage_collaborators,
    task_is_completion_blocked,
    timer_start,
    timer_stop,
    user_can_edit_task,
    user_can_edit_task_plan,
    user_can_manage_task_links,
    user_can_view_task,
    user_can_view_custom_field,
    sync_calendar_events_for_task,
    move_task_kanban,
    is_project_member,
    cascade_fs_from_task,
)
from servicesystem.services.storage import get_storage


@bp.route("/tasks/<int:tid>", methods=["POST"])
@login_required
def task_update(tid):
    task = db.session.get(ProjectTask, tid) or abort(404)
    if not user_can_edit_task(current_user, task):
        abort(403)
    action = request.form.get("action", "save")
    if action == "delete":
        if not user_can_delete_task(current_user, task):
            flash("Удаление задачи запрещено. Переведите в «Отклонено» или «Архив».", "warning")
            return redirect(url_for("projects.task_detail", tid=tid))
        if task.ticket_id:
            flash("Задача-зеркало заявки не удаляется здесь — закройте или удалите заявку.", "warning")
            return redirect(url_for("tickets.detail", tid=task.ticket_id))
        from servicesystem.project_management.routes import (
            _points_at_task,
            _safe_projects_path,
            _with_back_flag,
            task_return_url,
        )

        dest = None
        for key in ("next", "return_to"):
            cand = _safe_projects_path(request.form.get(key))
            if cand and not _points_at_task(cand, tid):
                dest = _with_back_flag(cand)
                break
        if dest is None:
            dest = task_return_url(task, skip_task_id=tid)
        try:
            delete_project_task(task)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("task delete failed tid=%s", tid)
            flash("Не удалось удалить задачу (связи или календарь). Попробуйте ещё раз.", "danger")
            return redirect(url_for("projects.task_detail", tid=tid))
        flash("Задача удалена.", "success")
        return redirect(dest)
    if action in ("complete", "verify", "rework", "reject", "reopen_review", "uncomplete"):
        report = (request.form.get("completion_report") or "").strip()
        if "completion_report" in request.form:
            task.completion_report = report or None
        force_empty = request.form.get("force_empty_report") == "1"
        can_plan = user_can_edit_task_plan(current_user, task)

        if action == "complete":
            if task_is_completion_blocked(task):
                flash(
                    "Задача заблокирована — сначала завершите предшественников и подзадачи.",
                    "danger",
                )
                return redirect(url_for("projects.task_detail", tid=tid))
            if not (task.completion_report or "").strip() and not force_empty:
                flash(
                    "Отчёт о выполнении пуст. Подтвердите выполнение без отчёта или заполните поле.",
                    "warning",
                )
                return redirect(url_for("projects.task_detail", tid=tid, highlight="report") + "#task-report")
            move_task_kanban(
                task,
                "review",
                task.kanban_sort or 0,
                user_id=current_user.id,
                note="Отправлено на верификацию",
            )
            db.session.commit()
            flash("Задача отправлена на верификацию.", "success")
            return redirect(url_for("projects.task_detail", tid=tid))

        if action == "uncomplete":
            # Исполнитель: снять с верификации → снова в работе
            if task.kanban_status != "review":
                flash("Снять с верификации можно только из статуса «На верификации».", "warning")
                return redirect(url_for("projects.task_detail", tid=tid))
            move_task_kanban(
                task,
                "in_progress",
                task.kanban_sort or 0,
                user_id=current_user.id,
                note="Отменено выполнение / принято в работу",
            )
            db.session.commit()
            flash("Задача снова в работе.", "success")
            return redirect(url_for("projects.task_detail", tid=tid))

        if action == "verify":
            if not can_plan:
                abort(403)
            move_task_kanban(
                task,
                "done",
                task.kanban_sort or 0,
                user_id=current_user.id,
                note="Проверено",
            )
            db.session.commit()
            flash("Задача принята (выполнено).", "success")
            return redirect(url_for("projects.task_detail", tid=tid))

        if action == "reopen_review":
            if not can_plan:
                abort(403)
            move_task_kanban(
                task,
                "review",
                task.kanban_sort or 0,
                user_id=current_user.id,
                note="Возвращено на проверку",
            )
            db.session.commit()
            flash("Задача возвращена на проверку.", "success")
            return redirect(url_for("projects.task_detail", tid=tid))

        if action == "rework":
            if not can_plan:
                abort(403)
            comment = (request.form.get("rework_comment") or "").strip()
            if not comment:
                flash("Укажите комментарий для доработки.", "warning")
                return redirect(url_for("projects.task_detail", tid=tid, highlight="report") + "#task-report")
            task.priority = 4  # самый высший / срочная (красная)
            move_task_kanban(
                task,
                "in_progress",
                task.kanban_sort or 0,
                user_id=current_user.id,
                note=f"На доработку: {comment[:400]}",
            )
            db.session.add(
                ProjectTaskComment(task_id=task.id, user_id=current_user.id, body=f"[На доработку] {comment}")
            )
            from servicesystem.services.inapp_notify import notify_task_assignee

            notify_task_assignee(task, actor_id=current_user.id, reason="rework")
            db.session.commit()
            flash("Задача возвращена в работу как срочная.", "warning")
            return redirect(url_for("projects.task_detail", tid=tid))

        if action == "reject":
            if not can_plan:
                abort(403)
            if not (task.completion_report or "").strip() and not force_empty:
                flash(
                    "Поле отчёта/причины пусто. Подтвердите отклонение без объяснения или заполните поле.",
                    "warning",
                )
                return redirect(url_for("projects.task_detail", tid=tid, highlight="report") + "#task-report")
            move_task_kanban(
                task,
                "rejected",
                task.kanban_sort or 0,
                user_id=current_user.id,
                note="Отклонено (не потребовалось)",
            )
            db.session.commit()
            flash("Задача отклонена.", "success")
            return redirect(url_for("projects.task_detail", tid=tid))
    if action == "timer_start":
        timer_start(task, current_user.id)
        db.session.commit()
        return redirect(url_for("projects.task_detail", tid=tid))
    if action == "timer_stop":
        timer_stop(task, current_user.id)
        db.session.commit()
        return redirect(url_for("projects.task_detail", tid=tid))
    if action == "time_manual":
        import math

        try:
            hrs = float(request.form.get("hours") or 0)
        except (TypeError, ValueError):
            hrs = 0.0
        if not math.isfinite(hrs) or hrs < 0 or hrs > 24 * 31:
            flash("Укажите корректное число часов.", "danger")
            return redirect(url_for("projects.task_detail", tid=tid))
        add_manual_time(task, current_user.id, hrs, request.form.get("note"))
        db.session.commit()
        flash("Время учтено.", "success")
        return redirect(url_for("projects.task_detail", tid=tid))
    if action == "comment":
        body = (request.form.get("body") or "").strip()
        if body:
            db.session.add(
                ProjectTaskComment(task_id=task.id, user_id=current_user.id, body=body)
            )
            db.session.commit()
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-comments")
    if action == "upload":
        f = request.files.get("file")
        if f and f.filename:
            try:
                att = save_task_attachment(task, f, current_user.id)
                db.session.add(att)
                db.session.commit()
                flash("Файл загружен.", "success")
                return redirect(url_for("projects.task_detail", tid=tid) + "#task-files")
            except ValueError:
                flash("Файл превышает 100 Мб.", "danger")
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-files")
    if action == "link_add":
        if not user_can_manage_task_links(current_user, task):
            abort(403)
        other_id = request.form.get("other_task_id", type=int)
        link_type = request.form.get("link_type") or "related"
        other = db.session.get(ProjectTask, other_id) if other_id else None
        # predecessor / blocked_by → другая задача предшествует текущей (blocks: other → current)
        if link_type in ("predecessor", "blocked_by"):
            from_id, to_id, store_type = other_id, task.id, "blocks"
        elif link_type == "blocks":
            from_id, to_id, store_type = task.id, other_id, "blocks"
        elif link_type == "related":
            from_id, to_id, store_type = task.id, other_id, "related"
        else:
            from_id = to_id = store_type = None
        if not other_id or not other:
            flash("Выберите задачу для связи.", "warning")
        elif other_id == task.id:
            flash("Нельзя связать задачу саму с собой.", "warning")
        elif other.project_id != task.project_id:
            flash("Связь возможна только внутри одного проекта.", "warning")
        elif store_type is None or store_type not in TASK_LINK_TYPES:
            flash("Неверный тип связи.", "warning")
        else:
            from servicesystem.project_management.services import (
                apply_fs_cascade_and_expand,
                fs_link_parent_window_violation,
                tasks_hierarchically_related,
            )

            if tasks_hierarchically_related(task, other):
                flash(
                    "Нельзя связать родительскую задачу с её подзадачей "
                    "(родитель = совокупность подзадач). Связи между подзадачами допустимы.",
                    "warning",
                )
            else:
                pred = db.session.get(ProjectTask, from_id)
                succ = db.session.get(ProjectTask, to_id)
                bound_msg = None
                if store_type == "blocks" and pred and succ:
                    bound_msg = fs_link_parent_window_violation(pred, succ)
                if bound_msg:
                    flash(bound_msg, "warning")
                else:
                    exists = ProjectTaskLink.query.filter_by(
                        from_task_id=from_id, to_task_id=to_id, link_type=store_type
                    ).first()
                    if exists:
                        flash("Такая связь уже есть.", "warning")
                    else:
                        db.session.add(
                            ProjectTaskLink(
                                from_task_id=from_id, to_task_id=to_id, link_type=store_type
                            )
                        )
                        if store_type == "blocks" and succ:
                            apply_fs_cascade_and_expand(succ)
                        db.session.commit()
                        flash("Связь добавлена.", "success")
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-links")
    if action == "link_remove":
        if not user_can_manage_task_links(current_user, task):
            abort(403)
        lid = request.form.get("link_id", type=int)
        link = db.session.get(ProjectTaskLink, lid) if lid else None
        if link and (link.from_task_id == task.id or link.to_task_id == task.id):
            db.session.delete(link)
            db.session.commit()
            flash("Связь удалена.", "success")
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-links")
    if action == "custom_save":
        proj = task.project
        if proj:
            for field in proj.custom_fields:
                if not user_can_view_custom_field(current_user, field):
                    continue
                key = f"cf_{field.id}"
                val = request.form.get(key)
                row = ProjectTaskCustomValue.query.filter_by(task_id=task.id, field_id=field.id).first()
                if not row:
                    row = ProjectTaskCustomValue(task_id=task.id, field_id=field.id)
                    db.session.add(row)
                row.value_text = val
        db.session.commit()
        flash("Доп. поля сохранены.", "success")
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-custom")

    if action == "checklist_add":
        from sqlalchemy import func

        from servicesystem.project_management.models import ProjectTaskChecklistItem

        wants_json = _hierarchy_wants_json()
        title = (request.form.get("checklist_title") or "").strip()
        if not title:
            if wants_json:
                return jsonify({"ok": False, "error": "empty", "message": "Введите текст пункта."}), 400
            return redirect(url_for("projects.task_detail", tid=tid) + "#task-checklist")
        max_ord = (
            db.session.query(func.coalesce(func.max(ProjectTaskChecklistItem.sort_order), 0))
            .filter(ProjectTaskChecklistItem.task_id == task.id)
            .scalar()
        )
        item = ProjectTaskChecklistItem(
            task_id=task.id,
            title=title[:512],
            sort_order=int(max_ord or 0) + 1,
            created_by_id=current_user.id,
        )
        db.session.add(item)
        db.session.commit()
        if wants_json:
            return jsonify(
                {
                    "ok": True,
                    "action": "add",
                    "item": {"id": item.id, "title": item.title, "is_done": bool(item.is_done)},
                }
            )
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-checklist")

    if action == "checklist_toggle":
        from servicesystem.project_management.models import ProjectTaskChecklistItem

        wants_json = _hierarchy_wants_json()
        item_id = request.form.get("item_id", type=int)
        item = db.session.get(ProjectTaskChecklistItem, item_id) if item_id else None
        if not item or item.task_id != task.id:
            if wants_json:
                return jsonify({"ok": False, "error": "not_found", "message": "Пункт не найден."}), 404
            return redirect(url_for("projects.task_detail", tid=tid) + "#task-checklist")
        item.is_done = not bool(item.is_done)
        db.session.commit()
        if wants_json:
            return jsonify(
                {
                    "ok": True,
                    "action": "toggle",
                    "item": {"id": item.id, "title": item.title, "is_done": bool(item.is_done)},
                }
            )
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-checklist")

    if action == "checklist_delete":
        from servicesystem.project_management.models import ProjectTaskChecklistItem

        wants_json = _hierarchy_wants_json()
        item_id = request.form.get("item_id", type=int)
        item = db.session.get(ProjectTaskChecklistItem, item_id) if item_id else None
        if not item or item.task_id != task.id:
            if wants_json:
                return jsonify({"ok": False, "error": "not_found", "message": "Пункт не найден."}), 404
            return redirect(url_for("projects.task_detail", tid=tid) + "#task-checklist")
        deleted_id = item.id
        db.session.delete(item)
        db.session.commit()
        if wants_json:
            return jsonify({"ok": True, "action": "delete", "item": {"id": deleted_id}})
        return redirect(url_for("projects.task_detail", tid=tid) + "#task-checklist")

    from servicesystem.project_management.models import TASK_KANBAN_COLUMNS

    delete_aid = request.form.get("delete_attachment_id", type=int)
    if delete_aid:
        att = db.session.get(ProjectTaskAttachment, delete_aid)
        if att and att.task_id == task.id and user_can_delete_task_attachment(current_user, task, att):
            delete_task_attachment(att)
            db.session.commit()
            flash("Вложение удалено.", "success")
        return redirect(url_for("projects.task_detail", tid=tid))

    # Контент карточки — исполнитель и ГИП
    task.title = request.form["title"].strip()
    can_plan = user_can_edit_task_plan(current_user, task)
    # Описание — только ГИП; исполнитель пишет отчёт о выполнении
    if can_plan and "description" in request.form:
        task.description = (request.form.get("description") or "").strip() or None
    if "completion_report" in request.form:
        task.completion_report = (request.form.get("completion_report") or "").strip() or None

    plan_form = request.form.get("plan_form") == "1"
    new_status = request.form.get("kanban_status") or task.kanban_status
    if can_plan and plan_form and new_status in TASK_KANBAN_COLUMNS and new_status != task.kanban_status:
        try:
            move_task_kanban(
                task,
                new_status,
                task.kanban_sort or 0,
                user_id=current_user.id,
                note="Смена статуса вручную",
            )
        except ValueError as exc:
            if str(exc) == "blocked":
                flash("Нельзя завершить: задача заблокирована связями.", "danger")
                return redirect(url_for("projects.task_detail", tid=tid))
            raise

    assignee_changed = False
    if can_plan and plan_form:
        task.priority = int(request.form.get("priority") or 2)
        assignee_id = request.form.get("assignee_id", type=int) or None
        if assignee_id and not is_project_member(task.project_id, assignee_id):
            flash("Исполнитель должен быть участником проекта.", "warning")
            return redirect(url_for("projects.task_detail", tid=tid))
        assignee_changed = assignee_id != task.assignee_id
        task.assignee_id = assignee_id
        old_start = task.start_date or task.due_date
        task.due_date = parse_optional_date(request.form.get("due_date"))
        task.start_date = parse_optional_date(request.form.get("start_date"))
        if task.start_date and task.due_date and task.due_date < task.start_date:
            task.start_date, task.due_date = task.due_date, task.start_date
        from servicesystem.project_management.services import (
            clamp_task_dates,
            dates_within_parent,
            non_working_dates_message,
            parent_date_window,
            project_dates_violation_message,
            shift_task_subtree,
            sync_task_overdue_days,
        )

        if task.parent_id:
            parent = task.parent or db.session.get(ProjectTask, task.parent_id)
            if not dates_within_parent(task.start_date, task.due_date, parent):
                p_start, p_due = parent_date_window(parent)
                if p_start and p_due:
                    flash(
                        f"Сроки подзадачи должны быть внутри родителя "
                        f"({p_start.strftime('%d.%m.%Y')} — {p_due.strftime('%d.%m.%Y')}).",
                        "warning",
                    )
                    return redirect(url_for("projects.task_detail", tid=tid))
        proj_msg = project_dates_violation_message(task.start_date, task.due_date, task.project)
        if proj_msg:
            db.session.rollback()
            flash(proj_msg, "warning")
            return redirect(url_for("projects.task_detail", tid=tid))
        nw = non_working_dates_message(task.start_date, task.due_date, task.project)
        if nw:
            db.session.rollback()
            flash(nw, "warning")
            return redirect(url_for("projects.task_detail", tid=tid))
        clamp_task_dates(task)
        sync_task_overdue_days(task)
        new_start = task.start_date or task.due_date
        if old_start and new_start:
            delta = (new_start - old_start).days
            if delta:
                shift_task_subtree(task, delta)
        stage_id = request.form.get("stage_id", type=int)
        if stage_id:
            st = db.session.get(ProjectStage, stage_id)
            if st and st.project_id == task.project_id:
                task.stage_id = stage_id
            else:
                flash("Этап не принадлежит проекту задачи.", "warning")
        elif "stage_id" in request.form:
            task.stage_id = None

    if user_can_manage_collaborators(current_user, task) and request.form.get("collaborators_form") == "1":
        from servicesystem.project_management.models import ProjectTaskCollaborator

        ProjectTaskCollaborator.query.filter_by(task_id=task.id).delete()
        for uid in request.form.getlist("collaborator_ids"):
            try:
                uid_i = int(uid)
            except (TypeError, ValueError):
                continue
            if not uid_i or uid_i == task.assignee_id:
                continue
            if is_project_member(task.project_id, uid_i):
                db.session.add(ProjectTaskCollaborator(task_id=task.id, user_id=uid_i))
    if can_plan and "predecessor_task_id" in request.form:
        from servicesystem.project_management.services import tasks_hierarchically_related

        pred_id = request.form.get("predecessor_task_id", type=int)
        existing = ProjectTaskLink.query.filter_by(to_task_id=task.id, link_type="blocks").all()
        kept = False
        for link in existing:
            if pred_id and link.from_task_id == pred_id and not kept:
                kept = True
            else:
                db.session.delete(link)
        if pred_id and not kept:
            pred = db.session.get(ProjectTask, pred_id)
            if (
                pred
                and pred.project_id == task.project_id
                and pred.id != task.id
                and not tasks_hierarchically_related(pred, task)
            ):
                db.session.add(
                    ProjectTaskLink(from_task_id=pred.id, to_task_id=task.id, link_type="blocks")
                )
            elif pred:
                flash("Эту задачу нельзя поставить предшественником.", "warning")
    for upload in request.files.getlist("attachments"):
        if not upload or not upload.filename:
            continue
        try:
            db.session.add(save_task_attachment(task, upload, current_user.id))
        except ValueError:
            flash(f"«{upload.filename}» превышает 100 Мб и не прикреплён.", "warning")
    sync_calendar_events_for_task(task)
    if can_plan:
        cascade_fs_from_task(task)
    if assignee_changed and task.assignee_id:
        from servicesystem.services.inapp_notify import notify_task_assignee

        notify_task_assignee(task, actor_id=current_user.id, reason="assigned")
    from servicesystem.project_management.services import sync_task_overdue_days

    sync_task_overdue_days(task)
    db.session.commit()
    from servicesystem.project_management.caldav_sync import try_push_task_to_caldav

    try_push_task_to_caldav(task)
    flash("Сохранено.", "success")
    if plan_form:
        from servicesystem.project_management.routes import task_return_url

        return redirect(task_return_url(task))
    return redirect(url_for("projects.task_detail", tid=tid))


@bp.route("/tasks/<int:tid>/files/<int:aid>")
@login_required
def task_file_view(tid, aid):
    task = db.session.get(ProjectTask, tid) or abort(404)
    att = db.session.get(ProjectTaskAttachment, aid) or abort(404)
    if att.task_id != task.id or not user_can_view_task(current_user, task):
        abort(403)
    path = get_storage().read_path(task_attachment_path(att))
    inline = request.args.get("download") != "1"
    mime = att.mime_type or mimetypes.guess_type(att.original_name or "")[0] or "application/octet-stream"
    return send_file(path, mimetype=mime, as_attachment=not inline, download_name=att.original_name)


@bp.route("/tasks/<int:tid>/files/<int:aid>/delete", methods=["POST"])
@login_required
def task_file_delete(tid, aid):
    task = db.session.get(ProjectTask, tid) or abort(404)
    att = db.session.get(ProjectTaskAttachment, aid) or abort(404)
    if att.task_id != task.id or not user_can_delete_task_attachment(current_user, task, att):
        abort(403)
    delete_task_attachment(att)
    db.session.commit()
    flash("Файл удалён.", "success")
    return redirect(url_for("projects.task_detail", tid=tid) + "#task-files")


@bp.route("/tasks/<int:tid>/files/<int:aid>/verify", methods=["POST"])
@login_required
def task_file_verify(tid, aid):
    task = db.session.get(ProjectTask, tid) or abort(404)
    if not user_can_edit_task_plan(current_user, task):
        abort(403)
    att = db.session.get(ProjectTaskAttachment, aid) or abort(404)
    if att.task_id != task.id:
        abort(404)
    from datetime import datetime, timezone

    att.verified_at = datetime.now(timezone.utc)
    att.verified_by_id = current_user.id
    db.session.commit()
    flash("Файл верифицирован.", "success")
    return redirect(url_for("projects.task_detail", tid=tid) + "#task-files")


@bp.route("/settings/calendar", methods=["GET", "POST"])
@login_required
def calendar_settings():
    if not current_user.is_staff:
        abort(403)
    from servicesystem.project_management.caldav_sync import sync_caldav_feed

    feed = ProjectCalendarFeed.query.filter_by(user_id=current_user.id).first()
    if request.method == "POST":
        action = request.form.get("action", "save")
        if action == "sync_now":
            if not feed:
                flash("Сначала сохраните настройки календаря.", "warning")
                return redirect(url_for("projects.calendar_settings"))
            result = sync_caldav_feed(current_user, feed)
            if result.get("ok"):
                flash(result.get("message") or feed.last_sync_message or "Синхронизация выполнена.", "success")
            else:
                flash(f"Синхронизация: {result.get('error', 'ошибка')}", "danger")
            return redirect(url_for("projects.calendar_settings"))
        if not feed:
            feed = ProjectCalendarFeed(user_id=current_user.id)
            db.session.add(feed)
        feed.provider = request.form.get("provider") or "caldav"
        raw_url = (request.form.get("feed_url") or "").strip()
        if raw_url.lower().startswith("webcal://"):
            raw_url = "https://" + raw_url[9:]
        if raw_url:
            from servicesystem.services.net_guard import assert_public_http_url

            try:
                assert_public_http_url(raw_url)
            except ValueError as exc:
                flash(str(exc), "danger")
                return redirect(url_for("projects.calendar_settings"))
        feed.feed_url = raw_url or None
        feed.caldav_username = (request.form.get("caldav_username") or "").strip() or None
        pwd = (request.form.get("caldav_password") or "").strip()
        if pwd:
            feed.caldav_password = pwd
        feed.sync_enabled = request.form.get("sync_enabled") == "1"
        feed.email_reminders = request.form.get("email_reminders") == "1"
        feed.reminder_minutes = int(request.form.get("reminder_minutes") or 60)
        db.session.commit()
        flash("Настройки календаря сохранены.", "success")
        return redirect(url_for("projects.calendar_settings"))
    from servicesystem.services.public_url import app_external_url

    export_url = app_external_url("projects.calendar_export_ics")
    return render_template(
        "projects/calendar_settings.html",
        feed=feed,
        export_url=export_url,
    )


@bp.route("/calendar/export.ics")
@login_required
def calendar_export_ics():
    if not current_user.is_staff:
        abort(403)
    from flask import Response

    body = build_ics_for_user(current_user)
    return Response(body, mimetype="text/calendar", headers={"Content-Disposition": "attachment; filename=projects.ics"})


@bp.route("/api/tasks/<int:tid>/dates", methods=["POST"])
@login_required
def api_task_dates(tid):
    task = db.session.get(ProjectTask, tid) or abort(404)
    if not user_can_edit_task(current_user, task):
        abort(403)
    data = request.get_json(silent=True) or {}
    if data.get("start_date"):
        task.start_date = parse_optional_date(data["start_date"])
    if data.get("due_date"):
        task.due_date = parse_optional_date(data["due_date"])
    from servicesystem.project_management.services import non_working_dates_message, sync_task_overdue_days

    sync_task_overdue_days(task)
    nw = non_working_dates_message(task.start_date, task.due_date, task.project)
    if nw:
        db.session.rollback()
        return jsonify({"error": "non_working", "message": nw}), 400
    cascade_fs_from_task(task)
    sync_calendar_events_for_task(task)
    db.session.commit()
    from servicesystem.project_management.caldav_sync import try_push_task_to_caldav

    try_push_task_to_caldav(task)
    return jsonify({"ok": True})


def _hierarchy_wants_json() -> bool:
    if request.is_json:
        return True
    accept = (request.accept_mimetypes.best or "") if request.accept_mimetypes else ""
    return "application/json" in (request.headers.get("Accept") or "") or accept == "application/json"


@bp.route("/tasks/<int:tid>/hierarchy", methods=["POST"])
@login_required
def task_hierarchy(tid):
    """Подзадача ↔ отдельная задача. При наличии связей — 409, пока break_links=true."""
    wants_json = _hierarchy_wants_json()
    task = db.session.get(ProjectTask, tid)
    if not task:
        if wants_json:
            return jsonify({"error": "not_found", "message": "Задача не найдена."}), 404
        abort(404)
    if not user_can_edit_task_plan(current_user, task):
        msg = "Менять вложенность может только ГИП."
        if wants_json:
            return jsonify({"error": "forbidden", "message": msg}), 403
        flash(msg, "danger")
        return redirect(url_for("projects.task_detail", tid=tid))

    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict):
        data = {
            "action": request.form.get("action"),
            "parent_id": request.form.get("parent_id"),
            "break_links": request.form.get("break_links"),
        }

    action = (data.get("action") or "").strip().lower()
    raw_break = data.get("break_links")
    if isinstance(raw_break, bool):
        break_links = raw_break
    else:
        break_links = str(raw_break or "").strip().lower() in ("1", "true", "yes", "on")

    if action == "promote" or (action != "attach" and data.get("parent_id") in ("", None) and "parent_id" in data):
        new_parent_id = None
        promote = True
    elif action == "attach" or data.get("parent_id") not in ("", None):
        try:
            new_parent_id = int(data.get("parent_id"))
        except (TypeError, ValueError):
            msg = "Выберите задачу-родителя."
            if not wants_json:
                flash(msg, "warning")
                return redirect(url_for("projects.task_detail", tid=tid))
            return jsonify({"error": "bad_parent", "message": msg}), 400
        promote = False
    else:
        msg = "Укажите действие: сделать отдельной или подзадачей."
        if not wants_json:
            flash(msg, "warning")
            return redirect(url_for("projects.task_detail", tid=tid))
        return jsonify({"error": "bad_request", "message": msg}), 400

    if promote:
        if not user_can_create_task(current_user, parent_id=None):
            msg = "Отдельную задачу верхнего уровня может создать только ГИП."
            if not wants_json:
                flash(msg, "danger")
                return redirect(url_for("projects.task_detail", tid=tid))
            return jsonify({"error": "forbidden", "message": msg}), 403
    else:
        parent = db.session.get(ProjectTask, new_parent_id)
        if not parent or not user_can_edit_task(current_user, parent):
            msg = "Нет прав на выбранного родителя."
            if not wants_json:
                flash(msg, "danger")
                return redirect(url_for("projects.task_detail", tid=tid))
            return jsonify({"error": "forbidden", "message": msg}), 403

    try:
        err, extra = change_task_parent(task, new_parent_id, break_links=break_links)
    except Exception:
        current_app.logger.exception("task_hierarchy failed tid=%s", tid)
        msg = "Ошибка при смене вложенности. Обновите страницу и попробуйте снова."
        if not wants_json:
            flash(msg, "danger")
            return redirect(url_for("projects.task_detail", tid=tid))
        return jsonify({"error": "server", "message": msg}), 500

    if err == "has_links":
        if not wants_json:
            # Форма без JS: повтор с break_links через скрытое поле после confirm
            flash(extra.get("message") or "Сначала разорвите связи задачи.", "warning")
            return redirect(url_for("projects.task_detail", tid=tid))
        return jsonify({"error": "has_links", **extra}), 409
    if err:
        messages = {
            "cycle": extra.get("message") or "Нельзя сделать родителем свою подзадачу.",
            "same": "Нельзя выбрать саму задачу.",
            "bad_parent": "Родитель не найден в этом проекте.",
        }
        msg = messages.get(err) or extra.get("message") or "Ошибка."
        if not wants_json:
            flash(msg, "danger")
            return redirect(url_for("projects.task_detail", tid=tid))
        return jsonify({"error": err, "message": msg}), 400

    db.session.commit()
    if not wants_json:
        if extra.get("unchanged"):
            flash("Вложенность не изменилась.", "info")
        elif promote:
            flash("Задача стала отдельной (верхний уровень).", "success")
        else:
            flash("Задача стала подзадачей.", "success")
        if extra.get("links_cleared"):
            flash(f"Разорвано связей: {extra['links_cleared']}.", "info")
        return redirect(url_for("projects.task_detail", tid=tid))
    return jsonify({
        "ok": True,
        "parent_id": task.parent_id,
        "links_cleared": extra.get("links_cleared") or 0,
        "unchanged": bool(extra.get("unchanged")),
    })
