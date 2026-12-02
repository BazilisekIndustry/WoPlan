from datetime import date, datetime, timedelta
from html import escape
import csv
from io import StringIO
import logging
import streamlit as st
from models.domain import Dependency, Task, Workplace
from repositories.planner import create_dependency, create_project, create_sample, create_task, create_workplace, delete_task_attachment, download_task_attachment, import_project_samples, list_all_workplaces, list_dependencies, list_project_samples, list_projects, list_task_attachments, list_task_sample_ids, list_tasks, list_workplaces, resolve_task_sample_codes, set_task_samples, set_workplace_active, split_sample, update_sample, update_task_status, upload_task_attachment
from repositories.supabase_repo import client, update_schedule_atomically
from services.calendars import calculate_delay_workdays, calculate_task_end, next_working_day
from services.capacity import monthly_capacity_hours, planned_hours_in_month
from services.conflicts import conflicts, first_available_start
from services.scheduling import dependency_start, move_task, revise_task
from services.projects import current_project_end, project_deadline_delay
from services.plist_pdf import build_plist_pdf
from services.samples import parse_sample_csv, validate_children
from services.views import group_by_project, group_by_workplace, interval_bounds, visible_tasks
from services.task_descriptions import SIZE_OPTIONS, STYLE_OPTIONS, parse_task_description, serialize_task_description

st.set_page_config(page_title="Project Planner", layout="wide")
logger = logging.getLogger(__name__)

def display_date(value) -> str:
    """Format dates consistently for the Czech UI while keeping ISO in storage."""
    if not value:
        return "—"
    day = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
    return day.strftime("%d.%m.%Y")

def streamlit_secret(name: str) -> str | None:
    try:
        return st.secrets.get(name)
    except FileNotFoundError:
        return None

def fail(error):
    logger.exception("Supabase operation failed", exc_info=error)
    message = str(error).lower()
    if "stale_schedule" in message:
        st.error("Jiný uživatel mezitím plán změnil. Obnovte stránku a zkuste to znovu.")
    elif "row-level security" in message or "permission denied" in message:
        st.error("Supabase zápis odmítl. Zkontrolujte, že je váš profil v `public.profiles` opravdu ve roli `admin`.")
    elif "foreign key" in message:
        st.error("Vybraný projekt nebo pracoviště už není dostupné. Obnovte stránku a vyberte jej znovu.")
    elif "duplicate key" in message or "unique" in message or "sample code already exists" in message:
        st.error("Záznam s touto hodnotou již existuje. Použijte jiný název nebo číslo projektu.")
    elif "check constraint" in message or "violates check" in message:
        st.error("Hodnoty neodpovídají pravidlům databáze. Zkontrolujte délku, ZT, hodiny a pracovní dny.")
    else:
        st.error("Změnu se nepodařilo uložit. Žádné změny nebyly provedeny.")
    # Database error detail is useful to an administrator and contains no credentials or traceback.
    if globals().get("role") == "admin":
        error_code = getattr(error, "code", None)
        error_message = getattr(error, "message", None) or str(error)
        with st.expander("Technický detail pro správce"):
            st.code(f"typ: {type(error).__name__}\nkód: {error_code or 'bez kódu'}\nzpráva: {error_message!r}")

def domain(workplace_rows, task_rows, dependency_rows):
    workplaces = {r["id"]: Workplace(r["id"], r["name"], float(r["hours_per_workday"]), frozenset(r["working_days"])) for r in workplace_rows}
    tasks = [Task(r["id"], r["project_id"], r["name"], r["workplace_id"], r["duration_workdays"], date.fromisoformat(r["planned_start"]), date.fromisoformat(r["planned_end"]), r["status"]) for r in task_rows]
    deps = [Dependency(r["predecessor_task_id"], r["successor_task_id"], r["offset_workdays"]) for r in dependency_rows]
    return workplaces, tasks, deps

