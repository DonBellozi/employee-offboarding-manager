from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app import security
from app.config import Settings
from app.db import Base
from app.models import AuditLog, BlockingOperation, BlockingQueueItem, EmailLoginMapping, HRSourceRecord, OperationStatus
from app.models_dismissal_lifecycle import FinalDismissalBlockRun
from app.models_equipment_debt import EquipmentDebtCase, EquipmentDebtEvent, EquipmentDebtSettings
from app.routers import equipment_debt as routes
from app.services import equipment_debt as module
from app.services.itinvent import ITInventEmployeeAssets, ITInventEquipment, ITInventService, _ModelLookup

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
ITEM = ITInventEquipment('Ноутбук', 'Test model', 'SN-1', '123', 'B-123')


@pytest.fixture
def case(monkeypatch):
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False, autoflush=False) as db:
        clock = {'now': NOW}
        monkeypatch.setattr(module, 'utcnow', lambda: clock['now'])
        settings = Settings(_env_file=None, itinvent_enabled=True, app_timezone='Europe/Moscow')
        inventory = Mock(configured=True)
        inventory.equipment_for_login.return_value = assets(2)
        monkeypatch.setattr(module, 'ITInventService', lambda settings: inventory)
        user = security.CurrentUser('operator', 'operator', 'local')
        monkeypatch.setattr(security, 'get_current_user', lambda request: user)
        monkeypatch.setattr(routes, 'get_current_user', lambda request: user)
        service = module.EquipmentDebtService(settings, db)
        service.arm()
        yield SimpleNamespace(db=db, service=service, inventory=inventory, settings=settings, clock=clock, engine=engine)
    engine.dispose()


def assets(count, login='ivanov', owner='10', found=True):
    return ITInventEmployeeAssets(found, 'Иванов Иван Иванович' if found else '', login,
        tuple(ITInventEquipment(ITEM.equipment_type, ITEM.equipment_name, f'SN-{i}', str(i), '') for i in range(count)),
        owner if found else '')


def manual(case, **overrides):
    values = dict(worker_key='worker', source_id='example.ru', source_record_id=1, operator_username='operator',
        full_name='Иванов Иван Иванович', login='ivanov', corporate_email='ivanov@example.ru',
        created_at=case.clock['now'], status=OperationStatus.RUNNING)
    values.update(overrides)
    operation = BlockingOperation(**values)
    case.db.add(operation)
    case.db.flush()
    case.db.add(BlockingQueueItem(operation_id=operation.id, system='ad', target_identifier=operation.login,
        stable_id='ad-id', desired_state='disabled', status='completed', last_result='disabled', completed_at=case.clock['now']))
    case.db.commit()
    return operation


def dismissal(case, **overrides):
    values = dict(worker_key='worker', fio='Иванов Иван Иванович', dismissal_date=NOW.date(),
        effective_block_date=NOW.date(), created_at=case.clock['now'], status='success', completed_at=case.clock['now'])
    values.update(overrides)
    run = FinalDismissalBlockRun(**values)
    case.db.add(run)
    case.db.add(HRSourceRecord(worker_key=values['worker_key'], source_id='example.ru', source_name='Организация',
        fio=values['fio'], login='ivanov', corporate_email='ivanov@example.ru', is_present=False))
    case.db.commit()
    return run


def current(case):
    case.db.expire_all()
    return case.db.scalars(select(EquipmentDebtCase)).first()


def next_check(case):
    case.clock['now'] += timedelta(hours=1)
    return case.service.process_due()


def request():
    return Request({'type': 'http', 'method': 'GET', 'path': '/equipment-debtors', 'headers': [],
                    'query_string': b'', 'session': {'csrf': 'token'}})


def test_full_dismissal_is_followed_without_creating_or_touching_accounts(case):
    dismissal(case)
    assert case.service.process_due() == 1
    debt = current(case)
    assert debt.status == 'active' and debt.equipment_count == 2
    assert case.service.summary()['label'] == 'Должники 1 / 2'
    assert case.service.cases()[0].reasons == ['Увольнение']
    assert not case.db.scalar(select(BlockingOperation))
    assert case.inventory.mock_calls[0].kwargs['all_assigned'] is True


