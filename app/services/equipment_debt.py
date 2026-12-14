"""Read-only IT Invent follow-up. Never participates in account blocking."""
import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, update

from app.models import AuditLog, BlockingOperation, BlockingQueueItem, EmailLoginMapping, HRSourceRecord
from app.models_dismissal_lifecycle import FinalDismissalBlockRun, FinalDismissalBlockTarget
from app.models_equipment_debt import EquipmentDebtCase, EquipmentDebtEvent, EquipmentDebtSettings
from app.services.itinvent import ITInventService
from app.services.itinvent_control import ITInventControlService

logger = logging.getLogger(__name__)
REASONS = {"dismissal": "Увольнение", "manual": "Ручная блокировка"}
CONTROL_FILTER_MIGRATION = "equipment_debt_controlled_filter_v1"


def utcnow():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def norm(value):
    return str(value or "").strip().lower()


class EquipmentDebtService:
    def __init__(self, settings, db):
        self.settings, self.db = settings, db

    def arm(self):
        """Startup before workers: existing successful dismissals stay history.

        FinalDismissalBlockRun.completed_at is refreshed by the existing worker;
        it cannot serve as a historical cutoff. Preserve an ID baseline instead.
        """
        config = self.db.get(EquipmentDebtSettings, 1)
        if config is not None:
            self._schedule_controlled_recount()
            return config
        now = utcnow()
        day = now.astimezone(ZoneInfo(self.settings.app_timezone)).date()
        pending = list(self.db.scalars(select(FinalDismissalBlockRun.id).where(
            FinalDismissalBlockRun.status != "success", FinalDismissalBlockRun.dismissal_date >= day)))
        config = EquipmentDebtSettings(id=1, activated_at=now,
            baseline_run_id=self.db.scalar(select(func.max(FinalDismissalBlockRun.id))) or 0,
            pending_run_ids_json=dump(pending))
        self.db.add(config)
        self.db.add(AuditLog(actor="system", action="equipment_debt_armed", target="ITInvent",
            result="enabled", details="Учёт новых увольнений и ручных блокировок; история не загружается"))
        self.db.commit()
        self._schedule_controlled_recount()
        return config

    def _schedule_controlled_recount(self):
        """One startup migration: recheck tracked cases, never historical HR.

        Old all-assigned snapshots remain visible until a successful filtered
        query replaces them. Do not reset the activation cutoff or resume a pause.
        """
        if self.db.scalar(select(AuditLog.id).where(AuditLog.action == CONTROL_FILTER_MIGRATION).limit(1)):
            return
        cases = list(self.db.scalars(select(EquipmentDebtCase).where(EquipmentDebtCase.status != "resolved")))
        for case in cases:
            case.next_attempt_at = utcnow()
            # Startup runs before workers; invalidate an interrupted old scan
            # so its unfiltered response cannot overwrite the corrected result.
            case.lease_token, case.lease_until = "", None
            if not case.last_error:
                case.last_error = "Ожидает пересчёта по правилам контроля IT Invent"
        self.db.add(AuditLog(actor="system", action=CONTROL_FILTER_MIGRATION, target="ITInvent",
            result="queued", details=dump(dict(cases=len(cases), selection="shared_control_filter"))))
        self.db.commit()

    def _identity(self, worker_key, logins):
        if self.db.scalar(select(HRSourceRecord.id).where(HRSourceRecord.worker_key == worker_key).limit(1)):
            return worker_key
        # A manual directory adapter has its own synthetic key. Resolve only
        # unique saved login ownership, never FIO, to join a later HR dismissal.
        keys = set(self.db.scalars(select(HRSourceRecord.worker_key).where(HRSourceRecord.login.in_(logins))))
        keys.update(self.db.scalars(select(EmailLoginMapping.worker_key).where(EmailLoginMapping.ad_login.in_(logins))))
        return next(iter(keys)) if len(keys) == 1 else worker_key

    def _logins(self, worker_key):
        mappings = {m.source_domain: m for m in self.db.scalars(select(EmailLoginMapping).where(
            EmailLoginMapping.worker_key == worker_key))}
        logins = {norm(m.ad_login) for m in mappings.values() if m.ad_login}
        for record in self.db.scalars(select(HRSourceRecord).where(HRSourceRecord.worker_key == worker_key)):
            mapping = mappings.get(record.source_id)
            login = mapping.ad_login if mapping and mapping.ad_login else record.login
            if not login:
                email = mapping.zimbra_email if mapping and mapping.zimbra_email else record.corporate_email
                login = email.split("@", 1)[0] if "@" in email else ""
            if login:
                logins.add(norm(login))
        return logins

    def _capture(self, event_key, reason, worker_key, fio, logins, occurred_at, source_id="", seed=None, account_ids=(), dismissal_date=None):
        if self.db.scalar(select(EquipmentDebtEvent.id).where(EquipmentDebtEvent.event_key == event_key)):
            return
        logins = {norm(value) for value in logins if norm(value)}
        worker_key = self._identity(worker_key, logins)
        account_ids = {norm(value) for value in account_ids if value}
        case = self.db.scalar(select(EquipmentDebtCase).where(EquipmentDebtCase.person_key == worker_key))
        has_hr = bool(self.db.scalar(select(HRSourceRecord.id).where(HRSourceRecord.worker_key == worker_key).limit(1)))
        if case is None:
            for candidate in self.db.scalars(select(EquipmentDebtCase)):
                previous_logins = set(json.loads(candidate.logins_json))
                same_account = bool(account_ids & set(json.loads(candidate.account_ids_json)))
                candidate_has_hr = bool(self.db.scalar(select(HRSourceRecord.id).where(
                    HRSourceRecord.worker_key == candidate.worker_key).limit(1)))
                if same_account and has_hr and candidate_has_hr and candidate.worker_key != worker_key:
                    continue
                same_hr = bool(previous_logins & logins and candidate.worker_key != worker_key
                    and self._identity(candidate.worker_key, previous_logins) == worker_key)
                if same_account or same_hr:
                    # The account was blocked before its person arrived in HR.
                    # Adopt the saved inventory case using unique HR ownership.
                    case = candidate
                    if has_hr:
                        case.person_key, case.worker_key, case.fio = worker_key, worker_key, fio or case.fio
                    break
        records = list(self.db.scalars(select(HRSourceRecord).where(HRSourceRecord.worker_key == worker_key)))
        organizations = {r.source_name or r.source_id for r in records}
        if source_id and source_id != "blocking-directory" and source_id not in {r.source_id for r in records}:
            organizations.add(source_id)
        if case is None:
            case = EquipmentDebtCase(person_key=worker_key, worker_key=worker_key, fio=fio or "Работник",
                logins_json=dump(sorted(logins)), organizations_json=dump(sorted(organizations)),
                account_ids_json=dump(sorted(account_ids)),
                first_event_at=occurred_at, last_event_at=occurred_at, next_attempt_at=utcnow())
            self.db.add(case)
            self.db.flush()
        else:
            case.logins_json = dump(sorted(set(json.loads(case.logins_json)) | logins))
            case.account_ids_json = dump(sorted(set(json.loads(case.account_ids_json)) | account_ids))
            case.organizations_json = dump(sorted(set(json.loads(case.organizations_json)) | organizations))
            case.last_event_at = max(aware(case.last_event_at), aware(occurred_at))
            if case.status == "resolved":
                case.status, case.resolved_at = "pending", None
            case.next_attempt_at = utcnow()
        if seed and not case.last_success_at and not case.equipment_count:
            case.equipment_json, case.equipment_count = dump(seed), len(seed)
        self.db.add(EquipmentDebtEvent(event_key=event_key, case_id=case.id,
            reason=reason, source_id=source_id, occurred_at=occurred_at, dismissal_date=dismissal_date))
        self.db.flush()

    def discover(self):
        config = self.db.get(EquipmentDebtSettings, 1)
        if config is None or not config.enabled:
            return
        start = aware(config.activated_at)
        day = start.astimezone(ZoneInfo(self.settings.app_timezone)).date()
        pending_ids = set(json.loads(config.pending_run_ids_json))
        seen = set(self.db.scalars(select(EquipmentDebtEvent.event_key)))
        runs = self.db.scalars(select(FinalDismissalBlockRun).where(
            FinalDismissalBlockRun.status == "success", FinalDismissalBlockRun.dismissal_date >= day))
        for run in runs:
            if run.id <= config.baseline_run_id and run.id not in pending_ids:
                continue
            if f"dismissal:{run.id}" in seen:
                continue
            logins = set(self.db.scalars(select(FinalDismissalBlockTarget.target_identifier).where(
                FinalDismissalBlockTarget.run_id == run.id, FinalDismissalBlockTarget.system == "ad",
                FinalDismissalBlockTarget.target_identifier != ""))) | self._logins(run.worker_key)
            self._capture(f"dismissal:{run.id}", "dismissal", run.worker_key, run.fio, logins,
                run.completed_at or run.created_at,
                dismissal_date=run.dismissal_date,
                account_ids=[f"{target.system}:{target.stable_id}" for target in self.db.scalars(
                    select(FinalDismissalBlockTarget).where(FinalDismissalBlockTarget.run_id == run.id)) if target.stable_id])
        confirmed_operations = select(BlockingQueueItem.operation_id).where(
            BlockingQueueItem.completed_at >= config.activated_at,
            BlockingQueueItem.status.in_({"completed", "already_completed"}),
            BlockingQueueItem.last_result.in_({"disabled", "already_disabled", "closed", "already_closed"}))
        operations = self.db.scalars(select(BlockingOperation).where(
            BlockingOperation.id.in_(confirmed_operations), BlockingOperation.dry_run.is_(False)))
        for operation in operations:
            if f"manual:{operation.id}" in seen:
                continue
            targets = list(self.db.scalars(select(BlockingQueueItem).where(
                BlockingQueueItem.operation_id == operation.id,
                BlockingQueueItem.completed_at >= config.activated_at,
                BlockingQueueItem.status.in_({"completed", "already_completed"}),
                BlockingQueueItem.last_result.in_({"disabled", "already_disabled", "closed", "already_closed"}))))
            if not targets:
                continue
            # A confirmed AD block counts even if the mailbox is still retrying.
            logins = {operation.login} | self._logins(operation.worker_key)
            logins.update(t.target_identifier for t in targets if t.system == "ad")
            if not any(logins) and "@" in operation.corporate_email:
                logins.add(operation.corporate_email.split("@", 1)[0])
            try:
                seed = json.loads(operation.equipment_snapshot_json)
            except (TypeError, ValueError):
                seed = []
            self._capture(f"manual:{operation.id}", "manual", operation.worker_key, operation.full_name,
                logins, min((aware(t.completed_at) for t in targets if t.completed_at), default=utcnow()),
                operation.source_id, [item for item in seed if isinstance(item, dict)] if isinstance(seed, list) else [],
                account_ids=[f"{target.system}:{target.stable_id}" for target in self.db.scalars(
                    select(BlockingQueueItem).where(BlockingQueueItem.operation_id == operation.id)) if target.stable_id])
        self.db.commit()

    @staticmethod
    def _equipment(assets):
        return [dict(type=e.equipment_type, name=e.equipment_name, serial_number=e.serial_number,
            inventory_number=e.inventory_number, accounting_inventory_number=e.accounting_inventory_number)
            for e in assets.equipment]

    def _check(self, case):
        if not self.settings.itinvent_enabled:
            raise RuntimeError("IT Invent выключен. Проверка будет повторяться после включения")
        service = ITInventService(self.settings)
        if not service.configured:
            raise RuntimeError("Подключение IT Invent не настроено. Попытки проверки сохраняются")
        selection = ITInventControlService(self.settings, self.db).load()
        logins = set(json.loads(case.logins_json)) | self._logins(case.worker_key)
        case.logins_json = dump(sorted(logins))
        if not logins:
            raise RuntimeError("Нет сохранённого логина для IT Invent. Уточните сопоставление работника")
        owners = json.loads(case.owners_json)
        errors, found = [], False
        references = [dict(owner) for owner in owners]
        tracked_logins = {owner["login"] for owner in owners}
        references += [dict(login=login, owner_no="", equipment=[]) for login in sorted(logins - tracked_logins)]
        results = {}
        for owner in references:
            try:
                assets = service.equipment_for_login(owner["login"], owner_no=owner.get("owner_no", ""),
                    location_nos=selection.location_nos, equipment_types=selection.equipment_type_keys)
                if owner.get("owner_no") and (not assets.owner_found or str(assets.owner_no) != owner["owner_no"]):
                    raise RuntimeError("Сохранённая карточка владельца IT Invent не найдена; отсутствие имущества не подтверждено")
                if assets.owner_found and not assets.owner_no:
                    raise RuntimeError("IT Invent не вернул идентификатор владельца")
                found |= assets.owner_found
                owner = dict(login=owner["login"], owner_no=str(assets.owner_no),
                    name=assets.owner_display_name, equipment=self._equipment(assets))
            except Exception as exc:
                errors.append(f"{owner['login']}: {exc}")
            key = owner.get("owner_no") or "login:" + owner["login"]
            results.setdefault(key, owner)
        equipment = [dict(item, owner_no=owner.get("owner_no", ""))
            for owner in results.values() for item in owner.get("equipment", [])]
        if not found and case.equipment_count and not errors:
            errors.append("Ранее было имущество, но карточка владельца не найдена. Проверка будет повторяться")
        case.owners_json = dump(list(results.values()))
        if not errors or case.last_success_at or len(equipment) >= case.equipment_count:
            case.equipment_json, case.equipment_count = dump(equipment), len(equipment)
        if errors:
            raise RuntimeError("; ".join(dict.fromkeys(errors)))

    def process_due(self, limit=10):
        config = self.db.get(EquipmentDebtSettings, 1)
        if config is None or not config.enabled:
            return 0
        self.discover()
        now = utcnow()
        ids = list(self.db.scalars(select(EquipmentDebtCase.id).where(
            EquipmentDebtCase.status != "resolved", EquipmentDebtCase.next_attempt_at <= now,
            or_(EquipmentDebtCase.lease_until.is_(None), EquipmentDebtCase.lease_until <= now))
            .order_by(EquipmentDebtCase.next_attempt_at, EquipmentDebtCase.id).limit(limit)))
        processed = 0
        for case_id in ids:
            token = uuid.uuid4().hex
            claimed = self.db.execute(update(EquipmentDebtCase).where(EquipmentDebtCase.id == case_id,
                EquipmentDebtCase.status != "resolved",
                EquipmentDebtCase.next_attempt_at <= now,
                or_(EquipmentDebtCase.lease_until.is_(None), EquipmentDebtCase.lease_until <= now))
                .values(lease_token=token, lease_until=now + timedelta(minutes=15))
                .execution_options(synchronize_session="fetch"))
            self.db.commit()
            if claimed.rowcount != 1:
                continue
            processed += 1
            case = self.db.get(EquipmentDebtCase, case_id)
            previous = (case.status, case.equipment_count, case.last_error)
            case.last_attempt_at = utcnow()
            try:
                self._check(case)
                case.last_success_at, case.last_error = utcnow(), ""
                case.status = "active" if case.equipment_count else "resolved"
                case.resolved_at = utcnow() if case.status == "resolved" else None
            except Exception as exc:
                case.status, case.last_error = "error", str(exc)[:4000]
            case.next_attempt_at = utcnow() + timedelta(minutes=config.interval_minutes)
            case.lease_token, case.lease_until = "", None
            values = {name: getattr(case, name) for name in (
                "status", "last_error", "equipment_count", "equipment_json", "owners_json", "logins_json",
                "last_attempt_at", "last_success_at", "next_attempt_at", "resolved_at", "lease_token", "lease_until")}
            # Compare-and-swap before saving any result. An expired lease must
            # never let a slow old worker overwrite a newer successful check.
            self.db.expunge(case)
            saved = self.db.execute(update(EquipmentDebtCase).where(EquipmentDebtCase.id == case_id,
                EquipmentDebtCase.lease_token == token).values(**values))
            if saved.rowcount != 1:
                self.db.rollback()
                continue
            if previous != (case.status, case.equipment_count, case.last_error):
                self.db.add(AuditLog(actor="system", action="equipment_debt_checked", target=str(case.id),
                    result=case.status, details=dump(dict(count=case.equipment_count, error=case.last_error))))
            self.db.commit()
        return processed

    def summary(self):
        rows = list(self.db.execute(select(EquipmentDebtCase.equipment_count, EquipmentDebtCase.last_error).where(
            EquipmentDebtCase.status != "resolved")))
        people = sum(count > 0 for count, _error in rows)
        equipment = sum(count for count, _error in rows)
        pending = sum(count == 0 for count, _error in rows)
        errors = sum(bool(error) for _count, error in rows)
        config = self.db.get(EquipmentDebtSettings, 1)
        label = f"Должники {people} / {equipment}" if people else (
            f"Проверка имущества: {pending}" if pending else "Должников нет")
        title = f"{people} чел. / {equipment} ед. оборудования. Ожидают проверки: {pending}. Ошибок: {errors}."
        if config and not config.enabled:
            title += " Фоновая проверка приостановлена администратором."
        return dict(people=people, equipment=equipment, pending=pending, errors=errors,
            label=label, title=title, pulse=bool(people), enabled=bool(config and config.enabled))

    def cases(self):
        cases = list(self.db.scalars(select(EquipmentDebtCase).where(EquipmentDebtCase.status != "resolved")
            .order_by(EquipmentDebtCase.first_event_at, EquipmentDebtCase.id)))
        reasons, entries = {}, {}
        for event in self.db.scalars(select(EquipmentDebtEvent).where(
                EquipmentDebtEvent.case_id.in_([case.id for case in cases])).order_by(EquipmentDebtEvent.occurred_at)):
            reasons.setdefault(event.case_id, set()).add(REASONS[event.reason])
            entries.setdefault(event.case_id, {})[event.reason] = dict(label=REASONS[event.reason],
                dismissal_date=event.dismissal_date, occurred_at=event.occurred_at)
        for case in cases:
            case.equipment = json.loads(case.equipment_json)
            case.organizations = json.loads(case.organizations_json)
            case.logins = json.loads(case.logins_json)
            case.reasons = sorted(reasons.get(case.id, set()))
            case.reason_entries = list(entries.get(case.id, {}).values())
        return cases

    def request_check(self, case_id=None):
        query = update(EquipmentDebtCase).where(EquipmentDebtCase.status != "resolved")
        if case_id is not None:
            query = query.where(EquipmentDebtCase.id == case_id)
        result = self.db.execute(query.values(next_attempt_at=utcnow()))
        self.db.commit()
        return result.rowcount


class EquipmentDebtWorker:
    def __init__(self, settings, session_factory):
        self.settings, self.session_factory = settings, session_factory
        self._stop, self._thread = threading.Event(), None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="equipment-debt", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self):
        while not self._stop.is_set():
            try:
                with self.session_factory() as db:
                    EquipmentDebtService(self.settings, db).process_due()
            except Exception:
                logger.exception("Ошибка фоновой проверки имущества; очередь сохранена")
            if self._stop.wait(10):
                break