def render_task_editor(row: dict, *, key_prefix: str) -> None:
    """One complete task-edit workflow, backed by the schedule transaction RPC."""
    task = next(item for item in tasks if item.id == row["id"])
    project_options = {f"{p['project_number']} - {p['name']}": p["id"] for p in projects}
    workplace_options = {workplace.name: workplace.id for workplace in workplaces.values()}
    current_project = next((label for label, value in project_options.items() if value == row["project_id"]), None)
    current_workplace = next((label for label, value in workplace_options.items() if value == row["workplace_id"]), None)
    if not current_project or not current_workplace:
        st.warning("Úkol odkazuje na neaktivní nebo nedostupná data a nelze jej bezpečně upravit.")
        return
    active_samples = list_project_samples(db, str(row["project_id"]), status="active")
    sample_choices = {f"{sample['code']} — {sample.get('description') or sample.get('type') or ''}": sample["id"] for sample in active_samples}
    selected_ids = set(list_task_sample_ids(db, str(row["id"]))) if row.get("sample_scope", "SELECTED") == "SELECTED" else set()
    parent_options = {"Bez parenta": None}
    for candidate in task_rows:
        if str(candidate["project_id"]) == str(row["project_id"]) and str(candidate["id"]) != str(row["id"]):
            parent_options[f"{candidate['name']} · konec {display_date(candidate['planned_end'])}"] = candidate["id"]
    current_parent = next((dep["predecessor_task_id"] for dep in dependency_rows if str(dep["successor_task_id"]) == str(row["id"])), None)
    current_offset = next((int(dep["offset_workdays"]) for dep in dependency_rows if str(dep["successor_task_id"]) == str(row["id"])), 3)
    parent_labels = list(parent_options)
    current_parent_label = next((label for label, value in parent_options.items() if str(value) == str(current_parent)), parent_labels[0])
    description_format = parse_task_description(row.get("description"))
    # These controls intentionally live outside the form.  A form only reruns on
    # submit, which would otherwise leave the multiselect disabled after changing
    # scope until the user saved the whole task.
    scope_labels = {"Všechny aktivní vzorky projektu": "ALL", "Vybrat vzorky": "SELECTED"}
    scope_key = f"task-scope-{key_prefix}-{row['id']}"
    selected_key = f"task-selected-samples-{key_prefix}-{row['id']}"
    selected_scope_label = st.radio("Vzorky", list(scope_labels), index=0 if row.get("sample_scope") == "ALL" else 1, key=scope_key, horizontal=True)
    selected_scope = scope_labels[selected_scope_label]
    selected_labels = st.multiselect("Vybrané vzorky", list(sample_choices), default=[label for label, value in sample_choices.items() if value in selected_ids], disabled=selected_scope == "ALL", key=selected_key, help="Hledejte podle kódu; vybírat lze pouze aktivní vzorky tohoto projektu.")
    st.caption(f"ZT (odvozeno): {len(active_samples) if selected_scope == 'ALL' else len(selected_labels)}")
    attachments = list_task_attachments(db, str(row["id"]))
    attachment_labels = {f"{item['file_name']} · {item['created_at'][:10]} · {str(item['id'])[:8]}": item for item in attachments}
    with st.form(f"task-editor-{key_prefix}-{row['id']}"):
        left, right = st.columns(2)
        name = left.text_input("Název úkolu *", row["name"])
        project_label = left.selectbox("Projekt *", list(project_options), index=list(project_options).index(current_project))
        workplace_label = left.selectbox("Pracoviště *", list(workplace_options), index=list(workplace_options).index(current_workplace))
        duration = left.number_input("Délka (pracovní dny) *", min_value=1, value=int(row["duration_workdays"]))
        parent_label = left.selectbox("Parent úkol", parent_labels, index=parent_labels.index(current_parent_label), help="Výběr je omezený na úkoly stejného projektu.")
        parent_id = parent_options[parent_label]
        planned_start = right.date_input("Plánovaný začátek *", date.fromisoformat(row["planned_start"]), format="DD.MM.YYYY")
        requested_enabled = right.checkbox("Zadat požadovaný termín dokončení", value=bool(row.get("requested_end")))
        requested_end = right.date_input("Požadovaný termín dokončení", date.fromisoformat(row["requested_end"]) if row.get("requested_end") else date.fromisoformat(row["planned_end"]), disabled=not requested_enabled, format="DD.MM.YYYY")
        description = st.text_area("Popis úkolu", description_format["text"], height=150)
        description_style_label = st.selectbox("Styl popisu", list(STYLE_OPTIONS), index=list(STYLE_OPTIONS.values()).index(description_format["style"]))
        description_size_label = st.selectbox("Velikost písma popisu", list(SIZE_OPTIONS), index=list(SIZE_OPTIONS.values()).index(description_format["size"]))
        new_images = st.file_uploader("Obrázky k úkolu (JPG/PNG, max. 10 MB na obrázek)", type=["jpg", "jpeg", "png"], accept_multiple_files=True, key=f"task-images-{key_prefix}-{row['id']}")
        remove_images = st.multiselect("Odebrat obrázky", list(attachment_labels), key=f"remove-task-images-{key_prefix}-{row['id']}")
        submitted = st.form_submit_button("Uložit úkol a aktualizovat plán", type="primary")
    if not submitted:
        return
    if not name.strip():
        st.error("Název úkolu je povinný.")
        return
    target_project_id = str(project_options[project_label])
    parent_project_id = next((str(candidate["project_id"]) for candidate in task_rows if str(candidate["id"]) == str(parent_id)), None)
    if parent_id and parent_project_id != target_project_id:
        st.error("Parent úkol musí být ve stejném projektu jako upravovaný úkol. Zrušte parenta nebo vyberte původní projekt.")
        return
    oversized = [image_file.name for image_file in new_images or [] if image_file.size > 10 * 1024 * 1024]
    if oversized:
        st.error("Obrázek překračuje limit 10 MB: " + ", ".join(oversized))
        return
    try:
        revised_dependencies = [dep for dep in dependencies if dep.successor_task_id != row["id"]]
        if parent_id:
            revised_dependencies.append(Dependency(parent_id, row["id"], current_offset))
        proposal = revise_task(tasks, revised_dependencies, workplaces, row["id"], int(duration), workplace_options[workplace_label], planned_start)
        original = {item.id: item for item in tasks}
        changed = [item for item in proposal if item != original[item.id]]
        root = next(item for item in proposal if item.id == row["id"])
        payload = []
        for item in changed or [root]:
            values = {"id": str(item.id), "planned_start": item.planned_start.isoformat(), "planned_end": item.planned_end.isoformat()}
            if item.id == row["id"]:
                values.update({"duration_workdays": item.duration_workdays, "workplace_id": str(item.workplace_id), "project_id": str(project_options[project_label]), "name": name.strip(), "description": serialize_task_description(description, STYLE_OPTIONS[description_style_label], SIZE_OPTIONS[description_size_label]), "requested_end": requested_end.isoformat() if requested_enabled else ""})
            payload.append(values)
        expected = {str(item["id"]): item["updated_at"] for item in task_rows if str(item["id"]) in {entry["id"] for entry in payload}}
        update_schedule_atomically(db, payload, expected)
        old_parent_ids = [dep["id"] for dep in dependency_rows if str(dep["successor_task_id"]) == str(row["id"])]
        if parent_id != current_parent:
            for dependency_id in old_parent_ids:
                db.table("task_dependencies").delete().eq("id", dependency_id).execute()
            if parent_id:
                create_dependency(db, {"predecessor_task_id": parent_id, "successor_task_id": row["id"], "offset_workdays": 3, "created_by": session.user.id})
        # Association RPC validates project isolation and replaces the selection atomically.
        set_task_samples(db, str(row["id"]), selected_scope, [sample_choices[label] for label in selected_labels])
        for image_file in new_images or []:
            upload_task_attachment(db, str(row["id"]), image_file)
        for label in remove_images:
            delete_task_attachment(db, attachment_labels[label])
        st.success("Úkol i navazující harmonogram byly aktualizovány.")
        st.rerun()
    except Exception as error:
        fail(error)

def horizon_end(day: date) -> date:
    """Calendar-year planning horizon, safe for leap-day dates."""
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


def open_samples_for_project(project_id: str) -> None:
    """Navigation callback used by the compact project sample summary."""
    st.session_state["samples_project_id"] = str(project_id)
    st.session_state["main-navigation"] = "Vzorky"


def shift_dashboard_week(days: int) -> None:
    st.session_state["dashboard_week"] = st.session_state.get("dashboard_week", today) + timedelta(days=days)


def reset_new_task_form() -> None:
    """Clear new-task inputs on the rerun after a successful save."""
    if not st.session_state.pop("new-task-reset-after-save", False):
        return
    for key in ("new-task-name", "new-task-description", "new-task-style", "new-task-size", "new-task-workplace",
                "new-task-duration", "new-task-images", "new-task-start", "new-task-requested-end",
                "new-task-parent", "new-task-offset", "new-task-selected-samples"):
        st.session_state.pop(key, None)
    st.session_state["new-task-scope"] = "Všechny aktivní vzorky projektu"