def test_manual_block_is_captured_even_when_mailbox_is_still_pending(case):
    operation = manual(case)
    assert operation.status == OperationStatus.RUNNING
    case.service.process_due()
    assert current(case).equipment_count == 2
    assert case.service.cases()[0].reasons == ['Ручная блокировка']


@pytest.mark.parametrize('bad', ['dry_run', 'not_confirmed', 'no_account'])
def test_simulation_failed_or_absent_accounts_do_not_create_manual_debt(case, bad):
    operation = manual(case, dry_run=bad == 'dry_run')
    target = case.db.scalar(select(BlockingQueueItem))
    if bad == 'not_confirmed':
        target.status, target.last_result = 'pending', ''
    elif bad == 'no_account':
        target.last_result = 'not_applicable'
    case.db.commit()
    case.service.process_due()
    assert current(case) is None
    case.inventory.equipment_for_login.assert_not_called()


def test_first_failure_is_pending_and_keeps_retrying_across_new_sessions(case):
    manual(case)
    case.inventory.equipment_for_login.side_effect = ConnectionError('SQL unavailable')
    case.service.process_due()
    debt = current(case)
    assert debt.status == 'error' and debt.last_success_at is None
    assert case.service.summary()['pending'] == 1
    assert case.service.summary()['label'] != 'Должников нет'
    assert 'SQL unavailable' in debt.last_error
    for _ in range(3):
        case.clock['now'] += timedelta(hours=1)
        with Session(case.engine, expire_on_commit=False, autoflush=False) as fresh:
            assert module.EquipmentDebtService(case.settings, fresh).process_due() == 1
    assert case.inventory.equipment_for_login.call_count == 4
    case.inventory.equipment_for_login.side_effect = None
    next_check(case)
    assert current(case).equipment_count == 2


def test_partial_return_then_complete_return_updates_counters_and_removes_row(case):
    manual(case)
    case.service.process_due()
    case.inventory.equipment_for_login.return_value = assets(1)
    next_check(case)
    assert case.service.summary()['label'] == 'Должники 1 / 1'
    case.inventory.equipment_for_login.return_value = assets(0)
    next_check(case)
    assert current(case).status == 'resolved'
    assert case.service.summary()['label'] == 'Должников нет'
    assert case.service.cases() == []
    count = case.inventory.equipment_for_login.call_count
    next_check(case)
    assert case.inventory.equipment_for_login.call_count == count


def test_error_preserves_last_successful_equipment_and_does_not_resolve(case):
    manual(case)
    case.service.process_due()
    saved = current(case).last_success_at
    case.inventory.equipment_for_login.side_effect = RuntimeError('timeout')
    next_check(case)
    debt = current(case)
    assert debt.equipment_count == 2 and len(debt.equipment_json) > 2
    assert debt.last_success_at == saved and debt.resolved_at is None
    assert case.service.summary()['label'] == 'Должники 1 / 2'


@pytest.mark.parametrize('found', [False, True])
def test_missing_or_different_stable_owner_is_not_proof_of_return(case, found):
    manual(case)
    case.service.process_due()
    case.inventory.equipment_for_login.return_value = assets(0, owner='other', found=found)
    next_check(case)
    assert current(case).status == 'error' and current(case).equipment_count == 2


def test_owner_pin_survives_login_change_and_never_looks_up_reused_login(case):
    manual(case)
    case.service.process_due()
    case.inventory.equipment_for_login.reset_mock()
    case.inventory.equipment_for_login.return_value = assets(1, login='renamed')
    next_check(case)
    assert current(case).equipment_count == 1
    assert case.inventory.equipment_for_login.call_args.kwargs['owner_no'] == '10'


def test_same_person_manual_block_then_dismissal_is_one_debtor_with_two_reasons(case):
    dismissal(case, status='pending', completed_at=None)
    manual(case, worker_key='synthetic-directory')
    case.service.process_due()
    run = case.db.scalar(select(FinalDismissalBlockRun))
    run.status, run.completed_at = 'success', case.clock['now']
    case.db.commit()
    next_check(case)
    assert len(case.db.scalars(select(EquipmentDebtCase)).all()) == 1
    assert len(case.db.scalars(select(EquipmentDebtEvent)).all()) == 2
    assert case.service.cases()[0].reasons == ['Ручная блокировка', 'Увольнение']
    for _ in range(3):
        case.service.discover()
    assert len(case.db.scalars(select(EquipmentDebtEvent)).all()) == 2


def test_multiple_logins_same_owner_are_counted_once(case):
    dismissal(case)
    case.db.add(HRSourceRecord(worker_key='worker', source_id='second.ru', fio='Иванов', login='other', is_present=False))
    case.db.commit()
    case.service.process_due()
    assert case.service.summary()['equipment'] == 2


def test_same_account_in_different_directory_facets_is_one_debtor(case):
    manual(case, worker_key='directory-created')
    manual(case, worker_key='directory-ad-only')
    case.service.process_due()
    assert len(case.db.scalars(select(EquipmentDebtCase)).all()) == 1
    assert case.service.summary()['label'] == 'Должники 1 / 2'


def test_two_known_hr_people_are_not_merged_by_a_reused_account(case):
    for key in ['one', 'two']:
        case.db.add(HRSourceRecord(worker_key=key, source_id='example.ru', fio=key, login='ivanov', is_present=False))
    case.db.commit()
    manual(case, worker_key='one')
    manual(case, worker_key='two')
    case.service.discover()
    assert len(case.db.scalars(select(EquipmentDebtCase)).all()) == 2


def test_two_owner_cards_keep_unreturned_items_on_the_other_card(case):
    dismissal(case)
    case.db.add(HRSourceRecord(worker_key='worker', source_id='second.ru', fio='Иванов', login='other', is_present=False))
    case.db.commit()
    counts = {'10': 2, '20': 1}
    def lookup(login, **kwargs):
        owner = kwargs.get('owner_no') or ('20' if login == 'other' else '10')
        return assets(counts[owner], login=login, owner=owner)
    case.inventory.equipment_for_login.side_effect = lookup
    case.service.process_due()
    assert case.service.summary()['label'] == 'Должники 1 / 3'
    counts['10'] = 0
    next_check(case)
    assert case.service.summary()['label'] == 'Должники 1 / 1'


def test_no_owner_on_first_successful_query_is_not_a_debtor(case):
    manual(case)
    case.inventory.equipment_for_login.return_value = assets(0, found=False)
    case.service.process_due()
    assert current(case).status == 'resolved'


def test_old_successful_runs_are_excluded_despite_completion_timestamp_refresh(case):
    config = case.db.get(EquipmentDebtSettings, 1)
    case.db.delete(config)
    case.db.commit()
    run = dismissal(case)
    case.service.arm()
    run.completed_at = NOW + timedelta(hours=2)
    case.db.commit()
    case.service.process_due()
    assert current(case) is None


def test_old_manual_and_late_imported_historical_dismissal_are_excluded(case):
    manual(case, created_at=NOW - timedelta(days=1))
    target = case.db.scalar(select(BlockingQueueItem))
    target.completed_at = NOW - timedelta(days=1)
    case.db.commit()
    dismissal(case, dismissal_date=NOW.date() - timedelta(days=1))
    case.service.process_due()
    assert current(case) is None


def test_queued_before_install_but_confirmed_after_install_is_a_new_block(case):
    manual(case, created_at=NOW - timedelta(days=1))
    case.service.process_due()
    assert current(case).equipment_count == 2


def test_block_before_hr_arrives_then_hr_dismissal_keeps_one_case(case):
    manual(case, worker_key='directory-person')
    case.service.process_due()
    case.clock['now'] += timedelta(days=1)
    dismissal(case, dismissal_date=case.clock['now'].date(), effective_block_date=case.clock['now'].date())
    next_check(case)
    assert len(case.db.scalars(select(EquipmentDebtCase)).all()) == 1
    assert current(case).worker_key == 'worker'
    assert current(case).equipment_count == 2


def test_disabled_inventory_is_an_error_not_an_empty_success(case):
    manual(case)
    case.settings.itinvent_enabled = False
    case.service.process_due()
    assert current(case).last_success_at is None and current(case).status == 'error'
    case.settings.itinvent_enabled = True
    next_check(case)
    assert current(case).equipment_count == 2


def test_resolved_person_with_a_new_block_is_checked_again(case):
    manual(case)
    case.inventory.equipment_for_login.return_value = assets(0)
    case.service.process_due()
    assert current(case).status == 'resolved'
    case.clock['now'] += timedelta(hours=1)
    manual(case)
    case.inventory.equipment_for_login.return_value = assets(1)
    case.service.process_due()
    assert current(case).status == 'active' and current(case).equipment_count == 1
    assert len(case.db.scalars(select(EquipmentDebtCase)).all()) == 1