def render_samples_module() -> None:
    """The canonical UI for sample browsing and administration."""
    st.header("Vzorky")
    project_by_label = {"Všechny projekty": None, **{f"{p['project_number']} – {p['name']}": str(p["id"]) for p in projects}}
    preferred_id = st.session_state.get("samples_project_id")
    labels = list(project_by_label)
    preferred_index = next((i for i, label in enumerate(labels) if project_by_label[label] == preferred_id), 0)
    if preferred_id and st.session_state.get("samples-filter-applied") != preferred_id:
        st.session_state["samples-project"] = labels[preferred_index]
        st.session_state["samples-filter-applied"] = preferred_id
    controls = st.columns([2, 1, 1])
    project_label = controls[0].selectbox("Projekt", labels, index=preferred_index, key="samples-project")
    selected_project_id = project_by_label[project_label]
    selected_project = next((p for p in projects if str(p["id"]) == selected_project_id), None)
    sample_status = controls[1].selectbox("Stav", ["all", "active", "split", "inactive"], format_func=lambda x: {"all": "Vše", "active": "Aktivní", "split": "Rozdělené", "inactive": "Neaktivní"}[x], key="samples-status")
    sample_query = controls[2].text_input("Hledat kód", key="samples-search")
    if not selected_project_id:
        st.info("Pro správu vzorků nejdříve vyberte projekt. Globální zobrazení se záměrně nenačítá kvůli výkonu a izolaci projektů.")
        return
    try:
        project_samples = list_project_samples(db, selected_project_id, status=sample_status, search=sample_query)
    except Exception as error:
        fail(error); return
    sample_types = sorted({sample.get("type") for sample in project_samples if sample.get("type")})
    type_filter = st.selectbox("Typ", ["Všechny typy", *sample_types], key="samples-type")
    if type_filter != "Všechny typy":
        project_samples = [sample for sample in project_samples if sample.get("type") == type_filter]
    st.caption(f"{len(project_samples)} zobrazených vzorků (max. 500; pro větší soubory použijte hledání).")
    st.dataframe([{"Kód": s["code"], "Projekt": selected_project["project_number"] if selected_project else "", "Popis": s.get("description") or "", "Typ": s.get("type") or "", "Stav": s["status"]} for s in project_samples], hide_index=True, use_container_width=True)
    if role == "admin":
        add_col, import_col, export_col = st.columns(3)
        with add_col.expander("+ Přidat vzorek"):
            with st.form(f"add-sample-{selected_project_id}", clear_on_submit=True):
                code = st.text_input("Kód *"); sample_description = st.text_input("Popis"); sample_type = st.text_input("Typ")
                if st.form_submit_button("Přidat vzorek"):
                    try:
                        if not code.strip(): raise ValueError("Kód vzorku je povinný.")
                        create_sample(db, {"project_id": selected_project_id, "code": code.strip(), "description": sample_description.strip() or None, "type": sample_type.strip() or None, "status": "active", "created_by": session.user.id, "updated_by": session.user.id})
                        st.rerun()
                    except Exception as error: fail(error)
        with import_col.expander("Import CSV"):
            uploaded = st.file_uploader("CSV: Code, Description, Type", type="csv", key=f"sample-csv-{selected_project_id}")
            if uploaded:
                try:
                    imported, import_errors = parse_sample_csv(uploaded.getvalue())
                    db_codes = {sample["code"] for sample in list_project_samples(db, selected_project_id, status="all", limit=500)}
                    import_errors += [f"Řádek {row['line']}: kód {row['code']!r} již existuje." for row in imported if row["code"] in db_codes]
                    st.dataframe([{k: v for k, v in row.items() if k != "line"} for row in imported], hide_index=True)
                    if import_errors: st.error("\n".join(import_errors))
                    elif st.button("Potvrdit import", key=f"confirm-import-{selected_project_id}"):
                        import_project_samples(db, selected_project_id, imported); st.rerun()
                except Exception as error: fail(error)
        with export_col:
            csv_output = StringIO(); writer = csv.writer(csv_output); writer.writerow(["Code", "Description", "Type", "Status", "Parent sample code"])
            for sample in list_project_samples(db, selected_project_id, status="all", limit=10000): writer.writerow([sample["code"], sample.get("description") or "", sample.get("type") or "", sample["status"], (sample.get("parent") or {}).get("code") or ""])
            st.download_button("Exportovat CSV", csv_output.getvalue().encode("utf-8-sig"), file_name=f"samples_{selected_project['project_number']}.csv", mime="text/csv")
    if not project_samples:
        return
    detail_code = st.selectbox("Detail vzorku", [sample["code"] for sample in project_samples], key=f"sample-detail-{selected_project_id}")
    detail = next(sample for sample in project_samples if sample["code"] == detail_code)
    with st.expander(f"Vzorek {detail['code']}", expanded=True):
        st.caption(f"Projekt: {selected_project['project_number']} · Typ: {detail.get('type') or '—'} · Stav: {detail['status']}")
        if detail.get("description"): st.write(detail["description"])
        st.caption(f"Rodič: {(detail.get('parent') or {}).get('code') or '—'}")
        if role == "admin":
            with st.form(f"edit-sample-{detail['id']}"):
                edited_code = st.text_input("Kód vzorku", value=detail["code"], disabled=detail["status"] == "split")
                edited_description = st.text_input("Popis", value=detail.get("description") or "")
                edited_type = st.text_input("Typ", value=detail.get("type") or "")
                if st.form_submit_button("Uložit změny"):
                    try:
                        if not edited_code.strip(): raise ValueError("Kód vzorku je povinný.")
                        update_sample(db, str(detail["id"]), {"code": edited_code.strip(), "description": edited_description.strip() or None, "type": edited_type.strip() or None, "updated_by": session.user.id})
                        st.rerun()
                    except Exception as error: fail(error)
        related = db.table("task_samples").select("task_id").eq("sample_id", detail["id"]).execute().data
        related_ids = {str(row["task_id"]) for row in related}
        related_tasks = [row for row in task_rows if str(row["id"]) in related_ids or (
            detail["status"] == "active" and str(row["project_id"]) == selected_project_id and row.get("sample_scope") == "ALL"
        )]
        st.caption("Použito v úkolech: " + (", ".join(row["name"] for row in related_tasks) or "—"))
        if role == "admin" and detail["status"] == "active":
            selectable_tasks = [row for row in task_rows if str(row["project_id"]) == selected_project_id and row.get("sample_scope") != "ALL"]
            if selectable_tasks:
                task_options = {f"{row['name']} ({display_date(row['planned_start'])})": row for row in selectable_tasks}
                task_label = st.selectbox("Přiřadit k úkolu", list(task_options), key=f"assign-task-{detail['id']}")
                if st.button("Přiřadit vzorek", key=f"assign-confirm-{detail['id']}"):
                    try:
                        target = task_options[task_label]
                        selected_ids = list_task_sample_ids(db, str(target["id"]))
                        set_task_samples(db, str(target["id"]), "SELECTED", [*selected_ids, str(detail["id"])])
                        st.rerun()
                    except Exception as error: fail(error)
        if role == "admin" and detail["status"] == "active":
            split_codes = st.text_area("Rozdělit na kódy (jeden na řádek)", key=f"split-codes-{detail['id']}")
            split_description = st.text_input("Výchozí popis", value=detail.get("description") or "", key=f"split-description-{detail['id']}")
            split_type = st.text_input("Výchozí typ", value=detail.get("type") or "", key=f"split-type-{detail['id']}")
            if st.button("Rozdělit vzorek", key=f"split-confirm-{detail['id']}"):
                try:
                    children = validate_children(detail["code"], [{"code": code, "description": split_description, "type": split_type} for code in split_codes.splitlines()])
                    split_sample(db, str(detail["id"]), children); st.rerun()
                except Exception as error: fail(error)
        if role == "admin" and detail["status"] in {"active", "inactive"}:
            action = "Deaktivovat" if detail["status"] == "active" else "Znovu aktivovat"
            if st.button(action, key=f"sample-status-{detail['id']}"):
                try: update_sample(db, str(detail["id"]), {"status": "inactive" if detail["status"] == "active" else "active", "updated_by": session.user.id}); st.rerun()
                except Exception as error: fail(error)