def test_pending_today_before_activation_is_captured_on_completion(case):
    config = case.db.get(EquipmentDebtSettings, 1)
    case.db.delete(config)
    case.db.commit()
    run = dismissal(case, status='pending', completed_at=None)
    case.service.arm()
    case.service.process_due()
    assert current(case) is None
    run.status, run.completed_at = 'success', NOW
    case.db.commit()
    case.service.process_due()
    assert current(case).equipment_count == 2


def test_activation_cutoff_is_not_reset_after_restart_or_settings_changes(case):
    initial = case.db.get(EquipmentDebtSettings, 1).activated_at
    case.clock['now'] += timedelta(days=1)
    with Session(case.engine) as fresh:
        assert module.aware(module.EquipmentDebtService(case.settings, fresh).arm().activated_at) == module.aware(initial)


def test_known_manual_snapshot_survives_first_inventory_error(case):
    manual(case, equipment_snapshot_json='[{"name":"Laptop","inventory_number":"123"}]', equipment_count=1)
    case.inventory.equipment_for_login.side_effect = ConnectionError('offline')
    case.service.process_due()
    assert current(case).equipment_count == 1
    assert case.service.summary()['label'] == 'Должники 1 / 1'


def test_missing_login_is_not_silently_resolved_and_mapping_can_fix_it(case):
    manual(case, login='', corporate_email='')
    case.service.process_due()
    assert current(case).status == 'error'
    case.db.add(EmailLoginMapping(worker_key='worker', source_domain='example.ru', source_email='', ad_login='ivanov',
        ad_object_guid='', zimbra_email='', zimbra_id=''))
    case.db.commit()
    next_check(case)
    assert current(case).equipment_count == 2


def test_expired_lease_is_recovered_but_live_check_is_not_duplicated(case):
    manual(case)
    case.service.discover()
    debt = current(case)
    debt.lease_token, debt.lease_until = 'old-worker', NOW + timedelta(minutes=15)
    case.db.commit()
    assert case.service.process_due() == 0
    case.clock['now'] += timedelta(minutes=16)
    assert case.service.process_due() == 1
    assert current(case).lease_token == ''


def test_old_worker_cannot_overwrite_a_reclaimed_lease(case):
    manual(case)
    def replace_claim(*args, **kwargs):
        with Session(case.engine) as other:
            debt = other.scalar(select(EquipmentDebtCase))
            debt.lease_token = 'new-worker'
            other.commit()
        return assets(0)
    case.inventory.equipment_for_login.side_effect = replace_claim
    case.service.process_due()
    assert current(case).status == 'pending'
    assert current(case).lease_token == 'new-worker'


def test_settings_pause_preserves_debt_and_resume_checks_it(case):
    manual(case)
    case.service.process_due()
    config = case.db.get(EquipmentDebtSettings, 1)
    config.enabled = False
    case.db.commit()
    assert next_check(case) == 0
    assert case.service.summary()['people'] == 1
    config.enabled = True
    case.db.commit()
    assert next_check(case) == 1


def test_http_reads_are_cached_and_refresh_only_schedules_work(case):
    manual(case)
    case.service.process_due()
    case.inventory.equipment_for_login.reset_mock()
    assert routes.debtors_page(request(), settings=case.settings, db=case.db).status_code == 200
    assert routes.debtors_fragment(request(), settings=case.settings, db=case.db).status_code == 200
    assert routes.debtors_status(request(), settings=case.settings, db=case.db)['people'] == 1
    assert routes.check_all(request(), csrf='token', settings=case.settings, db=case.db).status_code == 303
    case.inventory.equipment_for_login.assert_not_called()


def test_csrf_and_operator_admin_boundaries(case, monkeypatch):
    with pytest.raises(security.CSRFMismatchError):
        routes.check_all(request(), csrf='bad', settings=case.settings, db=case.db)
    with pytest.raises(HTTPException) as error:
        routes.save_settings(request(), csrf='token', interval_minutes=60, enabled='on', settings=case.settings, db=case.db)
    assert error.value.status_code == 403
    monkeypatch.setattr(security, 'get_current_user', lambda request: security.CurrentUser('viewer', 'viewer', 'local'))
    with pytest.raises(HTTPException) as error:
        routes.check_all(request(), csrf='token', settings=case.settings, db=case.db)
    assert error.value.status_code == 403


def test_admin_settings_interval_and_cutoff_are_validated(case, monkeypatch):
    monkeypatch.setattr(security, 'get_current_user', lambda request: security.CurrentUser('boss', 'admin', 'local'))
    start = case.db.get(EquipmentDebtSettings, 1).activated_at
    for minutes in [0, 4, 1441]:
        with pytest.raises(HTTPException) as error:
            routes.save_settings(request(), csrf='token', interval_minutes=minutes, enabled='on', settings=case.settings, db=case.db)
        assert error.value.status_code == 400
    routes.save_settings(request(), csrf='token', interval_minutes=15, enabled='on', settings=case.settings, db=case.db)
    assert case.db.get(EquipmentDebtSettings, 1).interval_minutes == 15
    assert case.db.get(EquipmentDebtSettings, 1).activated_at == start


def test_page_escapes_inventory_and_employee_names(case):
    manual(case, full_name='<script>alert(1)</script>')
    case.inventory.equipment_for_login.return_value = ITInventEmployeeAssets(True, 'Name', 'ivanov',
        (ITInventEquipment('Type', '<script>danger()</script>', 'x', '1', ''),), '10')
    case.service.process_due()
    body = routes.debtors_page(request(), settings=case.settings, db=case.db).body.decode()
    assert '<script>alert' not in body and '&lt;script&gt;alert' in body
    assert '&lt;script&gt;danger()' in body


def test_all_assigned_lookup_uses_stable_owner_and_read_only_sql(monkeypatch):
    cursor = Mock()
    cursor.fetchall.side_effect = [[(10, 'Иванов', 'renamed')], [('Laptop', 'Model', 'SN', 123.0, 'B')]]
    connection = Mock()
    connection.cursor.return_value = cursor
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(ITInventService, '_connect', lambda self: connection)
    monkeypatch.setattr(ITInventService, '_discover_model_lookup', lambda self, cursor: _ModelLookup('NULL AS EquipmentName'))
    result = ITInventService(Settings(_env_file=None)).equipment_for_login('old-login', owner_no='10', all_assigned=True,
        location_nos=('24',), equipment_types=(('1', '2'),))
    assert result.owner_no == '10' and result.owner_login == 'renamed'
    calls = cursor.execute.call_args_list
    assert 'WHERE OWNER_NO = %s' in calls[0].args[0] and calls[0].args[1] == (10,)
    assert 'AND 1 = 1' in calls[1].args[0] and calls[1].args[1] == (10,)
    assert all(call.args[0].strip().startswith('SELECT') for call in calls)


def test_postponed_dismissal_shows_original_hr_date_not_the_block_date(case):
    config = case.db.get(EquipmentDebtSettings, 1)
    config.activated_at = NOW - timedelta(days=10)
    case.db.commit()
    original_date = NOW.date() - timedelta(days=7)
    dismissal(case, dismissal_date=original_date)
    case.service.process_due()
    assert case.service.cases()[0].reason_entries[0]['dismissal_date'] == original_date
    body = routes.debtors_page(request(), settings=case.settings, db=case.db).body.decode()
    assert original_date.strftime('%d.%m.%Y') in body


@pytest.mark.parametrize('selection,expected', [
    (dict(), 'i.LOC_NO IN'),
    (dict(location_nos=(), equipment_types=()), 'AND 1 = 0'),
    (dict(location_nos=(), equipment_types=(('7', '2'),)), 'i.TYPE_NO = %s AND i.CI_TYPE = %s'),
])
def test_existing_controlled_equipment_lookup_keeps_its_filters(monkeypatch, selection, expected):
    cursor = Mock()
    cursor.fetchall.side_effect = [[(10, 'Иванов', 'ivanov')], []]
    connection = Mock()
    connection.cursor.return_value = cursor
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(ITInventService, '_connect', lambda self: connection)
    monkeypatch.setattr(ITInventService, '_discover_model_lookup', lambda self, cursor: _ModelLookup('NULL AS EquipmentName'))
    ITInventService(Settings(_env_file=None)).equipment_for_login('ivanov', **selection)
    assert expected in cursor.execute.call_args_list[1].args[0]