def short_term_buckets(start: date, end: date) -> tuple[str, list[tuple[date, date, str]]]:
    """Adapt timeline detail to the selected interval without changing schedule data."""
    days = (end - start).days + 1
    if days <= 21:
        return "den", [(day, day, day.strftime("%d.%m")) for day in (start + timedelta(days=index) for index in range(days))]
    if days <= 56:
        buckets, cursor = [], start
        while cursor <= end:
            bucket_end = min(cursor + timedelta(days=6), end)
            buckets.append((cursor, bucket_end, f"{cursor:%d.%m} - {bucket_end:%d.%m}"))
            cursor = bucket_end + timedelta(days=1)
        return "týden", buckets
    month_names = ("led", "úno", "bře", "dub", "kvě", "čer", "čvc", "srp", "zář", "říj", "lis", "pro")
    buckets, cursor = [], start
    while cursor <= end:
        next_month = date(cursor.year + (cursor.month == 12), 1 if cursor.month == 12 else cursor.month + 1, 1)
        bucket_end = min(next_month - timedelta(days=1), end)
        buckets.append((cursor, bucket_end, f"{month_names[cursor.month - 1]} {cursor.year}"))
        cursor = bucket_end + timedelta(days=1)
    return "měsíc", buckets

st.title("PROJECT PLANNER")
try:
    db = client(
        access_token=st.session_state.get("access_token"),
        refresh_token=st.session_state.get("refresh_token"),
        url=streamlit_secret("SUPABASE_URL"),
        key=streamlit_secret("SUPABASE_ANON_KEY"),
    )
    session = db.auth.get_session()
except RuntimeError:
    st.info("Doplňte SUPABASE_URL a SUPABASE_ANON_KEY do `.env` nebo Streamlit secrets."); st.stop()
if not session:
    st.subheader("Přihlášení")
    with st.form("login"):
        email = st.text_input("E-mail"); password = st.text_input("Heslo", type="password")
        if st.form_submit_button("Přihlásit"):
            try:
                result = db.auth.sign_in_with_password({"email": email, "password": password}); st.session_state.access_token, st.session_state.refresh_token = result.session.access_token, result.session.refresh_token; st.rerun()
            except Exception: st.error("Přihlášení se nepodařilo.")
    st.stop()
try:
    role = db.table("profiles").select("role").eq("id", session.user.id).single().execute().data["role"]
    workplace_rows, projects, task_rows, dependency_rows = list_workplaces(db), list_projects(db), list_tasks(db), list_dependencies(db)
except Exception:
    st.error("Data se nepodařilo načíst. Zkontrolujte migrace, RLS a profil uživatele."); st.stop()
workplaces, tasks, dependencies = domain(workplace_rows, task_rows, dependency_rows); today = date.today()
conflict_list = conflicts(tasks); conflict_ids = {str(x.first_task_id) for x in conflict_list} | {str(x.second_task_id) for x in conflict_list}
st.sidebar.caption(f"Role: **{role}**")
navigation = ["Dashboard", "Projekty", "Vzorky", "Krátkodobý HMG", "Dlouhodobý výhled"]
if role == "admin": navigation.append("Pracoviště")
page = st.sidebar.radio("Navigace", navigation, key="main-navigation")
if st.sidebar.button("Odhlásit"): db.auth.sign_out(); st.session_state.clear(); st.rerun()

if page == "Dashboard":
    delayed = [t for t in tasks if t.status not in {"completed", "cancelled"} and t.planned_end < today]
    delayed_project_ids = {str(task.project_id) for task in delayed}
    a,b,c,d = st.columns(4)
    a.metric("Aktivní úlohy", sum(t.status in {"planned","in_progress"} for t in tasks))
    b.metric("Zpožděné úlohy", len(delayed))
    c.metric("Zpožděné projekty", len(delayed_project_ids))
    d.metric("Kolize", len(conflict_list))
    if delayed or conflict_list:
        st.warning(f"Vyžaduje pozornost: {len(delayed)} zpožděných úloh, {len(delayed_project_ids)} zpožděných projektů a {len(conflict_list)} kolizí.")

    st.subheader("Týdenní přehled")
    week_controls = st.columns([1, 2, 1, 4])
    week_controls[0].button("← Předchozí týden", on_click=shift_dashboard_week, args=(-7,))
    chosen_day = week_controls[1].date_input("Týden od", value=st.session_state.get("dashboard_week", today), key="dashboard_week", format="DD.MM.YYYY")
    week_start = chosen_day - timedelta(days=chosen_day.weekday())
    week_end = week_start + timedelta(days=6)
    week_controls[2].button("Další týden →", on_click=shift_dashboard_week, args=(7,))
    week_controls[3].caption(f"{week_start:%d.%m.%Y} – {week_end:%d.%m.%Y}")
    weekly_tasks = visible_tasks(task_rows, start=week_start, end=week_end, dependencies=dependency_rows)
    if not weekly_tasks:
        st.info("V tomto týdnu nejsou naplánované žádné aktivní úlohy.")
    else:
        for workplace_name, workplace_tasks in group_by_workplace(weekly_tasks, dependency_rows):
            with st.expander(f"{workplace_name} · {len(workplace_tasks)} úkolů", expanded=True):
                st.dataframe([{
                    "Úkol": row["name"],
                    "Projekt": (row.get("projects") or {}).get("project_number") or "—",
                    "Start": display_date(row.get("planned_start")),
                    "Konec": display_date(row.get("planned_end")),
                    "Stav": row["status"],
                    "Upozornění": "⚠️ zpožděno" if date.fromisoformat(row["planned_end"]) < today and row["status"] not in {"completed", "cancelled"} else ("⚠️ kolize" if str(row["id"]) in conflict_ids else "—"),
                } for row in workplace_tasks], hide_index=True, use_container_width=True)

    if delayed:
        with st.expander(f"Zobrazit zpožděné úkoly ({len(delayed)})"):
            st.dataframe([{
                "Úkol": task.name,
                "Projekt": next((project["project_number"] for project in projects if project["id"] == task.project_id), "—"),
                "Pracoviště": workplaces.get(task.workplace_id).name if workplaces.get(task.workplace_id) else "—",
                "Plánovaný konec": display_date(task.planned_end),
                "Zpoždění": f"{calculate_delay_workdays(task.planned_end, today, workplaces[task.workplace_id])} prac. d" if task.workplace_id in workplaces else "—",
                "Stav": task.status,
            } for task in sorted(delayed, key=lambda item: item.planned_end)], hide_index=True, use_container_width=True)

elif page == "Krátkodobý HMG":
    st.header("Krátkodobý plán")
    week_start = today - timedelta(days=today.weekday())
    limit = horizon_end(today)
    preset = st.selectbox("Období", ["Aktuální týden", "Následující 2 týdny", "Aktuální měsíc", "Následující měsíc", "3 měsíce", "6 měsíců", "12 měsíců", "Vlastní rozsah"])
    if preset == "Vlastní rozsah":
        range_a, range_b = st.columns(2)
        range_start = range_a.date_input("Od", value=st.session_state.get("hmg_custom_start", week_start), min_value=week_start, max_value=limit, key="hmg_custom_start", format="DD.MM.YYYY")
        range_end = range_b.date_input("Do", value=st.session_state.get("hmg_custom_end", min(week_start + timedelta(days=6), limit)), min_value=week_start, max_value=limit, key="hmg_custom_end", format="DD.MM.YYYY")
    else:
        if preset == "Aktuální týden": range_start, range_end = week_start, week_start + timedelta(days=6)
        elif preset == "Následující 2 týdny": range_start, range_end = week_start, week_start + timedelta(days=13)
        elif preset == "Aktuální měsíc":
            range_start = today.replace(day=1); next_month = date(today.year + (today.month == 12), 1 if today.month == 12 else today.month + 1, 1); range_end = next_month - timedelta(days=1)
        elif preset == "Následující měsíc":
            range_start = date(today.year + (today.month == 12), 1 if today.month == 12 else today.month + 1, 1); after_next = date(range_start.year + (range_start.month == 12), 1 if range_start.month == 12 else range_start.month + 1, 1); range_end = after_next - timedelta(days=1)
        else:
            months = {"3 měsíce": 3, "6 měsíců": 6, "12 měsíců": 12}[preset]
            range_start = today
            month_after = date(today.year + ((today.month - 1 + months) // 12), ((today.month - 1 + months) % 12) + 1, 1)
            range_end = min(month_after - timedelta(days=1), limit)
        st.caption(f"Zobrazené období: **{range_start:%d.%m.%Y} - {range_end:%d.%m.%Y}** · maximum je {limit:%d.%m.%Y}")
    if range_end < range_start:
        st.error("Datum „Do“ musí být stejné nebo pozdější než datum „Od“.")
        st.stop()
    if range_end > limit or (range_end - range_start).days > 366:
        st.error(f"Zvolte období dlouhé nejvýše 12 měsíců, končící nejpozději {limit:%d.%m.%Y}.")
        st.stop()
    scale, buckets = short_term_buckets(range_start, range_end)
    project_filter = st.selectbox("Projekt", ["Vše"] + [p["project_number"] for p in projects]); workplace_filter = st.selectbox("Pracoviště", ["Vše"] + [w.name for w in workplaces.values()]); status_filter = st.selectbox("Stav", ["Vše", "planned", "in_progress", "completed"])
    filtered = visible_tasks(task_rows, start=range_start, end=range_end, project_id=next((p["id"] for p in projects if p["project_number"] == project_filter), None), workplace_id=next((w.id for w in workplaces.values() if w.name == workplace_filter), None), status=None if status_filter == "Vše" else status_filter, dependencies=dependency_rows)
    view = st.radio("Zobrazit", ["Podle pracovišť", "Podle projektů"], horizontal=True, label_visibility="collapsed")
    groups = group_by_workplace(filtered, dependency_rows) if view == "Podle pracovišť" else group_by_project(filtered, dependency_rows)
    if not groups:
        st.info("Ve zvoleném období a filtrech nejsou žádné aktivní úkoly.")
    header = st.columns([2.8] + [1] * len(buckets)); header[0].markdown("**Úkol / projekt / pracoviště**")
    for cell, (_, _, label) in zip(header[1:], buckets): cell.markdown(f"**{label}**")
    for group_name, group_tasks in groups:
        st.subheader(group_name)
        for row in group_tasks:
            task_start, task_end = interval_bounds(row)
            cells = st.columns([2.8] + [1] * len(buckets))
            workplace_name = (row.get("workplaces") or {}).get("name") or "Nepřiřazeno"
            project_name = (row.get("projects") or {}).get("project_number") or "Bez projektu"
            workplace = workplaces.get(row.get("workplace_id"))
            delay = calculate_delay_workdays(task_end, today, workplace) if workplace and row["status"] not in {"completed", "cancelled"} else 0
            cells[0].markdown(f"**{row['name']}**  \n{project_name} · {workplace_name}" + (f" · ⚠️ {delay} prac. d" if delay else ""))
            for cell, (bucket_start, bucket_end, _) in zip(cells[1:], buckets): cell.markdown("🟥" if str(row["id"]) in conflict_ids and task_start <= bucket_end and task_end >= bucket_start else "🟦" if task_start <= bucket_end and task_end >= bucket_start else "")
            if role == "admin":
                action_a, action_b, action_c = st.columns([1, 1, 5])
                if row["status"] == "planned" and action_a.button("Zahájit", key=f"action-start-{row['id']}"):
                    try: update_task_status(db, row["id"], {"status": "in_progress", "actual_start": datetime.now().astimezone().isoformat(), "updated_by": session.user.id}); st.rerun()
                    except Exception as error: fail(error)
                if row["status"] == "in_progress" and action_b.button("Dokončit", key=f"complete-{row['id']}"):
                    try: update_task_status(db, row["id"], {"status": "completed", "actual_end": datetime.now().astimezone().isoformat(), "updated_by": session.user.id}); st.rerun()
                    except Exception as error: fail(error)
                with action_c.expander("Přesunout v čase"):
                    moving_task = next(task for task in tasks if task.id == row["id"])
                    suggested_start = first_available_start(moving_task, task_start, workplaces[row["workplace_id"]], tasks)
                    new_start = st.date_input("Nový start", suggested_start, key=f"move-date-{row['id']}", format="DD.MM.YYYY")
                    if suggested_start != task_start: st.caption(f"První volný termín na pracovišti: {suggested_start:%d.%m.%Y}")
                    if new_start != task_start and st.button("Použít přesun", key=f"apply-{row['id']}"):
                        try:
                            proposal = move_task(tasks, dependencies, workplaces, row["id"], new_start)
                            original = {task.id: task for task in tasks}; changed = [task for task in proposal if task != original[task.id]]
                            if conflicts(proposal): st.warning("Přesun vytváří kolizi pracoviště; změnu můžete ověřit na červeně označených úkolech.")
                            payload = [{"id": str(task.id), "planned_start": task.planned_start.isoformat(), "planned_end": task.planned_end.isoformat()} for task in changed]
                            expected = {str(item["id"]): item["updated_at"] for item in task_rows if str(item["id"]) in {entry["id"] for entry in payload}}
                            update_schedule_atomically(db, payload, expected); st.success("Plán byl aktualizován."); st.rerun()
                        except Exception as error: fail(error)
        st.caption(f"{len(group_tasks)} úkolů")
    st.caption(f"🟦 plánovaný průběh · 🟥 kolize pracoviště · osa: {scale} · časový rozsah a filtry zůstávají stejné v obou pohledech")

elif page == "Dlouhodobý výhled":
    st.header("Dlouhodobý výhled"); year=int(st.number_input("Rok",2000,2200,today.year)); head=st.columns(13); head[0].markdown("**Pracoviště**")
    for month in range(1,13): head[month].markdown(f"**{date(year,month,1):%b}**")
    for workplace in workplaces.values():
        cells=st.columns(13); cells[0].write(workplace.name)
        for month in range(1,13):
            capacity=monthly_capacity_hours(workplace,year,month); planned=planned_hours_in_month(tasks,workplace,year,month); usage=100*planned/capacity if capacity else 0; cells[month].markdown(f"{'🔴' if usage>110 else '🟠' if usage>100 else '🟡' if usage>=80 else '🟢'} {usage:.0f}%")
    st.caption("🟢 0–79 % · 🟡 80–100 % · 🟠 100–110 % · 🔴 více než 110 %")

elif page == "Vzorky":
    render_samples_module()

elif page == "Projekty":
    st.header("Projekty")
    if role == "admin":
        with st.expander("+ Nový projekt"):
            with st.form("new-project"):
                number=st.text_input("Číslo projektu"); name=st.text_input("Název"); description=st.text_area("Popis"); deadline=st.date_input("Plánované dokončení",value=None, format="DD.MM.YYYY")
                if st.form_submit_button("Vytvořit"):
                    try: create_project(db,{"project_number":number,"name":name,"description":description or None,"planned_end":deadline.isoformat() if deadline else None,"created_by":session.user.id,"updated_by":session.user.id}); st.rerun()
                    except Exception as error: fail(error)
        with st.expander("+ Nová úloha"):
            pmap={f"{p['project_number']} – {p['name']}":p["id"] for p in projects}; wmap={w.name:w.id for w in workplaces.values()}
            reset_new_task_form()
            # Kept outside the form so changing project/scope reruns immediately
            # and enables/disables the concrete-sample picker correctly.
            project = st.selectbox("Projekt", pmap, key="new-task-project")
            new_project_samples = list_project_samples(db, str(pmap[project]), status="active")
            new_sample_choices = {f"{sample['code']} — {sample.get('description') or sample.get('type') or ''}": sample["id"] for sample in new_project_samples}
            new_scope_label = st.radio("Vzorky", ["Všechny aktivní vzorky projektu", "Vybrat vzorky"], horizontal=True, key="new-task-scope")
            new_selected_labels = st.multiselect("Vybrané vzorky", list(new_sample_choices), disabled=new_scope_label.startswith("Všechny"), key="new-task-selected-samples")
            st.caption(f"ZT (odvozeno): {len(new_project_samples) if new_scope_label.startswith('Všechny') else len(new_selected_labels)}")
            with st.form("new-task"):
                name=st.text_input("Název úlohy", key="new-task-name"); description=st.text_area("Popis úkolu", height=150, key="new-task-description")
                description_style_label=st.selectbox("Styl popisu",list(STYLE_OPTIONS),key="new-task-style"); description_size_label=st.selectbox("Velikost písma popisu",list(SIZE_OPTIONS),index=1,key="new-task-size")
                work=st.selectbox("Pracoviště",wmap,key="new-task-workplace"); duration=st.number_input("Délka (pracovní dny)",1,value=1,key="new-task-duration")
                task_images=st.file_uploader("Obrázky k úkolu (JPG/PNG, max. 10 MB na obrázek)", type=["jpg", "jpeg", "png"], accept_multiple_files=True, key="new-task-images")
                start=st.date_input("Začátek",today, format="DD.MM.YYYY",key="new-task-start"); requested_end=st.date_input("Požadovaný termín dokončení", value=None,key="new-task-requested-end")
                predecessor_options = {"Bez závislosti": None, **{f"{t['name']} ({display_date(t['planned_end'])})": t["id"] for t in task_rows if str(t["project_id"]) == str(pmap[project])}}
                predecessor_label = st.selectbox("Navázat na", predecessor_options,key="new-task-parent")
                predecessor = predecessor_options[predecessor_label]
                offset=st.number_input("Odstup",0,value=3,key="new-task-offset")
                if st.form_submit_button("Vytvořit úlohu"):
                    try:
                        oversized = [image_file.name for image_file in task_images or [] if image_file.size > 10 * 1024 * 1024]
                        if oversized: raise ValueError("Obrázek překračuje limit 10 MB: " + ", ".join(oversized))
                        wp=workplaces[wmap[work]]
                        if predecessor: start=dependency_start(next(t for t in tasks if t.id==predecessor),Dependency(predecessor,"new",int(offset)),wp)
                        start=next_working_day(start,wp)
                        if not name.strip(): raise ValueError("Název úlohy je povinný.")
                        created=create_task(db,{"project_id":pmap[project],"name":name.strip(),"description":serialize_task_description(description,STYLE_OPTIONS[description_style_label],SIZE_OPTIONS[description_size_label]) or None,"workplace_id":wp.id,"duration_workdays":int(duration),"zt_count":0,"sample_scope":"SELECTED","requested_end":requested_end.isoformat() if requested_end else None,"planned_start":start.isoformat(),"planned_end":calculate_task_end(start,int(duration),wp).isoformat(),"created_by":session.user.id,"updated_by":session.user.id})
                        for image_file in task_images or []:
                            upload_task_attachment(db, str(created["id"]), image_file)
                        set_task_samples(db, str(created["id"]), "ALL" if new_scope_label.startswith("Všechny") else "SELECTED", [new_sample_choices[label] for label in new_selected_labels])
                        if predecessor: create_dependency(db,{"predecessor_task_id":predecessor,"successor_task_id":created["id"],"offset_workdays":int(offset),"created_by":session.user.id})
                        st.session_state["new-task-reset-after-save"] = True
                        st.rerun()
                    except Exception as error: fail(error)
    project_search, project_status, project_sort = st.columns([2, 1, 1])
    project_search_text = project_search.text_input("Hledat projekt", placeholder="Číslo nebo název")
    project_status_filter = project_status.selectbox("Stav", ["Vše", "active", "completed", "cancelled"], format_func=lambda status: {"Vše": "Vše", "active": "Aktivní", "completed": "Dokončený", "cancelled": "Zrušený"}[status])
    project_sort_value = project_sort.selectbox("Řazení", ["Číslo projektu", "Termín", "Název"])
    needle = project_search_text.strip().lower()
    visible_projects = [project for project in projects if (not needle or needle in project["project_number"].lower() or needle in project["name"].lower()) and (project_status_filter == "Vše" or project["status"] == project_status_filter)]
    sort_key = {"Číslo projektu": lambda project: project["project_number"], "Termín": lambda project: project.get("planned_end") or "9999-12-31", "Název": lambda project: project["name"].lower()}[project_sort_value]
    visible_projects.sort(key=sort_key)
    project_list_rows = []
    for project in visible_projects:
        project_tasks_for_list = [task for task in tasks if task.project_id == project["id"] and task.status != "cancelled"]
        expected_end = current_project_end(project_tasks_for_list)
        completed = sum(task.status == "completed" for task in project_tasks_for_list)
        progress = f"{round(100 * completed / len(project_tasks_for_list))}%" if project_tasks_for_list else "—"
        is_late = bool(project.get("planned_end") and expected_end and expected_end.isoformat() > project["planned_end"])
        project_list_rows.append({"Projekt": project["project_number"], "Název": project["name"], "Stav": project["status"], "Plánovaný konec": display_date(project.get("planned_end")), "Očekávaný konec": display_date(expected_end), "Postup": progress, "Riziko": "⚠️ zpoždění" if is_late else "—"})
    st.dataframe(project_list_rows, hide_index=True, use_container_width=True)
    if visible_projects:
        selected_number = st.selectbox("Otevřít projekt", [p["project_number"] for p in visible_projects])
        selected = next(p for p in visible_projects if p["project_number"] == selected_number)
        project_tasks = [t for t in tasks if t.project_id == selected["id"] and t.status != "cancelled"]
        st.subheader(f"{selected['project_number']} – {selected['name']}")
        if selected.get("description"): st.caption(parse_task_description(selected["description"])["text"])
        current_end = current_project_end(project_tasks)
        x, y, z = st.columns(3); x.metric("Plánovaný termín", display_date(selected.get("planned_end"))); y.metric("Aktuální konec", display_date(current_end))
        if current_end and selected.get("planned_end"):
            deadline = date.fromisoformat(selected["planned_end"]); delay = project_deadline_delay(project_tasks, deadline, workplaces)
            z.metric("Zpoždění projektu", f"{delay} pracovních dnů" if delay else "V termínu")
        sample_counts = list_project_samples(db, str(selected["id"]), status="all", limit=10000)
        active_sample_count = sum(sample["status"] == "active" for sample in sample_counts)
        sample_summary, sample_action = st.columns([3, 1])
        sample_summary.caption(f"Vzorky · Aktivní: {active_sample_count} · Celkem: {len(sample_counts)}")
        sample_action.button("Zobrazit vzorky", key=f"open-samples-{selected['id']}", on_click=open_samples_for_project, args=(selected["id"],))
        overview_tab, task_tab, hmg_tab, dependency_tab = st.tabs(["Přehled", "Úkoly", "HMG", "Závislosti"])
        with overview_tab:
            overview_tab.caption("Termín, aktuální očekávaný konec, riziko a vzorky jsou shrnuty nad kartami.")
        project_rows = visible_tasks([row for row in task_rows if row["project_id"] == selected["id"]], dependencies=dependency_rows)
        task_tab.dataframe([{"Úloha":row["name"],"Popis":parse_task_description(row.get("description"))["text"] or "—","Pracoviště":(row.get("workplaces") or {}).get("name") or "—","Start":display_date(row["planned_start"]),"Konec":display_date(row["planned_end"]),"Požadovaný termín":display_date(row.get("requested_end")) if row.get("requested_end") else "—","ZT":row["zt_count"],"Stav":row["status"]} for row in project_rows],hide_index=True,use_container_width=True)
        if role == "admin":
            task_tab.subheader("Upravit existující úkol")
            if project_rows:
                task_label = task_tab.selectbox("Úkol k úpravě", [f"{row['name']} ({display_date(row['planned_start'])})" for row in project_rows])
                editable = project_rows[[f"{row['name']} ({display_date(row['planned_start'])})" for row in project_rows].index(task_label)]
                with task_tab.expander("Detail a editace úkolu", expanded=True):
                    render_task_editor(editable, key_prefix="project")
            else:
                task_tab.info("Projekt zatím nemá žádné úkoly k úpravě.")
        with hmg_tab:
            hmg_tab.caption("Časová osa úkolů projektu")
            dated_rows = [r for r in project_rows if r.get("planned_start") and r.get("planned_end")]
            if dated_rows:
                min_day = min(date.fromisoformat(r["planned_start"]) for r in dated_rows)
                max_day = max(date.fromisoformat(r["planned_end"]) for r in dated_rows)
                span = max((max_day - min_day).days + 1, 1)
                hmg_tab.markdown(f"<div style='display:flex;justify-content:space-between;color:#64748b;font-size:.8rem;margin:0 0 .4rem 14rem'><span>{display_date(min_day)}</span><span>{display_date(max_day)}</span></div>", unsafe_allow_html=True)
                for timeline_row in dated_rows:
                    start_day = date.fromisoformat(timeline_row["planned_start"]); end_day = date.fromisoformat(timeline_row["planned_end"])
                    left_pct = (start_day - min_day).days / span * 100
                    width_pct = max((end_day - start_day).days + 1, 1) / span * 100
                    color = "#16a34a" if timeline_row["status"] == "completed" else "#f59e0b" if timeline_row["status"] == "in_progress" else "#2563eb"
                    safe_name = escape(str(timeline_row["name"]))
                    hmg_tab.markdown(f"<div style='display:grid;grid-template-columns:14rem 1fr;gap:.75rem;align-items:center;margin:.45rem 0'><div style='font-size:.9rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' title='{safe_name}'><b>{safe_name}</b><br><span style='color:#64748b'>{display_date(start_day)} – {display_date(end_day)}</span></div><div style='height:1.35rem;background:#f1f5f9;border-radius:8px;position:relative;overflow:hidden'><div title='{escape(str(timeline_row['status']))}' style='position:absolute;left:{left_pct:.2f}%;width:{width_pct:.2f}%;height:100%;background:{color};border-radius:8px'></div></div></div>", unsafe_allow_html=True)
                hmg_tab.caption("Plánováno · modrá   |   Probíhá · oranžová   |   Dokončeno · zelená")
            else:
                hmg_tab.info("Projekt zatím nemá naplánované úkoly.")
        project_task_ids = {str(row["id"]) for row in project_rows}
        project_dependencies = [dependency for dependency in dependency_rows if str(dependency["predecessor_task_id"]) in project_task_ids or str(dependency["successor_task_id"]) in project_task_ids]
        dependency_tab.dataframe(project_dependencies or [{"Informace": "Projekt nemá evidované závislosti."}], hide_index=True, use_container_width=True)
        overview_tab.subheader("Požadavkový PLIST")
        overview_tab.caption("Export vždy vychází z aktuálních úkolů projektu a používá stejné chronologické řazení jako HMG.")
        try:
            task_attachments = {str(row["id"]): list_task_attachments(db, str(row["id"])) for row in project_rows}
            task_images = {item["id"]: download_task_attachment(db, item) for values in task_attachments.values() for item in values}
            pdf = build_plist_pdf(selected, project_rows, task_sample_codes=resolve_task_sample_codes(db, str(selected["id"]), project_rows), task_attachments=task_attachments, attachment_images=task_images, dependencies=dependency_rows)
            safe_number = "".join(char if char.isalnum() or char in "-_" else "_" for char in selected["project_number"])
            overview_tab.download_button("Stáhnout PLIST v PDF", pdf, file_name=f"PLIST_{safe_number}.pdf", mime="application/pdf", type="primary")
        except Exception as error:
            st.error("PDF se nepodařilo připravit.")
            if role == "admin": st.caption(str(error))

else:
    # This route is added to navigation only for administrators. RLS remains the enforcement layer.
    st.header("Pracoviště")
    st.caption("Pracoviště se nikdy nemažou. Deaktivace je skryje z nových úloh, ale zachová historii a integritu dat.")
    try:
        all_workplaces = list_all_workplaces(db)
    except Exception as error:
        fail(error); st.stop()
    with st.expander("+ Přidat pracoviště", expanded=not all_workplaces):
        with st.form("new-workplace", clear_on_submit=True):
            name = st.text_input("Název *")
            description = st.text_area("Popis")
            hours = st.number_input("Hodin za pracovní den *", min_value=0.25, value=8.0, step=0.25)
            selected_days = st.multiselect("Pracovní dny *", ["Pondělí", "Úterý", "Středa", "Čtvrtek", "Pátek", "Sobota", "Neděle"], default=["Pondělí", "Úterý", "Středa", "Čtvrtek", "Pátek"])
            annual_capacity = st.number_input("Roční kapacita hodin (volitelné)", min_value=0.0, value=0.0, step=1.0)
            if st.form_submit_button("Přidat pracoviště", type="primary"):
                if not name.strip() or not selected_days:
                    st.error("Vyplňte název a alespoň jeden pracovní den.")
                else:
                    try:
                        day_values = {"Pondělí": 0, "Úterý": 1, "Středa": 2, "Čtvrtek": 3, "Pátek": 4, "Sobota": 5, "Neděle": 6}
                        create_workplace(db, {"name": name.strip(), "description": description.strip() or None, "hours_per_workday": hours, "working_days": [day_values[day] for day in selected_days], "annual_capacity_hours": annual_capacity or None, "active": True})
                        st.success("Pracoviště bylo přidáno."); st.rerun()
                    except Exception as error: fail(error)
    day_names = ["Po", "Út", "St", "Čt", "Pá", "So", "Ne"]
    st.subheader("Aktivní")
    active_rows = [workplace for workplace in all_workplaces if workplace["active"]]
    st.dataframe([{"Název": w["name"], "Popis": w["description"] or "", "Hodiny/den": w["hours_per_workday"], "Pracovní dny": ", ".join(day_names[day] for day in w["working_days"]), "Roční kapacita": w["annual_capacity_hours"] or "—"} for w in active_rows], hide_index=True, use_container_width=True)
    for workplace in active_rows:
        if st.button(f"Deaktivovat: {workplace['name']}", key=f"deactivate-{workplace['id']}"):
            try:
                set_workplace_active(db, workplace["id"], False)
                st.success(f"Pracoviště {workplace['name']} bylo deaktivováno."); st.rerun()
            except Exception as error: fail(error)
    inactive_rows = [workplace for workplace in all_workplaces if not workplace["active"]]
    if inactive_rows:
        st.subheader("Neaktivní")
        st.dataframe([{"Název": w["name"], "Popis": w["description"] or "", "Hodiny/den": w["hours_per_workday"], "Pracovní dny": ", ".join(day_names[day] for day in w["working_days"])} for w in inactive_rows], hide_index=True, use_container_width=True)
        for workplace in inactive_rows:
            if st.button(f"Znovu aktivovat: {workplace['name']}", key=f"activate-{workplace['id']}"):
                try:
                    set_workplace_active(db, workplace["id"], True)
                    st.success(f"Pracoviště {workplace['name']} je znovu aktivní."); st.rerun()
                except Exception as error: fail(error)
